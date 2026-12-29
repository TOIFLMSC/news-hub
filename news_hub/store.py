"""Single-account storage. Only channel originals enter this boundary."""

import os
import secrets
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from . import pilot, promotions, vision_meter

SCHEMA = vision_meter.SCHEMA + """
CREATE TABLE IF NOT EXISTS feed_budget(
 id INTEGER PRIMARY KEY CHECK(id=1), cents INTEGER NOT NULL CHECK(cents BETWEEN 0 AND 999999),
 revision INTEGER NOT NULL);
INSERT OR IGNORE INTO feed_budget VALUES(1,4000,0);
CREATE TABLE IF NOT EXISTS cloud_control(
 id INTEGER PRIMARY KEY CHECK(id=1), batch TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
 imported INTEGER NOT NULL, changes INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cloud_cache(
 id TEXT,stamp TEXT,created INTEGER NOT NULL,data BLOB NOT NULL,
 source TEXT NOT NULL,mid INTEGER NOT NULL,parent INTEGER,PRIMARY KEY(id,stamp));
CREATE INDEX IF NOT EXISTS cloud_by_source ON cloud_cache(source,mid);
CREATE TABLE IF NOT EXISTS cloud_attempts(
 request TEXT PRIMARY KEY REFERENCES calls(id),id TEXT NOT NULL,stamp TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS cloud_by_key ON cloud_attempts(id,stamp);
CREATE TABLE IF NOT EXISTS cloud_topics(
 source TEXT,mid INTEGER,revision INTEGER,id TEXT UNIQUE,stamp TEXT,category TEXT,
 PRIMARY KEY(source,mid), FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
CREATE VIEW IF NOT EXISTS current_topics AS
 SELECT j.source,j.mid,p.revision,coalesce(c.category,t.category) category,t.event
 FROM jobs j JOIN posts p USING(source,mid)
 LEFT JOIN predictions t USING(source,mid,revision)
 LEFT JOIN cloud_topics c USING(source,mid,revision);
CREATE TABLE IF NOT EXISTS owner(id INTEGER PRIMARY KEY CHECK(id=1), account TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scans(source TEXT PRIMARY KEY REFERENCES sources(id),
 cursor INTEGER NOT NULL DEFAULT 0, high INTEGER NOT NULL DEFAULT 0,
 synced INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sources(
 id TEXT PRIMARY KEY, active INTEGER NOT NULL DEFAULT 0, read_until INTEGER,
 excluded INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS posts(
 source TEXT REFERENCES sources(id), mid INTEGER, published INTEGER NOT NULL,
 body TEXT NOT NULL, revision INTEGER NOT NULL, seen INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(source,mid));
CREATE TABLE IF NOT EXISTS album_parts(
 source TEXT, part INTEGER, mid INTEGER, PRIMARY KEY(source,part),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS album_owner ON album_parts(source,mid);
CREATE TABLE IF NOT EXISTS ratings(
 source TEXT, mid INTEGER, label TEXT NOT NULL, revision INTEGER NOT NULL,
 PRIMARY KEY(source,mid), FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS jobs(
 source TEXT, mid INTEGER, lease TEXT UNIQUE, expires INTEGER,
 score REAL, model TEXT, pending INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS worker_state(
 id INTEGER PRIMARY KEY CHECK(id=1), last_poll INTEGER);
CREATE INDEX IF NOT EXISTS waiting ON jobs(pending,expires);
CREATE TABLE IF NOT EXISTS topic_replies(
 source TEXT, mid INTEGER, parent INTEGER NOT NULL, PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
CREATE TRIGGER IF NOT EXISTS cloud_retire AFTER DELETE ON jobs BEGIN
 DELETE FROM cloud_cache WHERE source=old.source AND (mid=old.mid OR parent=old.mid);
END;
PRAGMA user_version=1;
"""
LABELS = {"like", "dislike", "topic", "repeat", "style", "ad"}


def bind_owner(db, account):
    db.execute("INSERT OR IGNORE INTO owner VALUES(1,?)", (account,))
    return db.execute("SELECT account FROM owner").fetchone()[0] == account


def compact(db, source):
    """Keep scores/IDs where needed, never archive read material in a linked account."""
    if not db.execute("SELECT 1 FROM owner").fetchone():
        return
    db.execute(
        """DELETE FROM posts WHERE source=? AND mid<=
        (SELECT read_until FROM sources WHERE id=?)
        AND NOT EXISTS(SELECT 1 FROM ratings r WHERE r.source=posts.source AND r.mid=posts.mid)
        AND NOT EXISTS(SELECT 1 FROM annotations c WHERE c.source=posts.source AND c.mid=posts.mid)""",
        (source, source),
    )
    db.execute(
        """UPDATE posts SET body='' WHERE source=? AND body!='' AND
        (seen OR mid<=(SELECT read_until FROM sources WHERE id=posts.source)
         OR EXISTS(SELECT 1 FROM ratings r WHERE r.source=posts.source AND r.mid=posts.mid))""",
        (source,),
    )


def limit_bytes():
    return int(os.getenv("NEWS_HUB_DB_MIB", "512")) * 1024**2


def room(db, path):
    size = db.execute("PRAGMA page_size").fetchone()[0]
    used = (
        db.execute("PRAGMA page_count").fetchone()[0]
        - db.execute("PRAGMA freelist_count").fetchone()[0]
    )
    free = shutil.disk_usage(Path(path).parent).free
    return (
        used * size < limit_bytes() * 0.9
        and free > int(os.getenv("NEWS_HUB_RESERVE_GIB", "10")) * 1024**3
    )


def migrate(path):
    with closing(sqlite3.connect(path)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
            raise ValueError("unsupported schema")
        db.executescript("BEGIN IMMEDIATE;" + SCHEMA + pilot.SCHEMA + "COMMIT;")


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path, timeout=8)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        page = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={limit_bytes() // page}")
        db.execute("PRAGMA journal_size_limit=8388608")
        db.execute("BEGIN IMMEDIATE")
        yield db


def _enqueue(db, source, mid=None):
    new = db.execute(
        """INSERT OR IGNORE INTO jobs(source,mid)
        SELECT p.source,p.mid FROM posts p JOIN sources s ON s.id=p.source
        WHERE p.source=? AND s.active AND NOT p.seen AND p.mid>s.read_until"""
        + (" AND p.mid=?" if mid is not None else "")
        + " RETURNING mid",
        (source, mid) if mid is not None else (source,),
    ).fetchall()
    for (key,) in new:
        row = db.execute(
            """SELECT body FROM posts LEFT JOIN ad_exceptions a USING(source,mid,revision)
            WHERE source=? AND mid=? AND a.mid IS NULL""",
            (source, key),
        ).fetchone()
        if row and promotions.signals(row[0])[0]:
            db.execute("INSERT INTO ad_flags VALUES(?,?)", (source, key))


def ingest(db, source, mid, published, body, revision, *, kind):
    """Called only by a trusted channel adapter after content scope checks."""
    if kind != "channel":
        raise ValueError("channel originals only")
    db.execute("INSERT OR IGNORE INTO sources(id) VALUES(?)", (source,))
    corrected = db.execute(
        "SELECT 1 FROM annotations WHERE source=? AND mid=?", (source, mid)
    ).fetchone()
    changed = db.execute(
        """INSERT INTO posts(source,mid,published,body,revision)
        VALUES(?,?,?,?,?) ON CONFLICT(source,mid) DO UPDATE SET
        body=excluded.body, revision=excluded.revision
        WHERE excluded.revision>posts.revision OR
        (excluded.revision=posts.revision AND posts.body='' AND NOT posts.seen
         AND EXISTS(SELECT 1 FROM annotations WHERE source=posts.source AND mid=posts.mid)
         AND NOT EXISTS(SELECT 1 FROM jobs WHERE source=posts.source AND mid=posts.mid))""",
        (source, mid, published, body, revision),
    )
    if changed.rowcount:
        db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (source, mid))
        if (
            corrected
            or db.execute(
                "SELECT 1 FROM ratings WHERE source=? AND mid=?", (source, mid)
            ).fetchone()
        ):
            _refresh(db)
        _enqueue(db, source, mid)


def read_to(db, source, boundary):
    previous = db.execute("SELECT read_until FROM sources WHERE id=?", (source,)).fetchone()
    if previous and previous[0] is not None and previous[0] >= boundary:
        return
    db.execute(
        """INSERT INTO sources(id,read_until) VALUES(?,?)
        ON CONFLICT(id) DO UPDATE SET read_until=max(coalesce(read_until,0),excluded.read_until)""",
        (source, boundary),
    )
    count = db.execute(
        "SELECT count(*) FROM jobs WHERE source=? AND mid<=? AND score IS NULL", (source, boundary)
    ).fetchone()[0]
    if count:
        db.execute(
            """INSERT INTO intake(day,read_before) VALUES(date('now'),?)
          ON CONFLICT(day) DO UPDATE SET read_before=read_before+excluded.read_before""",
            (count,),
        )
    db.execute("DELETE FROM jobs WHERE source=? AND mid<=?", (source, boundary))
    compact(db, source)
    if not previous or previous[0] is None:
        _enqueue(db, source)


def mark(db, source, mid):
    if not db.execute(
        "UPDATE posts SET seen=1,body='' WHERE source=? AND mid=?", (source, mid)
    ).rowcount:
        raise KeyError("unknown original")
    db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (source, mid))


def _refresh(db):
    # Keep the last published feed available while the desktop is offline.
    pilot.invalidate(db)
    db.execute(
        "UPDATE jobs SET pending=1,lease=NULL,expires=NULL WHERE pending=0 OR lease IS NOT NULL"
    )


def rate(db, source, mid, label):
    if label is None:
        if db.execute("DELETE FROM ratings WHERE source=? AND mid=?", (source, mid)).rowcount:
            _refresh(db)
        return
    if label not in LABELS:
        raise ValueError("unknown signal")
    if label == "ad":
        db.execute("DELETE FROM ad_exceptions WHERE source=? AND mid=?", (source, mid))
    state = db.execute("SELECT excluded FROM sources WHERE id=?", (source,)).fetchone()
    if state and state["excluded"]:
        raise ValueError("explicitly excluded channel")
    if not db.execute("UPDATE posts SET seen=1 WHERE source=? AND mid=?", (source, mid)).rowcount:
        raise KeyError("unknown original")
    db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (source, mid))
    if db.execute(
        """SELECT 1 FROM ratings JOIN posts USING(source,mid,revision)
                   WHERE source=? AND mid=? AND label=?""",
        (source, mid, label),
    ).fetchone():
        return
    db.execute(
        """INSERT OR REPLACE INTO ratings SELECT source,mid,?,revision
                  FROM posts WHERE source=? AND mid=?""",
        (label, source, mid),
    )
    db.execute("UPDATE sources SET active=1 WHERE id=?", (source,))
    compact(db, source)
    _refresh(db)
    _enqueue(db, source)


def exclude(db, source):
    db.execute("UPDATE sources SET active=0,excluded=1 WHERE id=?", (source,))
    db.execute("DELETE FROM jobs WHERE source=?", (source,))
    db.execute("DELETE FROM scans WHERE source=?", (source,))
    db.execute(
        """DELETE FROM posts WHERE source=? AND EXISTS(SELECT 1 FROM owner) AND NOT EXISTS(
         SELECT 1 FROM ratings r WHERE r.source=posts.source AND r.mid=posts.mid)
         AND NOT EXISTS(SELECT 1 FROM annotations c WHERE c.source=posts.source AND c.mid=posts.mid)""",
        (source,),
    )
    db.execute("UPDATE posts SET body='' WHERE source=? AND EXISTS(SELECT 1 FROM owner)", (source,))


def resume(db, source):
    db.execute("UPDATE sources SET active=1,excluded=0 WHERE id=? AND excluded=1", (source,))
    # Linked channels are rescanned by Reader before cleared bodies re-enter the queue.
    if not db.execute("SELECT 1 FROM owner").fetchone():
        _enqueue(db, source)


def topic_parent(db, row):
    # Reuse only an original in the same verified, frozen set. Never send another text.
    target = db.execute(
        """SELECT p.source,p.mid,p.revision FROM topic_replies t
        LEFT JOIN album_parts a ON a.source=t.source AND a.part=t.parent
        JOIN posts p ON p.source=t.source AND p.mid=coalesce(a.mid,t.parent)
        JOIN workset w ON w.source=p.source AND w.mid=p.mid
        JOIN sources s ON s.id=p.source
        LEFT JOIN ad_flags f ON f.source=p.source AND f.mid=p.mid
        WHERE t.source=? AND t.mid=? AND p.mid<t.mid AND NOT p.seen AND p.mid>s.read_until
        AND s.active AND f.mid IS NULL AND p.published BETWEEN ? AND ?""",
        (row["source"], row["mid"], row["published"] - 48 * 3600, row["published"]),
    ).fetchone()
    return pilot.token(*target) if target else None


def claim(db, limit=64, verified=None, *, semantic=False, frozen=False):
    now = int(time.time())
    db.execute("INSERT OR REPLACE INTO worker_state VALUES(1,?)", (now,))
    rows = db.execute(
        """SELECT p.source,p.mid,p.body,p.revision,p.published,t.media FROM jobs j
        JOIN posts p USING(source,mid) JOIN sources s ON s.id=p.source
        LEFT JOIN tags t USING(source,mid)
        WHERE j.pending AND (j.lease IS NULL OR j.expires<=?)
          AND (NOT ? OR EXISTS(SELECT 1 FROM workset w WHERE w.source=p.source AND w.mid=p.mid))
          AND NOT EXISTS(SELECT 1 FROM staging z WHERE z.source=p.source AND z.mid=p.mid)
          AND s.active AND NOT p.seen AND p.mid>s.read_until
          AND (? IS NULL OR p.source IN (SELECT value FROM json_each(?)))
        ORDER BY p.published,p.source,p.mid LIMIT ?""",
        (now, frozen, verified, verified, limit),
    ).fetchall()
    items = []
    for row in rows:
        lease = secrets.token_urlsafe(24)
        db.execute(
            "UPDATE jobs SET lease=?,expires=? WHERE source=? AND mid=?",
            (lease, now + 600, row["source"], row["mid"]),
        )
        items.append({"lease": lease, "body": row["body"]})
        if semantic:
            items[-1].update(pilot.identity(row))
            if frozen and (key := topic_parent(db, row)):
                items[-1]["topicParent"] = key
    examples = []
    if items and not semantic:
        examples = [
            dict(r)
            for r in db.execute("""SELECT p.body,r.label FROM ratings r
           JOIN posts p USING(source,mid,revision)
           WHERE p.body!='' AND r.label IN ('like','dislike','topic') ORDER BY r.rowid DESC LIMIT 256""")
        ]
    return {"items": items, "examples": examples}


def finish(db, lease, score, model):
    changed = db.execute(
        """UPDATE jobs SET score=?,model=?,pending=0,lease=NULL,expires=NULL
        WHERE lease=? AND pending AND expires>? RETURNING source,mid""",
        (score, model, lease, int(time.time())),
    ).fetchone()
    if changed and score < 0.5 and db.execute("SELECT 1 FROM owner").fetchone():
        db.execute("DELETE FROM posts WHERE source=? AND mid=?", tuple(changed))
    return changed is not None


def feed(db):
    return [
        dict(r)
        for r in db.execute("""SELECT p.source,CAST(p.mid AS TEXT) AS mid,
        p.published,p.body FROM jobs j JOIN posts p USING(source,mid)
        JOIN sources s ON s.id=p.source WHERE s.active AND NOT p.seen AND p.mid>s.read_until
        AND NOT EXISTS(SELECT 1 FROM ad_flags f WHERE f.source=p.source AND f.mid=p.mid)
        AND j.score>=0.5 ORDER BY p.published,p.source,p.mid LIMIT 100""")
    ]


def status(db):
    return dict(
        db.execute("""SELECT (SELECT count(*) FROM sources WHERE active) AS sources,
        (SELECT count(*) FROM jobs WHERE pending) AS queued,
        (SELECT count(*) FROM jobs LEFT JOIN ad_flags f USING(source,mid) WHERE score>=0.5 AND f.mid IS NULL) AS ready,
        (SELECT last_poll FROM worker_state) AS last_poll""").fetchone()
    )

"""Single-account storage. Only channel originals enter this boundary."""

import secrets
import sqlite3
import time
from contextlib import closing, contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
 id TEXT PRIMARY KEY, active INTEGER NOT NULL DEFAULT 0, read_until INTEGER,
 excluded INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS posts(
 source TEXT REFERENCES sources(id), mid INTEGER, published INTEGER NOT NULL,
 body TEXT NOT NULL, revision INTEGER NOT NULL, seen INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(source,mid));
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
PRAGMA user_version=1;
"""
LABELS = {"like", "dislike", "topic", "repeat", "style"}


def migrate(path):
    with closing(sqlite3.connect(path)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
            raise ValueError("unsupported schema")
        db.executescript("BEGIN IMMEDIATE;" + SCHEMA + "COMMIT;")


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path, timeout=8)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        yield db


def _enqueue(db, source):
    db.execute(
        """INSERT OR IGNORE INTO jobs(source,mid)
        SELECT p.source,p.mid FROM posts p JOIN sources s ON s.id=p.source
        WHERE p.source=? AND s.active AND NOT p.seen AND p.mid>s.read_until""",
        (source,),
    )


def ingest(db, source, mid, published, body, revision, *, kind):
    """Called only by a trusted channel adapter after content scope checks."""
    if kind != "channel":
        raise ValueError("channel originals only")
    db.execute("INSERT OR IGNORE INTO sources(id) VALUES(?)", (source,))
    changed = db.execute(
        """INSERT INTO posts(source,mid,published,body,revision)
        VALUES(?,?,?,?,?) ON CONFLICT(source,mid) DO UPDATE SET
        body=excluded.body, revision=excluded.revision
        WHERE excluded.revision>posts.revision""",
        (source, mid, published, body, revision),
    )
    if changed.rowcount:
        db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (source, mid))
        if db.execute("SELECT 1 FROM ratings WHERE source=? AND mid=?", (source, mid)).fetchone():
            _refresh(db)
        _enqueue(db, source)


def read_to(db, source, boundary):
    db.execute(
        """INSERT INTO sources(id,read_until) VALUES(?,?)
        ON CONFLICT(id) DO UPDATE SET read_until=max(coalesce(read_until,0),excluded.read_until)""",
        (source, boundary),
    )
    db.execute("DELETE FROM jobs WHERE source=? AND mid<=?", (source, boundary))
    _enqueue(db, source)


def mark(db, source, mid):
    if not db.execute("UPDATE posts SET seen=1 WHERE source=? AND mid=?", (source, mid)).rowcount:
        raise KeyError("unknown original")
    db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (source, mid))


def _refresh(db):
    # Keep the last published feed available while the desktop is offline.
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
    state = db.execute("SELECT excluded FROM sources WHERE id=?", (source,)).fetchone()
    if state and state["excluded"]:
        raise ValueError("explicitly excluded channel")
    mark(db, source, mid)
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
    _refresh(db)
    _enqueue(db, source)


def exclude(db, source):
    db.execute("UPDATE sources SET active=0,excluded=1 WHERE id=?", (source,))
    db.execute("DELETE FROM jobs WHERE source=?", (source,))


def resume(db, source):
    db.execute("UPDATE sources SET active=1,excluded=0 WHERE id=? AND excluded=1", (source,))
    _enqueue(db, source)


def claim(db, limit=64):
    now = int(time.time())
    db.execute("INSERT OR REPLACE INTO worker_state VALUES(1,?)", (now,))
    rows = db.execute(
        """SELECT p.source,p.mid,p.body FROM jobs j
        JOIN posts p USING(source,mid) JOIN sources s ON s.id=p.source
        WHERE j.pending AND (j.lease IS NULL OR j.expires<=?)
          AND s.active AND NOT p.seen AND p.mid>s.read_until
        ORDER BY p.published,p.source,p.mid LIMIT ?""",
        (now, limit),
    ).fetchall()
    items = []
    for row in rows:
        lease = secrets.token_urlsafe(24)
        db.execute(
            "UPDATE jobs SET lease=?,expires=? WHERE source=? AND mid=?",
            (lease, now + 600, row["source"], row["mid"]),
        )
        items.append({"lease": lease, "body": row["body"]})
    examples = []
    if items:
        examples = [
            dict(r)
            for r in db.execute("""SELECT p.body,r.label FROM ratings r
           JOIN posts p USING(source,mid,revision)
           WHERE r.label IN ('like','dislike','topic') ORDER BY r.rowid DESC LIMIT 256""")
        ]
    return {"items": items, "examples": examples}


def finish(db, lease, score, model):
    changed = db.execute(
        """UPDATE jobs SET score=?,model=?,pending=0,lease=NULL,expires=NULL
        WHERE lease=? AND pending AND expires>?""",
        (score, model, lease, int(time.time())),
    )
    return bool(changed.rowcount)


def feed(db):
    return [
        dict(r)
        for r in db.execute("""SELECT p.source,CAST(p.mid AS TEXT) AS mid,
        p.published,p.body FROM jobs j JOIN posts p USING(source,mid)
        JOIN sources s ON s.id=p.source WHERE s.active AND NOT p.seen AND p.mid>s.read_until
        AND j.score>=0.5 ORDER BY p.published,p.source,p.mid LIMIT 100""")
    ]


def status(db):
    return dict(
        db.execute("""SELECT (SELECT count(*) FROM sources WHERE active) AS sources,
        (SELECT count(*) FROM jobs WHERE pending) AS queued,
        (SELECT count(*) FROM jobs WHERE score>=0.5) AS ready,
        (SELECT last_poll FROM worker_state) AS last_poll""").fetchone()
    )

"""Single-account storage. Only channel originals enter this boundary."""

import os
import secrets
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from . import pilot, promotions, source_health, vision_meter

PHOTO_TTL = 48 * 3600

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
CREATE TABLE IF NOT EXISTS private_posts(
 source TEXT NOT NULL,mid INTEGER NOT NULL,suspended INTEGER NOT NULL DEFAULT 0,
 retired INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(source,mid), FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS private_context(
 source TEXT NOT NULL,mid INTEGER NOT NULL,parent INTEGER NOT NULL,stamp TEXT NOT NULL,
 retired INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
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
-- A confirmed repost can request analysis of a rated, already read original.
-- Keep this work off the timeline and out of the desktop ranking workset.
CREATE TABLE IF NOT EXISTS origin_work(
 source TEXT, mid INTEGER, stamp TEXT NOT NULL, PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS origin_context(
 source TEXT, mid INTEGER, revision INTEGER NOT NULL, stamp TEXT NOT NULL,
 data BLOB NOT NULL, created INTEGER NOT NULL, PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
-- Only the paid encrypted description can outlive a compacted post.
CREATE TABLE IF NOT EXISTS paid_photos(
 source TEXT, mid INTEGER, revision INTEGER NOT NULL, stamp TEXT NOT NULL,
 data BLOB NOT NULL, created INTEGER NOT NULL, PRIMARY KEY(source,mid),
 FOREIGN KEY(source) REFERENCES sources(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS paid_photo_parts(
 source TEXT, part INTEGER, mid INTEGER, PRIMARY KEY(source,part),
 FOREIGN KEY(source,mid) REFERENCES paid_photos ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS origin_links(
 source TEXT, mid INTEGER, revision INTEGER NOT NULL,
 target TEXT, original INTEGER, target_revision INTEGER NOT NULL, PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE,
 FOREIGN KEY(target,original) REFERENCES posts ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS origin_targets ON origin_links(target,original);
CREATE TABLE IF NOT EXISTS origin_requests(
 target TEXT PRIMARY KEY, state TEXT NOT NULL, source TEXT, mid INTEGER, origin INTEGER,
 proof TEXT, original_stamp TEXT, created INTEGER NOT NULL, query_id TEXT);
CREATE TABLE IF NOT EXISTS left_channels(id TEXT PRIMARY KEY);
CREATE TRIGGER IF NOT EXISTS origin_changed AFTER UPDATE OF revision ON posts
WHEN OLD.revision!=NEW.revision BEGIN
 DELETE FROM origin_links WHERE (source,mid)=(OLD.source,OLD.mid)
    OR (target,original)=(OLD.source,OLD.mid);
 DELETE FROM origin_context WHERE (source,mid)=(OLD.source,OLD.mid);
 DELETE FROM paid_photos WHERE (source,mid)=(OLD.source,OLD.mid);
 DELETE FROM origin_requests WHERE (source,mid)=(OLD.source,OLD.mid);
END;
CREATE VIEW IF NOT EXISTS cloud_work AS
 SELECT p.source,p.mid,p.revision,w.stamp FROM jobs j JOIN posts p USING(source,mid)
 JOIN sources s ON s.id=p.source LEFT JOIN origin_work w USING(source,mid)
 WHERE s.active AND NOT s.excluded AND NOT EXISTS(
  SELECT 1 FROM private_posts x WHERE x.source=p.source AND x.mid=p.mid AND x.suspended) AND
 ((NOT p.seen AND p.mid>s.read_until) OR
  (w.stamp IS NOT NULL AND EXISTS(SELECT 1 FROM ratings r WHERE
   (r.source,r.mid,r.revision)=(p.source,p.mid,p.revision) AND r.label='like')));
-- Persist feed impressions until a Telegram inbox update confirms the boundary.
CREATE TABLE IF NOT EXISTS feed_read_state(
 id INTEGER PRIMARY KEY CHECK(id=1), sent INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS feed_reads(
 source TEXT NOT NULL, mid INTEGER NOT NULL, revision INTEGER NOT NULL,
 stamp TEXT, parts TEXT NOT NULL, submitted INTEGER NOT NULL DEFAULT 0,
 legacy INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0,
 jump INTEGER NOT NULL DEFAULT 0,
 CHECK((legacy=1 AND stamp IS NULL) OR (legacy=0 AND stamp IS NOT NULL)),
 PRIMARY KEY(source,mid), FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TRIGGER IF NOT EXISTS feed_reads_boundary AFTER UPDATE OF read_until ON sources BEGIN
 DELETE FROM feed_reads WHERE source=NEW.id AND mid<=NEW.read_until;
END;
CREATE TRIGGER IF NOT EXISTS feed_reads_excluded AFTER UPDATE ON sources
WHEN NEW.excluded OR NOT NEW.active BEGIN
 DELETE FROM feed_reads WHERE source=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS feed_reads_edited AFTER UPDATE OF revision ON posts
WHEN NEW.revision!=OLD.revision BEGIN
 DELETE FROM feed_reads WHERE source=OLD.source AND mid=OLD.mid;
END;
CREATE TABLE IF NOT EXISTS topic_replies(
 source TEXT, mid INTEGER, parent INTEGER NOT NULL, PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
CREATE TRIGGER IF NOT EXISTS cloud_retire AFTER DELETE ON jobs BEGIN
 DELETE FROM cloud_cache WHERE source=old.source AND (mid=old.mid OR parent=old.mid);
END;
PRAGMA user_version=1;
"""

PROMPT_SCHEMA = """
-- The billing identity is independent of the exact instruction revision.
CREATE TABLE IF NOT EXISTS prompt_calls(
 request TEXT PRIMARY KEY REFERENCES calls(id), version TEXT NOT NULL, examples INTEGER NOT NULL);
-- Short-lived provenance must survive retirement of the job and its cache.
CREATE TABLE IF NOT EXISTS prompt_origins(
 source TEXT NOT NULL, mid INTEGER NOT NULL, revision INTEGER NOT NULL,
 parent INTEGER, created INTEGER NOT NULL, data BLOB NOT NULL, parts TEXT NOT NULL,
 PRIMARY KEY(source,mid));
CREATE TABLE IF NOT EXISTS prompt_pending(
 id TEXT NOT NULL, stamp TEXT NOT NULL, data BLOB NOT NULL, PRIMARY KEY(id,stamp));
CREATE TRIGGER IF NOT EXISTS prompt_cache_retired AFTER DELETE ON cloud_cache BEGIN
 DELETE FROM prompt_pending WHERE id=OLD.id AND stamp=OLD.stamp;
END;
CREATE INDEX IF NOT EXISTS prompt_origin_parent ON prompt_origins(source,parent);
CREATE TABLE IF NOT EXISTS prompt_decisions(
 id TEXT PRIMARY KEY, source TEXT NOT NULL, created INTEGER NOT NULL, data BLOB NOT NULL,
 category TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS prompt_recent ON prompt_decisions(created DESC);
CREATE TABLE IF NOT EXISTS prompt_members(
 source TEXT NOT NULL, mid INTEGER NOT NULL, revision INTEGER NOT NULL, parent INTEGER,
 decision TEXT NOT NULL REFERENCES prompt_decisions ON DELETE CASCADE, parts TEXT NOT NULL,
 PRIMARY KEY(source,mid));
CREATE INDEX IF NOT EXISTS prompt_group ON prompt_members(decision);
CREATE INDEX IF NOT EXISTS prompt_parent ON prompt_members(source,parent);
CREATE TABLE IF NOT EXISTS prompt_trials(
 id TEXT PRIMARY KEY, created INTEGER NOT NULL, parent TEXT, baseline TEXT NOT NULL,
 controls TEXT NOT NULL, before TEXT NOT NULL, after TEXT NOT NULL, state TEXT NOT NULL,
 reason TEXT, action TEXT, subject TEXT, candidate TEXT, completed INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS prompt_running ON prompt_trials((1))
 WHERE state IN ('analyzing','checking');
CREATE TABLE IF NOT EXISTS prompt_evidence(
 trial TEXT NOT NULL REFERENCES prompt_trials, decision TEXT NOT NULL,
 PRIMARY KEY(trial,decision));
CREATE INDEX IF NOT EXISTS prompt_used ON prompt_evidence(decision);
CREATE TABLE IF NOT EXISTS prompt_work(
 request TEXT PRIMARY KEY REFERENCES calls(id), trial TEXT NOT NULL REFERENCES prompt_trials,
 phase TEXT NOT NULL, route TEXT NOT NULL, item INTEGER NOT NULL, label TEXT, uncertain INTEGER);
CREATE INDEX IF NOT EXISTS prompt_work_order ON prompt_work(trial,route,item,phase);
CREATE TABLE IF NOT EXISTS prompt_schedule(
 id INTEGER PRIMARY KEY CHECK(id=1), next_scan INTEGER NOT NULL, reason TEXT NOT NULL);
INSERT OR IGNORE INTO prompt_schedule VALUES(1,0,'waiting');
CREATE TRIGGER IF NOT EXISTS prompt_correction_removed AFTER DELETE ON corrections BEGIN
 DELETE FROM prompt_decisions WHERE id IN
   (SELECT decision FROM prompt_members WHERE source=OLD.source AND mid=OLD.mid);
END;
CREATE TRIGGER IF NOT EXISTS prompt_correction_changed AFTER UPDATE ON corrections BEGIN
 DELETE FROM prompt_decisions WHERE id IN
   (SELECT decision FROM prompt_members WHERE source=OLD.source AND mid=OLD.mid);
END;
CREATE TRIGGER IF NOT EXISTS prompt_source_revoked AFTER UPDATE ON sources
WHEN NEW.excluded OR NOT NEW.active BEGIN
 DELETE FROM prompt_origins WHERE source=OLD.id;
 DELETE FROM prompt_decisions WHERE source=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS prompt_revision_changed AFTER UPDATE OF revision ON posts
WHEN NEW.revision!=OLD.revision BEGIN
 DELETE FROM prompt_origins WHERE source=OLD.source AND (mid=OLD.mid OR parent=OLD.mid);
 DELETE FROM prompt_decisions WHERE id IN
   (SELECT decision FROM prompt_members WHERE source=OLD.source AND parent=OLD.mid);
END;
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
        AND NOT EXISTS(SELECT 1 FROM annotations c WHERE c.source=posts.source AND c.mid=posts.mid)
        AND NOT EXISTS(SELECT 1 FROM private_posts x JOIN bookmarks b USING(source,mid)
                        WHERE x.source=posts.source AND x.mid=posts.mid)""",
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
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("BEGIN IMMEDIATE;" + SCHEMA + pilot.SCHEMA + PROMPT_SCHEMA)
        source_health.migrate(db)
        # Older writers can replace a correction without firing a DELETE trigger.
        # Legacy snapshots lack a verifiable target or the complete album membership.
        for table, field in (
            ("origin_requests", "query_id"),
            ("prompt_decisions", "category"),
            ("prompt_origins", "parts"),
            ("prompt_members", "parts"),
        ):
            if field not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {field} TEXT")
        db.execute("DELETE FROM prompt_origins WHERE parts IS NULL")
        if "created" not in {r[1] for r in db.execute("PRAGMA table_info(origin_context)")}:
            db.execute("ALTER TABLE origin_context ADD COLUMN created INTEGER NOT NULL DEFAULT 0")
            db.execute("DELETE FROM origin_context")
        db.execute(
            """DELETE FROM prompt_decisions WHERE category IS NULL OR id IN (
               SELECT m.decision FROM prompt_members m
               JOIN prompt_decisions d ON d.id=m.decision
               LEFT JOIN corrections c USING(source,mid,revision)
               LEFT JOIN broad_topics b USING(source,mid,revision)
               WHERE m.parts IS NULL OR c.category IS NOT d.category OR b.mid IS NOT NULL)"""
        )
        if "retired" not in {r[1] for r in db.execute("PRAGMA table_info(private_posts)")}:
            db.execute("ALTER TABLE private_posts ADD COLUMN retired INTEGER NOT NULL DEFAULT 0")
        if "legacy" not in {r[1] for r in db.execute("PRAGMA table_info(feed_reads)")}:
            # Earlier queues mixed unstamped client requests with imported views.
            db.execute("ALTER TABLE feed_reads ADD COLUMN legacy INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE feed_reads ADD COLUMN retry_at INTEGER NOT NULL DEFAULT 0")
            db.execute("DELETE FROM feed_reads WHERE stamp IS NULL")
        # Existing impressions, including stamped ones, only authorize their old prefix.
        if "jump" not in {r[1] for r in db.execute("PRAGMA table_info(feed_reads)")}:
            db.execute("ALTER TABLE feed_reads ADD COLUMN jump INTEGER NOT NULL DEFAULT 0")
        if db.execute("INSERT OR IGNORE INTO feed_read_state(id) VALUES(1)").rowcount:
            # Import once. An old vote also set seen, so any rating is ambiguous.
            # A withdrawn vote that left no rating cannot be distinguished from a view.
            db.execute(
                """INSERT INTO feed_reads(source,mid,revision,legacy,parts)
                   SELECT p.source,p.mid,p.revision,1,json_array(p.mid)
                   FROM posts p JOIN sources s ON s.id=p.source
                   JOIN audit USING(source,mid,revision)
                   LEFT JOIN ratings r USING(source,mid)
                   LEFT JOIN ad_flags f USING(source,mid)
                   LEFT JOIN ad_audit a USING(source,mid,revision)
                   LEFT JOIN jobs j USING(source,mid)
                   WHERE p.seen AND p.body='' AND p.revision>0 AND p.mid>s.read_until
                   AND s.active AND NOT s.excluded AND r.mid IS NULL AND j.mid IS NULL
                   AND f.mid IS NULL AND a.mid IS NULL
                   AND NOT EXISTS(SELECT 1 FROM album_parts b WHERE b.source=p.source
                                  AND b.mid=p.mid)
                   AND NOT EXISTS(SELECT 1 FROM audit old WHERE old.source=p.source
                                  AND old.mid=p.mid AND old.revision!=p.revision)"""
            )
        db.commit()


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
        WHERE p.source=? AND s.active AND NOT p.seen AND p.mid>s.read_until
        AND NOT EXISTS(SELECT 1 FROM private_posts x WHERE x.source=p.source
                       AND x.mid=p.mid AND (x.suspended OR x.retired))
        AND NOT EXISTS(SELECT 1 FROM private_context x WHERE x.source=p.source
                       AND x.mid=p.mid AND x.retired)"""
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
         AND (EXISTS(SELECT 1 FROM annotations WHERE source=posts.source AND mid=posts.mid)
              OR EXISTS(SELECT 1 FROM private_posts WHERE source=posts.source AND mid=posts.mid
                        AND suspended AND NOT retired))
         AND NOT EXISTS(SELECT 1 FROM jobs WHERE source=posts.source AND mid=posts.mid))""",
        (source, mid, published, body, revision),
    )
    if changed.rowcount:
        db.execute("DELETE FROM private_posts WHERE source=? AND mid=?", (source, mid))
        db.execute("DELETE FROM private_context WHERE source=? AND mid=?", (source, mid))
        db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (source, mid))
        if (
            corrected
            or db.execute(
                "SELECT 1 FROM ratings WHERE source=? AND mid=?", (source, mid)
            ).fetchone()
        ):
            _refresh(db)
        _enqueue(db, source, mid)


def retire_private(db, source, mid, key, stamp):
    """A verified, already paid input with no surviving context cannot be bought again."""
    if not db.execute(
        """SELECT 1 FROM cloud_attempts a JOIN calls c ON c.id=a.request
           WHERE a.id=? AND a.stamp=? AND c.state='ok' AND c.cost IS NOT NULL
           AND NOT EXISTS(SELECT 1 FROM cloud_cache WHERE id=a.id AND stamp=a.stamp)""",
        (key, stamp),
    ).fetchone():
        return False
    changed = db.execute(
        "UPDATE private_posts SET retired=1 WHERE source=? AND mid=? AND NOT suspended",
        (source, mid),
    )
    if not changed.rowcount:
        changed = db.execute(
            "UPDATE private_context SET retired=1 WHERE source=? AND mid=? AND stamp=?",
            (source, mid, stamp),
        )
    if not changed.rowcount:
        return False
    db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (source, mid))
    _refresh(db)
    db.execute("UPDATE pilot SET requested=1")
    return True


def remember_private_dependency(db, source, mid, revision, parent, stamp):
    """A paid reply can outlive its parent's access without retaining the response."""
    db.execute(
        """INSERT OR IGNORE INTO private_context(source,mid,parent,stamp)
           SELECT p.source,p.mid,x.mid,? FROM posts p
           JOIN private_posts x ON x.source=p.source AND x.mid=? AND x.suspended
           WHERE p.source=? AND p.mid=? AND p.revision=?""",
        (stamp, parent, source, mid, revision),
    )


def suspend_private(db, source):
    """A confirmed public channel loses the exception. Keep feedback, not its input."""
    mids = [r[0] for r in db.execute(
        "UPDATE private_posts SET suspended=1 WHERE source=? AND NOT suspended RETURNING mid",
        (source,),
    )]
    if not mids:
        return
    keys = [(source, mid) for mid in mids]
    # Retain only the proof of a paid dependency before the job trigger clears its cache.
    db.execute(
        """INSERT OR IGNORE INTO private_context(source,mid,parent,stamp)
           SELECT c.source,c.mid,c.parent,c.stamp FROM cloud_cache c
           JOIN private_posts x ON x.source=c.source AND x.mid=c.parent
           JOIN cloud_attempts a ON a.id=c.id AND a.stamp=c.stamp
           JOIN calls t ON t.id=a.request
           WHERE c.source=? AND x.suspended AND t.state='ok' AND t.cost IS NOT NULL""",
        (source,),
    )
    db.execute(
        """DELETE FROM cloud_topics WHERE source=? AND mid IN
           (SELECT mid FROM private_context WHERE source=?)""",
        (source, source),
    )
    # A confirmed like is a durable decision. Keep its link and pending stamp
    # while cloud_work hides it. Reopening requires fresh membership and parts.
    db.executemany(
        """DELETE FROM jobs WHERE source=? AND mid=?
        AND (source,mid) NOT IN (SELECT source,mid FROM origin_work)""", keys
    )
    db.executemany("DELETE FROM cloud_cache WHERE source=? AND (mid=? OR parent=?)",
                   ((source, mid, mid) for mid in mids))
    db.executemany("DELETE FROM feed_reads WHERE source=? AND mid=?", keys)
    db.executemany("DELETE FROM audit WHERE source=? AND mid=?", keys)
    db.executemany("UPDATE posts SET body='' WHERE source=? AND mid=?", keys)
    for mid in mids:
        invalidate_prompt(db, source, mid)
    _refresh(db)


def restore_private(db, source):
    """Revisit the unread range. Only a newly fetched original can restore a job."""
    first = db.execute(
        "SELECT min(mid) FROM private_posts WHERE source=? AND suspended", (source,)
    ).fetchone()[0]
    if first is None:
        return
    db.execute(
        "UPDATE scans SET cursor=0,high=0,synced=min(synced,?) WHERE source=?",
        (first - 1, source),
    )
    restored = db.execute(
        """UPDATE private_posts SET suspended=0 WHERE source=? AND suspended AND EXISTS(
             SELECT 1 FROM posts p JOIN sources s ON p.source=s.id
             WHERE p.source=private_posts.source AND p.mid=private_posts.mid
             AND (p.seen OR p.mid<=s.read_until))""",
        (source,),
    )

    if restored.rowcount:
        _refresh(db)
        db.execute("UPDATE pilot SET requested=1")


def invalidate_prompt(db, source, mid):
    # A Telegram edit or permanent deletion can arrive after read compaction.
    db.execute(
        """DELETE FROM prompt_origins WHERE source=? AND
           (mid=? OR parent=? OR ? IN (SELECT value FROM json_each(parts)))""",
        (source, mid, mid, mid),
    )
    db.execute(
        """DELETE FROM prompt_decisions WHERE id IN
           (SELECT decision FROM prompt_members WHERE source=? AND
            (mid=? OR parent=? OR ? IN (SELECT value FROM json_each(parts))))""",
        (source, mid, mid, mid),
    )


def invalidate_origin(db, source, mid, *, keep_paid=False):
    address = (source, mid)
    removed = db.execute(
        "DELETE FROM origin_links WHERE (source,mid)=(?,?) OR (target,original)=(?,?)",
        (*address, *address),
    ).rowcount
    removed += db.execute(
        "DELETE FROM origin_context WHERE source=? AND mid=?", address
    ).rowcount
    db.execute("DELETE FROM origin_requests WHERE source=? AND mid=?", address)
    if not keep_paid:
        db.execute(
            """DELETE FROM paid_photos WHERE source=? AND (mid=? OR mid IN
            (SELECT mid FROM paid_photo_parts WHERE source=? AND part=?))""",
            (*address, *address),
        )
    db.execute(
        """DELETE FROM jobs WHERE (source,mid)=(?,?)
        AND (source,mid) IN (SELECT source,mid FROM origin_work)""", address
    )
    if removed:
        _refresh(db)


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
        """SELECT count(*) FROM jobs WHERE source=? AND mid<=? AND score IS NULL
        AND (source,mid) NOT IN (SELECT source,mid FROM origin_work)""", (source, boundary)
    ).fetchone()[0]
    if count:
        db.execute(
            """INSERT INTO intake(day,read_before) VALUES(date('now'),?)
          ON CONFLICT(day) DO UPDATE SET read_before=read_before+excluded.read_before""",
            (count,),
        )
    db.execute(
        """DELETE FROM jobs WHERE source=? AND mid<=?
        AND (source,mid) NOT IN (SELECT source,mid FROM origin_work)""", (source, boundary)
    )
    compact(db, source)
    if not previous or previous[0] is None:
        _enqueue(db, source)


def paid_original(db, source, mid, revision, stamp):
    """Reuse a verified description or retire an already charged original."""
    key = pilot.token(source, mid, revision)
    known = db.execute(
        """SELECT 1 FROM cloud_attempts a JOIN calls c ON a.request=c.id
        WHERE a.id=? AND c.state IN ('ok','refusal') AND c.cost IS NOT NULL""", (key,)
    ).fetchone()
    if not known and not vision_meter.Meter.confirmed_request(db, key, allow_refusal=True):
        return False
    db.execute(
        """INSERT OR IGNORE INTO origin_context
        SELECT * FROM paid_photos WHERE (source,mid,revision,stamp)=(?,?,?,?) AND created>?""",
        (source, mid, revision, stamp, time.time() - PHOTO_TTL),
    )
    return True


def expire_photos(db):
    cutoff = time.time() - PHOTO_TTL
    db.execute("DELETE FROM paid_photos WHERE created<=?", (cutoff,))
    if db.execute("DELETE FROM origin_context WHERE created<=?", (cutoff,)).rowcount:
        _refresh(db)
        db.execute("UPDATE pilot SET requested=1")


def mark(db, source, mid):
    if not db.execute(
        "UPDATE posts SET seen=1,body='' WHERE source=? AND mid=?", (source, mid)
    ).rowcount:
        raise KeyError("unknown original")
    db.execute(
        """DELETE FROM jobs WHERE source=? AND mid=?
        AND (source,mid) NOT IN (SELECT source,mid FROM origin_work)""", (source, mid)
    )


def retire_imported(db):
    """Only a published score with a matching paid import can leave the queue."""
    if not db.execute("SELECT 1 FROM cloud_control WHERE id=1").fetchone():
        return 0
    now = int(time.time())
    rows = db.execute(
        """SELECT j.source,j.mid,p.revision FROM jobs j JOIN posts p USING(source,mid)
           JOIN sources s ON s.id=j.source JOIN predictions t USING(source,mid,revision)
           WHERE j.pending AND j.score IS NOT NULL
           AND ((j.lease IS NULL AND j.expires IS NULL)
             OR (j.lease IS NOT NULL AND j.expires<=?
                 AND NOT EXISTS(SELECT 1 FROM running WHERE expires>?)))
           AND s.active AND NOT s.excluded AND NOT p.seen AND p.mid>s.read_until
           AND NOT EXISTS(SELECT 1 FROM workset w WHERE (w.source,w.mid)=(j.source,j.mid))
           AND NOT EXISTS(SELECT 1 FROM staging st WHERE (st.source,st.mid)=(j.source,j.mid))
           AND NOT EXISTS(SELECT 1 FROM cloud_topics ct WHERE (ct.source,ct.mid)=(j.source,j.mid))
           AND NOT EXISTS(SELECT 1 FROM cloud_cache cc WHERE (cc.source,cc.mid)=(j.source,j.mid))""",
        (now, now),
    ).fetchall()
    retired = 0
    for source, mid, revision in rows:
        key = pilot.token(source, mid, revision)
        if db.execute(
            """SELECT 1 FROM cloud_attempts WHERE id=?
               UNION ALL SELECT 1 FROM cloud_cache WHERE id=? LIMIT 1""",
            (key, key),
        ).fetchone():
            continue
        if vision_meter.Meter.confirmed_request(db, key):
            retired += db.execute(
                "UPDATE jobs SET pending=0,lease=NULL,expires=NULL WHERE source=? AND mid=?",
                (source, mid),
            ).rowcount
    return retired


def _refresh(db):
    # Keep the last published feed available while the desktop is offline.
    pilot.invalidate(db)
    db.execute(
        "UPDATE jobs SET pending=1,lease=NULL,expires=NULL WHERE pending=0 OR lease IS NOT NULL"
    )
    retire_imported(db)


def rate(db, source, mid, label, *, analyze=None):
    if label != "like":
        invalidate_origin(db, source, mid, keep_paid=True)
    if label is None:
        if db.execute("DELETE FROM ratings WHERE source=? AND mid=?", (source, mid)).rowcount:
            _refresh(db)
        return
    if label not in LABELS:
        raise ValueError("unknown signal")
    if label == "ad":
        db.execute("DELETE FROM feed_reads WHERE source=? AND mid=?", (source, mid))
        invalidate_prompt(db, source, mid)
        db.execute("DELETE FROM ad_exceptions WHERE source=? AND mid=?", (source, mid))
    state = db.execute("SELECT active,excluded FROM sources WHERE id=?", (source,)).fetchone()
    if state and state["excluded"]:
        raise ValueError("explicitly excluded channel")
    if not db.execute("UPDATE posts SET seen=1 WHERE source=? AND mid=?", (source, mid)).rowcount:
        raise KeyError("unknown original")
    if analyze:
        db.execute("INSERT OR IGNORE INTO jobs(source,mid) VALUES(?,?)", (source, mid))
        db.execute("INSERT OR REPLACE INTO origin_work VALUES(?,?,?)", (source, mid, analyze))
        db.execute(
            """UPDATE jobs SET score=NULL,model=NULL,pending=1,lease=NULL,expires=NULL
            WHERE source=? AND mid=?""", (source, mid)
        )
        for table in ("workset", "staging", "predictions", "deferred_jobs", "cloud_topics"):
            db.execute(f"DELETE FROM {table} WHERE source=? AND mid=?", (source, mid))
    elif label != "like" or not db.execute(
        "SELECT 1 FROM origin_work WHERE source=? AND mid=?", (source, mid)
    ).fetchone():
        db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (source, mid))
    if state and state["active"] and db.execute(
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


def exclude(db, source, *, temporary=False):
    # An owner's exclusion or confirmed exit cancels the subscription intent.
    # A visibility change only pauses already confirmed private work.
    if not temporary:
        db.execute("DELETE FROM origin_links WHERE source=? OR target=?", (source, source))
        db.execute("DELETE FROM origin_context WHERE source=?", (source,))
        db.execute("DELETE FROM paid_photos WHERE source=?", (source,))
        db.execute("DELETE FROM origin_requests WHERE source=? OR target=?", (source, source))
    db.execute("UPDATE sources SET active=0,excluded=1 WHERE id=?", (source,))
    db.execute(
        """DELETE FROM jobs WHERE source=? AND (NOT ? OR (source,mid) NOT IN (
           SELECT w.source,w.mid FROM origin_work w JOIN private_posts x USING(source,mid)
           WHERE x.suspended))""",
        (source, temporary),
    )
    db.execute("DELETE FROM scans WHERE source=?", (source,))
    db.execute(
        """DELETE FROM posts WHERE source=? AND EXISTS(SELECT 1 FROM owner) AND NOT EXISTS(
         SELECT 1 FROM ratings r WHERE r.source=posts.source AND r.mid=posts.mid)
         AND NOT EXISTS(SELECT 1 FROM annotations c WHERE c.source=posts.source AND c.mid=posts.mid)
         AND NOT EXISTS(SELECT 1 FROM private_posts x JOIN bookmarks b USING(source,mid)
                         WHERE x.source=posts.source AND x.mid=posts.mid)""",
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


def feed(db, verified=None):
    return [
        dict(r)
        for r in db.execute("""SELECT p.source,CAST(p.mid AS TEXT) AS mid,
        p.published,p.body FROM jobs j JOIN posts p USING(source,mid)
        JOIN sources s ON s.id=p.source WHERE s.active AND NOT p.seen AND p.mid>s.read_until
        AND (? IS NULL OR p.source IN (SELECT value FROM json_each(?)))
        AND NOT EXISTS(SELECT 1 FROM ad_flags f WHERE f.source=p.source AND f.mid=p.mid)
        AND j.score>=0.5 ORDER BY p.published,p.source,p.mid LIMIT 100""", (verified, verified))
    ]


def status(db):
    return dict(
        db.execute("""SELECT (SELECT count(*) FROM sources WHERE active) AS sources,
        (SELECT count(*) FROM jobs WHERE pending) AS queued,
        (SELECT count(*) FROM jobs LEFT JOIN ad_flags f USING(source,mid) WHERE score>=0.5 AND f.mid IS NULL) AS ready,
        (SELECT last_poll FROM worker_state) AS last_poll,
        (SELECT sent FROM feed_read_state WHERE id=1) AS feedReadSent,
        (SELECT count(*) FROM feed_reads WHERE NOT submitted) AS feedReadWaiting,
        (SELECT count(*) FROM feed_reads WHERE submitted) AS feedReadAwaitingAck,
        (SELECT count(*) FROM feed_reads WHERE legacy) AS feedReadLegacy""").fetchone()
    )

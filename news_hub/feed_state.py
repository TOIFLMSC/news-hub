"""Mode-bound feed decisions and per-original local reading history."""

import secrets
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

from fastapi import HTTPException

from . import pilot, store

SCHEMA = """
CREATE TABLE IF NOT EXISTS selected_reads(
 source TEXT, mid INTEGER, revision INTEGER, stamp TEXT, created INTEGER,
 PRIMARY KEY(source,mid,revision), FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS feed_views(
 source TEXT, mid INTEGER, revision INTEGER, mode TEXT, stamp TEXT, snapshot TEXT,
 position INTEGER, exposed INTEGER, confirmed INTEGER, hint INTEGER, familiar INTEGER,
 PRIMARY KEY(source,mid,revision,mode));
CREATE TABLE IF NOT EXISTS feed_votes(
 source TEXT, mid INTEGER, revision INTEGER, stamp TEXT, created INTEGER, origin TEXT, action TEXT,
 PRIMARY KEY(source,mid,revision), FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS feed_actions(
 id TEXT PRIMARY KEY, source TEXT, mid INTEGER, revision INTEGER, stamp TEXT, mode TEXT,
 label TEXT, created INTEGER, previous TEXT, snapshot TEXT, position INTEGER);
CREATE INDEX IF NOT EXISTS feed_action_original ON feed_actions(source,mid,revision);
CREATE INDEX IF NOT EXISTS feed_action_time ON feed_actions(created);
CREATE INDEX IF NOT EXISTS feed_view_time ON feed_views(exposed);
CREATE TRIGGER IF NOT EXISTS feed_history_edited AFTER UPDATE OF revision ON posts
WHEN OLD.revision!=NEW.revision BEGIN
 DELETE FROM selected_reads WHERE (source,mid)=(OLD.source,OLD.mid);
 DELETE FROM feed_views WHERE (source,mid)=(OLD.source,OLD.mid);
 DELETE FROM feed_actions WHERE (source,mid)=(OLD.source,OLD.mid);
 DELETE FROM feed_votes WHERE (source,mid)=(OLD.source,OLD.mid);
END;
CREATE TRIGGER IF NOT EXISTS feed_history_removed AFTER DELETE ON posts
WHEN OLD.mid>coalesce((SELECT read_until FROM sources WHERE id=OLD.source),0) BEGIN
 DELETE FROM feed_views WHERE (source,mid)=(OLD.source,OLD.mid);
 DELETE FROM feed_actions WHERE (source,mid)=(OLD.source,OLD.mid);
END;
CREATE TRIGGER IF NOT EXISTS feed_history_excluded AFTER UPDATE ON sources
WHEN NEW.excluded OR NOT NEW.active BEGIN
 DELETE FROM feed_views WHERE source=NEW.id;
 DELETE FROM feed_actions WHERE source=NEW.id;
END;
CREATE TABLE IF NOT EXISTS feed_quarantine(
 source TEXT, mid INTEGER, revision INTEGER, stamp TEXT, parts TEXT, submitted INTEGER,
 legacy INTEGER, retry_at INTEGER, jump INTEGER, PRIMARY KEY(source,mid,revision));
CREATE TRIGGER IF NOT EXISTS feed_quarantine_boundary AFTER UPDATE OF read_until ON sources BEGIN
 DELETE FROM feed_quarantine WHERE source=NEW.id AND mid<=NEW.read_until;
END;
"""


def migrate(db):
    columns = {r[1] for r in db.execute("PRAGMA table_info(feed_reads)")}
    for name in ("legacy", "retry_at", "jump", "authorized"):
        if name not in columns:
            db.execute(f"ALTER TABLE feed_reads ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    # Unknown provenance includes already stamped rows. Keep the original evidence,
    # including submission state, outside every dispatch and feed boundary query.
    db.execute("""INSERT OR IGNORE INTO feed_quarantine
        SELECT source,mid,revision,stamp,parts,submitted,legacy,retry_at,jump
        FROM feed_reads WHERE NOT authorized""")
    db.execute("DELETE FROM feed_reads WHERE NOT authorized")
    db.execute("INSERT OR IGNORE INTO feed_read_state(id) VALUES(1)")
    expire(db)


def expire(db):
    cutoff = now() - 60 * 86400 * 1000
    db.execute("DELETE FROM feed_views WHERE exposed<?", (cutoff,))
    db.execute("DELETE FROM feed_actions WHERE created<?", (cutoff,))


def forget(db, keys):
    db.executemany("DELETE FROM feed_views WHERE (source,mid)=(?,?)", keys)
    db.executemany("DELETE FROM feed_actions WHERE (source,mid)=(?,?)", keys)


def now():
    return time.time_ns() // 1_000_000


def conflict():
    raise HTTPException(409, "Публикация или оценка изменилась. Обнови ленту.")


@dataclass
class Card:
    key: tuple
    stamp: str
    snapshot: str
    position: int | None
    vote: tuple


@dataclass
class Window:
    mode: str
    expires: float
    cards: dict = field(default_factory=dict)


# Proofs are capabilities of the current process, never persisted as bearer tokens.
windows = {}
page = ContextVar("feed_page", default=None)
authorized = ContextVar("feed_authorized", default=None)


def scope(db):
    from .reader import window_id

    path = db.execute("PRAGMA database_list").fetchone()[2]
    owner = db.execute("SELECT account FROM owner WHERE id=1").fetchone()
    return path, owner[0] if owner else None, window_id.get()


def enter(db, mode, *, reset=False):
    key = scope(db)
    clock = time.monotonic()
    for old, window in list(windows.items()):
        if window.expires <= clock:
            windows.pop(old, None)
    window = windows.get(key)
    if reset or not window or window.mode != mode:
        window = windows[key] = Window(mode, clock + 43200)
    page.set((key, window))
    return window


def current(db, source, mid, revision, stamp, *, body=None):
    key = (source, mid, revision)
    if not db.execute("SELECT 1 FROM posts WHERE (source,mid,revision)=(?,?,?)", key).fetchone():
        return False
    old = db.execute("SELECT stamp FROM feed_facts WHERE (source,mid)=(?,?)", key[:2]).fetchone()
    if old and old[0] != stamp:
        # Album edits may leave the largest edit_date unchanged.
        if body is not None:
            db.execute("""UPDATE posts SET body=? WHERE (source,mid,revision)=(?,?,?)
                AND NOT seen AND mid>(SELECT read_until FROM sources WHERE id=source)""",
                (body, *key))
        for table in ("selected_reads", "feed_views", "feed_actions", "feed_votes", "feed_reads"):
            db.execute(f"DELETE FROM {table} WHERE (source,mid)=(?,?)", key[:2])
        graded = db.execute("DELETE FROM ratings WHERE (source,mid)=(?,?)", key[:2]).rowcount
        # A first scan can replace a placeholder before there are any training
        # inputs or results. Invalidate only an affected profile or active pass.
        if graded or db.execute("""SELECT 1 FROM jobs WHERE (source,mid)=(?,?)
                AND (score IS NOT NULL OR lease IS NOT NULL OR EXISTS(
                  SELECT 1 FROM workset WHERE (source,mid)=(jobs.source,jobs.mid)))""",
                key[:2]).fetchone():
            store._refresh(db)
        db.execute("UPDATE jobs SET score=NULL,model=NULL WHERE (source,mid)=(?,?)", key[:2])
        db.execute("DELETE FROM predictions WHERE (source,mid)=(?,?)", key[:2])
    return True


def state(db, key):
    source, mid, revision = key
    return db.execute("""SELECT r.label,coalesce(v.action,(
        SELECT a.id FROM feed_actions a WHERE (a.source,a.mid,a.revision)=(:source,:mid,:revision)
        AND a.label='remove' ORDER BY a.rowid DESC LIMIT 1)) AS action,
        x.mid IS NOT NULL AS selected,
        f.stamp,p.seen,s.read_until,s.active,s.excluded,priv.suspended,priv.retired,
        p.mid IS NOT NULL AS present
        FROM sources s LEFT JOIN posts p ON p.source=s.id AND p.mid=:mid
        LEFT JOIN ratings r USING(source,mid,revision)
        LEFT JOIN feed_votes v USING(source,mid,revision)
        LEFT JOIN selected_reads x USING(source,mid,revision)
        LEFT JOIN feed_facts f USING(source,mid,revision)
        LEFT JOIN private_posts priv USING(source,mid)
        WHERE s.id=:source AND (p.revision=:revision OR
          (p.mid IS NULL AND :mid<=s.read_until))""",
        {"source": source, "mid": mid, "revision": revision}).fetchone()


def decorate(db, msg, mode):
    source, mid = msg["source"], int(msg["mid"])
    if not msg.get("revision") and mode == "saved":
        row = db.execute("SELECT revision FROM posts WHERE (source,mid)=(?,?)", (source, mid)).fetchone()
        if row:
            msg["revision"] = row[0]
    key = (source, mid, msg["revision"])
    row = state(db, key)
    msg.update(label=row[0] if row else None, selectedRead=bool(row and row[2]), proof="")
    if not row or not row["present"] or mode not in ("all", "selected", "missed", "saved"):
        return
    stamp = msg.get("menuStamp") or row[3] or pilot.token(*key)
    if row[3] and row[3] != stamp:
        return
    msg["menuStamp"] = stamp
    snapshot = str(msg.get("snapshot") or msg.get("version") or pilot.config(db)["version"])
    card = Card(key, stamp, snapshot, msg.get("position"), tuple(row[:2]))
    owner = scope(db)
    started = page.get()
    window = windows.get(owner)
    if started and started[0] == owner:
        if window is not started[1] or window.mode != mode:
            conflict()
    elif not window or window.mode != mode:
        window = enter(db, mode)
    proof = next((k for k, v in window.cards.items() if v == card), None)
    if not proof:
        proof = secrets.token_hex(32)
        if len(window.cards) >= 4096:
            window.cards.pop(next(iter(window.cards)))
        window.cards[proof] = card
    msg["proof"] = proof


def validate(db, item):
    guard = authorized.get()
    if guard and not guard():
        raise HTTPException(401, "Сессия закрыта.")
    window = windows.get(scope(db))
    card = window.cards.get(item.proof) if window else None
    if (
        not card or window.expires <= time.monotonic() or window.mode != item.mode
        or card.key != (item.source, item.mid, item.revision) or card.stamp != item.stamp
    ):
        conflict()
    if item.label == "unread" and item.mode != "selected":
        conflict()
    row = state(db, card.key)
    if not row or not row[6] or row[7] or row[8] or row[9] or row[3] not in (None, card.stamp):
        conflict()
    if item.mode == "saved" and not db.execute(
        "SELECT 1 FROM bookmarks WHERE (source,mid)=(?,?)", card.key[:2]
    ).fetchone():
        conflict()
    action = pilot.token(item.proof, item.actionId or item.label)
    prior = db.execute("SELECT label FROM feed_actions WHERE id=?", (action,)).fetchone()
    if prior and prior[0] != item.label:
        conflict()
    if not prior:
        if item.label in ("seen", "exposed", "unread"):
            if not row["present"] or (item.mode != "saved" and item.mid <= (row[5] or 0)):
                conflict()
        elif card.vote != tuple(row[:2]):
            conflict()
    return card, row, action, bool(prior)


def vote(db, key, stamp, label, origin, action, instant):
    db.execute("INSERT OR REPLACE INTO feed_votes VALUES(?,?,?,?,?,?,?)",
               (*key, stamp, None if label == "remove" else instant, origin, action))
    store.rate(db, *key[:2], None if label == "remove" else label, preserve=True)


def manual(db, source, mid, label, *, revision=None, stamp=None):
    """An ordinary channel vote has feedback provenance but no feed read authority."""
    guard = authorized.get()
    if guard and not guard():
        raise HTTPException(401, "Сессия закрыта.")
    post = db.execute("SELECT revision FROM posts WHERE (source,mid)=(?,?)", (source, mid)).fetchone()
    if not post:
        raise KeyError("unknown original")
    key = (source, mid, post[0])
    row = state(db, key)
    if row["excluded"] or row["suspended"] or row["retired"]:
        conflict()
    if revision not in (None, key[2]) or stamp not in (None, row["stamp"] or pilot.token(*key)):
        conflict()
    if row[0] == (None if label == "remove" else label):
        return
    action, instant = secrets.token_hex(32), now()
    db.execute("INSERT INTO feed_actions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (action, *key, row[3], "chat", label, instant, row[1], None, None))
    vote(db, key, row[3], label, "chat", action, instant)
    if mid <= (row[5] or 0):
        store.compact(db, source)


def teach(db, source, mid, revision, label, origin, *, stamp=None):
    if origin not in ("review", "help") or label not in (None, "remove", *store.LABELS) or label == "ad":
        return False
    key = (source, mid, revision)
    row = state(db, key)
    if (not row or not row["present"] or not row[6] or row[7] or row[8] or row[9]
            or (stamp and row[3] != stamp)):
        return False
    label = label or "remove"
    if row[0] == (None if label == "remove" else label):
        return True
    action, instant = secrets.token_hex(32), now()
    db.execute("INSERT INTO feed_actions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (action, *key, row[3], origin, label, instant, row[1], None, None))
    vote(db, key, row[3], label, origin, action, instant)
    return True


def apply(db, item, reader):
    from . import feed_reads

    card, row, action, replay = validate(db, item)
    key, label, mode = card.key, item.label, item.mode
    if not replay:
        expire(db)
        instant = now()
        reading = label in ("seen", "exposed")
        rating = label in store.LABELS or label == "remove"
        if not row["present"]:
            conflict()
        if (mode == "all" and label in ("seen", "like") and row["label"] != "ad"
                and item.mid > (row["read_until"] or 0)):
            if reader:
                feed_reads.record(db, reader, item)
            store.mark(db, *key[:2])
        if reading:
            confirmed = instant if label == "seen" and mode in ("all", "selected") else None
            familiar = row[0] is not None or db.execute(
                """SELECT 1 FROM feed_questions WHERE (source,mid,revision)=(?,?,?)
                AND shown IS NOT NULL""", key
            ).fetchone() is not None
            db.execute("""INSERT INTO feed_views VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source,mid,revision,mode) DO UPDATE SET
                confirmed=coalesce(feed_views.confirmed,excluded.confirmed),
                hint=max(feed_views.hint,excluded.hint)""",
                (*key, mode, card.stamp, card.snapshot, card.position, instant, confirmed,
                 int(item.hint), int(familiar)))
        if mode == "selected" and (label == "seen" or label in store.LABELS):
            db.execute("INSERT OR IGNORE INTO selected_reads VALUES(?,?,?,?,?)",
                       (*key, card.stamp, instant))
        if label == "unread":
            db.execute("DELETE FROM selected_reads WHERE (source,mid,revision)=(?,?,?)", key)
        db.execute("INSERT INTO feed_actions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (action, *key, card.stamp, mode, label, instant, row[1] if rating else None,
                    card.snapshot, card.position))
        if rating:
            vote(db, key, card.stamp, label, mode, action, instant)
            card.vote = (None if label == "remove" else label, action)
            if item.mid <= (row[5] or 0):
                store.compact(db, item.source)
    row = state(db, key)
    return dict(store.status(db), ok=True, label=row[0], selectedRead=bool(row[2]), proof=item.proof)

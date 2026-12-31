"""Bounded, content-free diagnostics for the availability of Telegram sources."""

import logging
import sqlite3
import time
from contextlib import contextmanager

MAX_INCIDENTS = 512
RECENT = 30
log = logging.getLogger(__name__)
REASONS = {
    "getChat", "getChatHistory", "getForumTopicHistory", "getMessage", "getMessageProperties",
    "getFullRichMessage", "getSupergroup", "viewMessages", "openChat", "searchChatMessages",
    "updateSupergroup", "chatMemberStatusBanned", "chatMemberStatusLeft",
    "chatMemberStatusRestricted", "chatMemberStatusCreator", "restriction_info",
    "updateNewChat", "updateChatHasProtectedContent", "leaveChat", "exclude", "unavailable",
}


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS source_incidents(
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL,
        reason TEXT NOT NULL, code INTEGER, started INTEGER NOT NULL,
        last_reason TEXT NOT NULL, last_code INTEGER, retries INTEGER NOT NULL DEFAULT 0,
        affected INTEGER NOT NULL, blocking INTEGER NOT NULL, ended INTEGER, outcome TEXT)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS source_incident_open
                  ON source_incidents(source) WHERE ended IS NULL""")


@contextmanager
def journal(path, db=None):
    # Diagnostics must never prevent a revocation, a read receipt or a scan.
    if path is None:
        yield None
        return
    opened = db is not None
    try:
        if db is None:
            from . import store

            with store.transaction(path) as connection:
                opened = True
                yield connection
        else:
            yield db
    except sqlite3.Error:
        # An existing transaction may have been rolled back by SQLite itself.
        if db is not None and not db.in_transaction:
            raise
        log.warning("Source incident journal unavailable")
        if not opened:
            yield None


def affected(db, source):
    # Match the labelled portion of pilot.examples(topics=True, ads=True).
    return db.execute(
        """SELECT count(*) FROM ratings r JOIN posts p USING(source,mid,revision)
           LEFT JOIN private_posts priv USING(source,mid)
           WHERE r.source=? AND priv.suspended IS NOT 1
           AND NOT EXISTS(SELECT 1 FROM origin_links l JOIN ratings o
             ON (l.target,l.original,l.target_revision)=(o.source,o.mid,o.revision)
             JOIN sources z ON z.id=o.source WHERE z.active AND NOT z.excluded
             AND NOT EXISTS(SELECT 1 FROM private_posts v
               WHERE (v.source,v.mid)=(o.source,o.mid) AND v.suspended)
             AND o.label='like' AND r.label='like'
             AND (l.source,l.mid,l.revision)=(r.source,r.mid,r.revision))""",
        (source,),
    ).fetchone()[0]


def record(db, cid, kind, reason, code=None, *, blocking=True):
    if db is None:
        return
    source = str(cid)
    reason = reason if reason in REASONS else "unavailable"
    code = code if type(code) is int and 0 <= code <= 999 else None
    previous = db.execute(
        "SELECT kind,last_reason FROM source_incidents WHERE source=? AND ended IS NULL",
        (source,),
    ).fetchone()
    if previous:
        if code is None and tuple(previous) == (kind, reason):
            return
        db.execute(
            """UPDATE source_incidents SET kind=?,last_reason=?,last_code=?,retries=retries+?,
               blocking=max(blocking,?)
               WHERE source=? AND ended IS NULL""",
            (kind, reason, code, int(code is not None), blocking, source),
        )
        return
    db.execute(
        """INSERT INTO source_incidents(
           source,kind,reason,code,started,last_reason,last_code,affected,blocking)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (source, kind, reason, code, int(time.time()), reason, code, affected(db, source), blocking),
    )
    db.execute(
        """DELETE FROM source_incidents WHERE id IN (
           SELECT id FROM source_incidents ORDER BY ended IS NULL DESC,id DESC LIMIT -1 OFFSET ?)""",
        (MAX_INCIDENTS,),
    )


def finish(db, cid, outcome):
    if db is not None:
        db.execute(
            """UPDATE source_incidents SET ended=max(started,?),outcome=?
               WHERE source=? AND ended IS NULL""",
            (int(time.time()), outcome, str(cid)),
        )


def restore(db, active):
    blocked, pending = set(), set()
    if db is not None:
        for source, blocking in db.execute(
            "SELECT source,blocking FROM source_incidents WHERE ended IS NULL"
        ):
            cid = int(source)
            if cid in active:
                (blocked if blocking else pending).add(cid)
    return blocked, pending


def summary(db, reader):
    transient = reader.transient_sources if reader else set()
    denied = reader.denied_sources if reader else set()
    now = int(time.time())
    incidents = []
    for row in db.execute(
        "SELECT * FROM source_incidents ORDER BY ended IS NULL DESC,id DESC LIMIT ?", (RECENT,)
    ):
        cid = int(row["source"])
        chat = reader.chats.get(cid, {}) if reader else {}
        name = None
        if (
            chat.get("channel") and cid not in reader.left and cid not in denied
            and chat.get("visibility") != "denied" and cid not in reader.dialogs.banned.values()
            and (cid in reader.active or any(chat.get("positions", {}).values()))
        ):
            name = chat.get("name")
        ended = row["ended"]
        kind = row["kind"]
        if ended is None and cid in transient:
            kind = "transient"
        incidents.append({
            "name": name, "kind": kind, "reason": row["reason"], "code": row["code"],
            "lastReason": row["last_reason"], "lastCode": row["last_code"],
            "started": row["started"], "ended": ended,
            "duration": max(0, (ended if ended is not None else now) - row["started"]),
            "retries": row["retries"], "affected": row["affected"], "outcome": row["outcome"],
        })
    return {
        "transient": len(transient), "denied": len(denied),
        "affected": sum(affected(db, str(cid)) for cid in transient | denied),
        "incidents": incidents,
    }

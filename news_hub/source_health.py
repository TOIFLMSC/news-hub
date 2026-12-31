"""Bounded, content-free diagnostics for the availability of Telegram sources."""

import logging
import sqlite3
import time

from . import pilot

MAX_INCIDENTS = 512
RECENT = 30
log = logging.getLogger(__name__)
REASONS = {
    "getChat", "getChatHistory", "getForumTopicHistory", "getMessage", "getMessageProperties",
    "getFullRichMessage", "getSupergroup", "viewMessages", "openChat", "searchChatMessages",
    "updateSupergroup", "chatMemberStatusBanned", "chatMemberStatusLeft",
    "chatMemberStatusRestricted", "chatMemberStatusCreator", "restriction_info",
    "updateNewChat", "updateChatHasProtectedContent", "leaveChat", "exclude", "unavailable",
    "incompleteHistory",
}


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS source_incidents(
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL,
        reason TEXT NOT NULL, code INTEGER, started INTEGER NOT NULL,
        last_reason TEXT NOT NULL, last_code INTEGER, retries INTEGER NOT NULL DEFAULT 0,
        affected INTEGER NOT NULL, blocking INTEGER NOT NULL, ended INTEGER, outcome TEXT)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS source_incident_open
                  ON source_incidents(source) WHERE ended IS NULL""")


def journal(path, cid, kind=None, reason=None, code=None, *, blocking=True, outcome=None, count=None):
    """Use a separate transaction so even RAISE(ROLLBACK) cannot undo access changes."""
    if path is None:
        return False
    from . import store

    try:
        with store.transaction(path) as db:
            if kind is not None:
                record(db, cid, kind, reason, code, blocking=blocking, count=count)
            if outcome:
                finish(db, cid, outcome)
    except sqlite3.Error:
        log.warning("Source incident journal unavailable")
        return False
    return True


def affected(db, source):
    return pilot.example_counts(db, {source})[0]


def snapshot(db, source):
    """Read the count before the mandatory action removes posts or suspends ratings."""
    try:
        return affected(db, source)
    except sqlite3.Error:
        log.warning("Source incident count unavailable")
        return None


def record(db, cid, kind, reason, code=None, *, blocking=True, count=None):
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
        retry = code is not None or reason == "incompleteHistory"
        if not retry and tuple(previous) == (kind, reason):
            return
        db.execute(
            """UPDATE source_incidents SET kind=?,last_reason=?,last_code=?,retries=retries+?,
               blocking=max(blocking,?)
               WHERE source=? AND ended IS NULL""",
            (kind, reason, code, int(retry), blocking, source),
        )
        return
    if count is None:
        count = affected(db, source)
    db.execute(
        """INSERT INTO source_incidents(
           source,kind,reason,code,started,last_reason,last_code,affected,blocking)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (source, kind, reason, code, int(time.time()), reason, code, count, blocking),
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
    ratings, adjustments = pilot.example_counts(db, {str(cid) for cid in transient | denied})
    return {
        "transient": len(transient), "denied": len(denied),
        "affected": ratings, "adjustments": adjustments,
        "incidents": incidents,
    }

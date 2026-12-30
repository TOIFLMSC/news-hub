"""Advance the Telegram inbox only across explicit, still-current feed impressions."""

import json
import time

from fastapi import HTTPException

from . import albums, store
from .forum_reads import published
from .interactions import message_stamp
from .reader import eligible
from .telegram import TelegramError

MAX_UNREAD = 2048
MAX_PAGES = 64
RETRY_DELAY = 300


def active(reader, cid):
    chat = reader.chats.get(cid, {})
    return (
        cid in reader.active and cid in reader.checked and cid not in reader.excluded
        and chat.get("channel") and not chat.get("protected")
        and reader.tg.state == "ready" and not reader.tg.stopping
    )


def members(db, source, mid):
    return [r[0] for r in db.execute(
        "SELECT part FROM album_parts WHERE source=? AND mid=? ORDER BY part",
        (source, mid),
    )] or [mid]


def record(db, reader, item):
    """Called in the same transaction as mark(), before the job and body disappear."""
    row = db.execute(
        """SELECT p.revision, s.active AND NOT s.excluded AND p.mid>s.read_until
           AND (p.seen OR j.mid IS NOT NULL) AND f.mid IS NULL AND coalesce(r.label,'')!='ad'
           AND (a.mid IS NULL OR e.mid IS NOT NULL) AS allowed
           FROM posts p JOIN sources s ON s.id=p.source
           LEFT JOIN jobs j USING(source,mid) LEFT JOIN ad_flags f USING(source,mid)
           LEFT JOIN ratings r USING(source,mid,revision)
           LEFT JOIN ad_audit a USING(source,mid,revision)
           LEFT JOIN ad_exceptions e USING(source,mid,revision)
           WHERE p.source=? AND p.mid=?""",
        (item.source, item.mid),
    ).fetchone()
    if not row:
        raise KeyError("unknown original")
    if row["revision"] != item.revision:
        raise HTTPException(409, "Публикация изменилась. Обнови ленту.")
    cid = int(item.source)
    if not item.stamp or not row["allowed"] or not active(reader, cid):
        return
    parts = members(db, item.source, item.mid)
    if parts[-1] != item.mid:
        return
    db.execute(
        """INSERT INTO feed_reads(source,mid,revision,stamp,parts) VALUES(?,?,?,?,?)
           ON CONFLICT(source,mid) DO UPDATE SET legacy=0,stamp=excluded.stamp,parts=excluded.parts
           WHERE feed_reads.legacy AND NOT feed_reads.submitted""",
        (item.source, item.mid, item.revision, item.stamp, json.dumps(parts)),
    )
    reader.due[cid] = 0


def snapshot(chat, cid):
    head = chat.get("last_message")
    boundary, count = chat.get("last_read_inbox_message_id"), chat.get("unread_count")
    if (
        chat.get("id") != cid or chat.get("type", {}).get("@type") != "chatTypeSupergroup"
        or not chat["type"].get("is_channel")
        or chat.get("has_protected_content") is not False
        or chat.get("is_marked_as_unread") is not False
        or not isinstance(boundary, int) or boundary < 0
        or not isinstance(count, int) or not 0 < count <= MAX_UNREAD
        or not published(head, cid) or head["id"] <= boundary
    ):
        return None
    return boundary, count, head["id"]


async def history(reader, cid, state):
    """TDLib may return short pages. Require the anchor and count, never consecutive IDs."""
    boundary, count, head = state
    anchor = 0
    messages = []
    for _ in range(MAX_PAGES):
        page = await reader.page(cid, anchor, limit=100)
        if not page or not published(page[0], cid) or page[0]["id"] != (anchor or head):
            return
        if anchor and albums.key(page[0]) != albums.key(messages[-1]):
            return
        if anchor:
            page = page[1:]
        if not page:
            return
        for msg in page:
            if not published(msg, cid) or (messages and msg["id"] >= messages[-1]["id"]):
                return
            if msg["id"] <= boundary:
                if messages and albums.key(msg) and albums.key(msg) == albums.key(messages[-1]):
                    return
                return messages if len(messages) == count else None
            if (
                not eligible(msg) or not msg.get("date") or len(messages) >= count
                or (msg.get("content") or {}).get("@type") in (None, "messageUnsupported")
            ):
                return
            messages.append(msg)
        if not boundary and len(messages) == count:
            return messages
        anchor = messages[-1]["id"]


def prefix(db, cid, boundary, messages, now):
    """A missing, changed or already submitted group stops the entire prefix."""
    src = str(cid)
    rows = {row["mid"]: row for row in db.execute(
        """SELECT f.* FROM feed_reads f JOIN posts p USING(source,mid,revision)
           JOIN sources s ON s.id=p.source LEFT JOIN ad_flags a USING(source,mid)
           WHERE f.source=? AND s.active AND NOT s.excluded AND s.read_until=?
           AND p.seen AND a.mid IS NULL
           AND (NOT f.submitted OR (f.retry_at>0 AND f.retry_at<=?))
           AND (NOT f.legacy OR (EXISTS(
                SELECT 1 FROM audit t WHERE t.source=f.source AND t.mid=f.mid
                AND t.revision=f.revision)
                AND NOT EXISTS(SELECT 1 FROM audit t WHERE t.source=f.source
                AND t.mid=f.mid AND t.revision!=f.revision)))""",
        (src, boundary, now),
    )}
    ids = []
    ordered = [m["id"] for m in reversed(messages)]
    for parts in albums.groups(messages):
        mids = [p["id"] for p in parts]
        row = rows.get(mids[-1])
        if not row or mids != ordered[len(ids):len(ids)+len(mids)]:
            break
        # Old views lack a fingerprint for each album member.
        if row["legacy"] and albums.key(parts[0]):
            break
        if (
            (len(parts) == 1 and albums.key(parts[0]))
            or json.loads(row["parts"]) != mids
            or members(db, src, mids[-1]) != mids
            or row["revision"] != max(p.get("edit_date") or p["date"] for p in parts)
            or (not row["legacy"] and row["stamp"] != message_stamp(parts))
        ):
            break
        ids.extend(mids)
    if not ids:
        return []
    # A stale unread_count can agree with a truncated history. Never cross a
    # retained original or album member missing from the proposed interval.
    known = db.execute(
        """SELECT mid FROM posts WHERE source=? AND mid>? AND mid<=?
           UNION SELECT part FROM album_parts WHERE source=? AND part>? AND part<=?""",
        (src, boundary, ids[-1], src, boundary, ids[-1]),
    )
    return ids if {r[0] for r in known}.issubset(ids) else []


async def flush(reader, cid):
    with store.transaction(reader.path) as db:
        if not db.execute(
            """SELECT 1 FROM feed_reads WHERE source=? AND
               (NOT submitted OR (retry_at>0 AND retry_at<=?))""",
            (str(cid), int(time.time())),
        ).fetchone():
            return
    if not active(reader, cid) or reader.tg.connection != "Ready":
        return
    # This session token is also reset on TDLib disconnect, even if it reconnects
    # before the second getChat returns.
    epoch = reader.prompt_epoch
    version = reader.content_versions.get(cid, 0)
    state = snapshot(await reader.read_call("getChat", chat_id=cid), cid)
    if not state or not (messages := await history(reader, cid, state)):
        return
    current = snapshot(await reader.read_call("getChat", chat_id=cid), cid)
    if (
        current != state or epoch is not reader.prompt_epoch
        or version != reader.content_versions.get(cid, 0)
        or not active(reader, cid) or reader.tg.connection != "Ready"
        or reader.chats[cid].get("marked")
    ):
        return
    with store.transaction(reader.path) as db:
        now = int(time.time())
        ids = prefix(db, cid, state[0], messages, now)
        if not ids:
            return
        db.executemany(
            "UPDATE feed_reads SET submitted=1,retry_at=? WHERE source=? AND mid=?",
            ((now + RETRY_DELAY, str(cid), mid) for mid in ids),
        )
    # The reservation survives a crash before dispatch or a lost response.
    # Only an uncertain outcome can be retried, after a fresh history check.
    try:
        result = await reader.call(
            "viewMessages", chat_id=cid, message_ids=ids,
            source={"@type": "messageSourceOther"}, force_read=True,
        )
    except TelegramError as exc:
        if exc.channel_private:
            reader.unavailable(cid)
        if exc.code in (400, 403, 404, 429):
            with store.transaction(reader.path) as db:
                db.executemany(
                    "UPDATE feed_reads SET submitted=0,retry_at=0 WHERE source=? AND mid=?",
                    ((str(cid), mid) for mid in ids),
                )
        raise
    if result.get("@type") == "ok":
        with store.transaction(reader.path) as db:
            db.executemany(
                "UPDATE feed_reads SET retry_at=0 WHERE source=? AND mid=?",
                ((str(cid), mid) for mid in ids),
            )
            db.execute("UPDATE feed_read_state SET sent=sent+? WHERE id=1", (len(ids),))

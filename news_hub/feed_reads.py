"""Advance a channel inbox to a verified feed impression, without rating skipped posts."""

import json
import time

from fastapi import HTTPException

from . import albums, store
from .channel_access import can_analyze, can_process
from .forum_reads import published
from .interactions import message_stamp
from .telegram import TelegramError

MAX_UNREAD = 2048
MAX_PAGES = 64
RETRY_DELAY = 300


def active(reader, cid):
    return (
        cid in reader.active and cid in reader.checked and cid not in reader.excluded
        and can_analyze(reader, cid)
        and reader.tg.state == "ready" and not reader.tg.stopping
    )


def members(db, source, mid):
    return [r[0] for r in db.execute(
        "SELECT part FROM album_parts WHERE source=? AND mid=? ORDER BY part",
        (source, mid),
    )] or [mid]


def matches(reader, parts, cid, mid, revision, stamp):
    return (
        parts and parts[-1]["id"] == mid
        and all(
            published(p, cid) and can_process(reader, p) and p.get("date")
            and (p.get("content") or {}).get("@type") not in (None, "messageUnsupported")
            for p in parts
        )
        and (len(parts) > 1 or not albums.key(parts[0]))
        and max(p.get("edit_date") or p["date"] for p in parts) == revision
        and message_stamp(parts) == stamp
    )


def verify(reader, cid, item, parts, version, epoch):
    if not matches(reader, parts, cid, item.mid, item.revision, item.stamp):
        raise HTTPException(409, "Публикация изменилась. Обнови ленту.")
    if (
        not active(reader, cid) or epoch is not reader.prompt_epoch
        or version != reader.content_versions.get(cid, 0)
    ):
        raise HTTPException(503, "Повтори после проверки канала.")


def record(db, reader, item):
    """Only a verified All action can queue a Telegram impression."""
    if item.mode != "all" or not item.proof or item.label not in ("seen", "like"):
        return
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
    if not item.stamp or not row["allowed"]:
        return
    # The persisted source can be waiting for its first scan after a restart.
    # Dispatch still needs a verified channel and a fresh fingerprint in flush().
    if (
        cid not in reader.active or cid in reader.excluded
        or (cid in reader.chats and not can_analyze(reader, cid))
    ):
        raise HTTPException(503, "Повтори после проверки канала.")
    parts = members(db, item.source, item.mid)
    if parts[-1] != item.mid:
        return
    db.execute(
        """INSERT INTO feed_reads(source,mid,revision,stamp,parts,jump,authorized)
           SELECT ?,?,?,?,?,1,1 WHERE NOT EXISTS(
             SELECT 1 FROM feed_quarantine WHERE source=? AND mid=? AND submitted)
           ON CONFLICT(source,mid) DO UPDATE SET legacy=0,jump=1,stamp=excluded.stamp,
             parts=excluded.parts,revision=excluded.revision
           WHERE NOT feed_reads.submitted""",
        (item.source, item.mid, item.revision, item.stamp, json.dumps(parts), item.source, item.mid),
    )
    reader.due[cid] = 0


def snapshot(reader, chat, cid):
    head = chat.get("last_message")
    boundary, count = chat.get("last_read_inbox_message_id"), chat.get("unread_count")
    if (
        chat.get("id") != cid or chat.get("type", {}).get("@type") != "chatTypeSupergroup"
        or not chat["type"].get("is_channel")
        or not can_analyze(reader, cid)
        or chat.get("has_protected_content") is not reader.chats[cid].get("protected", False)
        or (chat.get("has_protected_content")
            and chat["type"].get("supergroup_id") != reader.channel_groups.get(cid))
        or chat.get("is_marked_as_unread") is not False
        or not isinstance(boundary, int) or boundary < 0
        or not isinstance(count, int) or count <= 0
        or not published(head, cid) or head["id"] <= boundary
    ):
        return None
    return boundary, count, head["id"]


async def history(reader, cid, state):
    """TDLib may return short pages. Require the anchor and count, never consecutive IDs."""
    boundary, count, head = state
    if count > MAX_UNREAD:
        return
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
                not can_process(reader, msg) or not msg.get("date") or len(messages) >= count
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
           WHERE f.source=? AND f.authorized AND s.active AND NOT s.excluded AND s.read_until=?
           AND p.seen AND a.mid IS NULL AND NOT f.jump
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


def pending(db, cid, now):
    # A later successful or uncertain dispatch already covers any earlier view.
    return db.execute(
        """SELECT f.* FROM feed_reads f JOIN posts p USING(source,mid,revision)
           JOIN sources s ON s.id=p.source LEFT JOIN ad_flags a USING(source,mid)
           WHERE f.source=? AND f.authorized AND s.active AND NOT s.excluded AND p.seen
           AND f.mid>s.read_until AND a.mid IS NULL
           AND (NOT f.submitted OR (f.retry_at>0 AND f.retry_at<=?))
           AND NOT EXISTS(SELECT 1 FROM feed_reads sent WHERE sent.source=f.source
                          AND sent.submitted AND sent.mid>f.mid)
           ORDER BY (f.jump!=0) DESC,f.mid DESC""",
        (str(cid), now),
    ).fetchall()


async def target(reader, cid, row, state):
    boundary, _, head = state
    mid = row["mid"]
    if not boundary < mid <= head:
        return
    try:
        msg = await reader.message(cid, mid)
    except TelegramError as exc:
        if exc.code != 404 or exc.channel_private:
            raise
        return
    if not published(msg, cid) or msg["id"] != mid:
        return
    parts = await reader.parts(msg)
    if matches(reader, parts, cid, mid, row["revision"], row["stamp"]):
        ids = [p["id"] for p in parts]
        if ids[0] > boundary and json.loads(row["parts"]) == ids:
            return ids


async def flush(reader, cid, *, complete=True):
    with store.transaction(reader.path) as db:
        rows = pending(db, cid, int(time.time()))
    if not rows or (not rows[0]["jump"] and not complete):
        return
    if not active(reader, cid) or reader.tg.connection != "Ready":
        return
    # This session token is also reset on TDLib disconnect, even if it reconnects
    # before the second getChat returns.
    epoch = reader.prompt_epoch
    version = reader.content_versions.get(cid, 0)
    state = snapshot(reader, await reader.read_call("getChat", chat_id=cid), cid)
    if not state:
        return
    rejected = []
    selected = None
    for row in rows:
        if row["jump"]:
            if ids := await target(reader, cid, row, state):
                selected = row
                break
            rejected.append(row["mid"])
        elif complete and (messages := await history(reader, cid, state)):
            selected = row
            break
        else:
            break
    current = snapshot(reader, await reader.read_call("getChat", chat_id=cid), cid)
    if (
        current != state or epoch is not reader.prompt_epoch
        or version != reader.content_versions.get(cid, 0)
        or not active(reader, cid) or reader.tg.connection != "Ready"
        or reader.chats[cid].get("marked")
    ):
        return
    with store.transaction(reader.path) as db:
        now = int(time.time())
        current_rows = pending(db, cid, now)
        if current_rows != rows:
            return
        # 0 is the old contiguous prefix, 1 hides the proposed interval, and
        # 2 waits for fresh proof without hiding any skipped posts. A truncated
        # album can become complete on the next scan. Transport errors leave
        # the original receipt untouched.
        db.executemany(
            "UPDATE feed_reads SET jump=2 WHERE source=? AND mid=? AND jump=1",
            ((str(cid), mid) for mid in rejected),
        )
        if not selected:
            return
        if selected["jump"]:
            boundary = db.execute(
                "SELECT read_until FROM sources WHERE id=?", (str(cid),)
            ).fetchone()[0]
            if boundary != state[0]:
                return
            if members(db, str(cid), selected["mid"]) != ids:
                db.execute(
                    "UPDATE feed_reads SET jump=2 WHERE source=? AND mid=?",
                    (str(cid), selected["mid"]),
                )
                return
            if selected["jump"] == 2:
                db.execute(
                    "UPDATE feed_reads SET jump=1 WHERE source=? AND mid=?",
                    (str(cid), selected["mid"]),
                )
        else:
            ids = prefix(db, cid, state[0], messages, now)
            if not ids:
                return
        reserved = [selected["mid"]] if selected["jump"] else ids
        db.executemany(
            "UPDATE feed_reads SET submitted=1,retry_at=? WHERE source=? AND mid=?",
            ((now + RETRY_DELAY, str(cid), mid) for mid in reserved),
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
            reader.unavailable(cid, reason="viewMessages", code=exc.code)
        if exc.code in (400, 403, 404, 429):
            with store.transaction(reader.path) as db:
                db.executemany(
                    "UPDATE feed_reads SET submitted=0,retry_at=0 WHERE source=? AND mid=?",
                    ((str(cid), mid) for mid in reserved),
                )
        raise
    if result.get("@type") == "ok":
        with store.transaction(reader.path) as db:
            db.executemany(
                "UPDATE feed_reads SET retry_at=0 WHERE source=? AND mid=?",
                ((str(cid), mid) for mid in reserved),
            )
            db.execute("UPDATE feed_read_state SET sent=sent+? WHERE id=1", (len(ids),))

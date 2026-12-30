"""Optional reply context for selected channel posts. No read receipts or ingestion."""

import asyncio
import json
import secrets
import sqlite3
import time
from collections import OrderedDict
from contextlib import closing

from . import promotions
from .albums import parent
from .channel_access import can_analyze, can_process
from .reader import combined, window_id
from .telegram import TelegramError

SPAN = 48 * 3600
MAX_POSTS = 6


def available(reader, cid):
    return (
        cid in reader.active
        and cid in reader.checked
        and can_analyze(reader, cid)
    )


def valid(reader, parts, cid, mid, since):
    return bool(
        parts
        and any(p["id"] == mid for p in parts)
        and all(
            p["chat_id"] == cid
            and p["date"] >= since
            and can_process(reader, p)
            and not p["content"].get("is_secret")
            for p in parts
        )
    )


def permitted(db, parts, *, anchor=False, editing=False):
    """Recheck live flags and revision. A compacted post has no stored body."""
    m = parts[-1]
    key = str(m["chat_id"]), m["id"]
    revision = max(p.get("edit_date") or p["date"] for p in parts)
    row = db.execute(
        """SELECT s.active, p.revision, r.label, f.mid, a.mid, e.mid,
        p.seen, s.read_until, j.mid, j.score >= (SELECT threshold FROM pilot)
        FROM sources s
        LEFT JOIN posts p ON p.source=s.id AND p.mid=?
        LEFT JOIN jobs j ON j.source=p.source AND j.mid=p.mid
        LEFT JOIN ratings r ON r.source=p.source AND r.mid=p.mid AND r.revision=p.revision
        LEFT JOIN ad_flags f ON f.source=s.id AND f.mid=?
        LEFT JOIN ad_audit a ON a.source=s.id AND a.mid=? AND a.revision=?
        LEFT JOIN ad_exceptions e ON e.source=s.id AND e.mid=? AND e.revision=?
        WHERE s.id=?""",
        (key[1], key[1], key[1], revision, key[1], revision, key[0]),
    ).fetchone()
    if not row or not row[0] or row[1] not in (None, revision) or row[2] == "ad" or row[3]:
        return False
    if anchor:
        # A read receipt can remove the job while we are resolving the thread.
        if row[8] is not None and not row[9]:
            return False
    elif not editing and (row[6] or key[1] <= (row[7] or 0)):
        return False
    return bool(row[5]) or not (row[4] or promotions.signals(combined(parts))[0])


def editable_series(db, originals):
    """One connected component of direct replies, including replies to album parts."""
    members = set()
    for i, parts in enumerate(sorted(originals, key=lambda g: g[0]["id"])):
        if i and parent(parts) not in members:
            return False
        if not permitted(db, parts, editing=True) or any(
            p["content"].get("is_secret") or p["id"] in members for p in parts
        ):
            return False
        members.update(p["id"] for p in parts)
    return bool(members)


def filter_quote(db, msg):
    """Do not re-fetch an excluded promotion through the compact quote path."""
    q = msg.get("replyTo")
    if not q or q["source"] != msg["source"]:
        return
    blocked = db.execute(
        """WITH target AS (SELECT ? source,coalesce(
        (SELECT mid FROM album_parts WHERE source=? AND part=?),?) mid)
        SELECT 1 FROM target t LEFT JOIN posts p USING(source,mid)
        LEFT JOIN ratings r USING(source,mid,revision)
        LEFT JOIN ad_flags f USING(source,mid)
        LEFT JOIN ad_audit a ON a.source=t.source AND a.mid=t.mid
          AND (p.revision IS NULL OR a.revision=p.revision)
        LEFT JOIN ad_exceptions e ON e.source=t.source AND e.mid=t.mid AND e.revision=p.revision
        WHERE r.label='ad' OR f.mid IS NOT NULL OR (a.mid IS NOT NULL AND e.mid IS NULL)""",
        (q["source"], q["source"], int(q["mid"]), int(q["mid"])),
    ).fetchone()
    if blocked:
        msg.update(replyTo=None, reply="")
        msg.pop("replyRef", None)


class Series:
    """Short-lived references bind an eligible anchor to its original reader window."""

    def __init__(self):
        self.refs = OrderedDict()
        self.slots = asyncio.Semaphore(3)

    def offer(self, msg, parts, selected, *, legacy=False):
        if not msg.get("replyTo"):
            return
        q = msg["replyTo"]
        if q["source"] != msg["source"]:
            # Use only the embedded preview for another chat.
            q["pending"] = False
            return
        if not selected or not parent(parts) or parts[0]["date"] < time.time() - SPAN:
            return
        ref = secrets.token_urlsafe(16)
        self.refs[ref] = (
            window_id.get(),
            time.monotonic() + 900,
            parts[-1]["chat_id"],
            parts[-1]["id"],
            msg["revision"],
            legacy,
        )
        if len(self.refs) > 1024:
            self.refs.popitem(last=False)
        msg["replyRef"] = ref

    async def get(self, reader, ref):
        ticket = self.refs.get(ref)
        if not ticket or ticket[0] != window_id.get() or ticket[1] <= time.monotonic():
            return []
        cid, mid, revision, legacy = ticket[2:]
        if not available(reader, cid):
            return []
        version = reader.content_versions.get(cid, 0)
        since = int(time.time()) - SPAN
        older, newer = [], []

        async def resolve(key):
            m = await reader.message(cid, key)
            if m.get("chat_id") != cid or m.get("id") != key or not valid(reader, [m], cid, key, since):
                return []
            parts = await reader.parts(m)
            return parts if valid(reader, parts, cid, key, since) else []

        try:
            async with asyncio.timeout(4), self.slots:
                anchor = await resolve(mid)
                if (
                    not anchor
                    or anchor[-1]["id"] != mid
                    or not parent(anchor)
                    or max(p.get("edit_date") or p["date"] for p in anchor) != revision
                ):
                    return []
                child = anchor
                while len(older) < MAX_POSTS - 1 and (key := parent(child)):
                    parts = await resolve(key)
                    if (
                        not parts
                        or parts[-1]["id"] >= child[0]["id"]
                        or parts[-1]["date"] > child[0]["date"]
                    ):
                        break
                    older.append(parts)
                    child = parts
                if not older:
                    return []
                # Also include a direct continuation when the selected post is in the middle.
                if len(older) < MAX_POSTS - 1:
                    following = await reader.page(cid, mid, -24, 25)
                    tail = anchor
                    for m in sorted(following, key=lambda x: x["id"]):
                        if (
                            m["chat_id"] != cid
                            or m["id"] <= tail[-1]["id"]
                            or parent([m]) not in {p["id"] for p in tail}
                        ):
                            continue
                        parts = await reader.parts(m)
                        if (
                            not valid(reader, parts, cid, m["id"], since)
                            or parts[0]["id"] <= tail[-1]["id"]
                            or parts[0]["date"] < tail[-1]["date"]
                            or parent(parts) not in {p["id"] for p in tail}
                        ):
                            break
                        newer.append(parts)
                        tail = parts
                        if len(older) + len(newer) == MAX_POSTS - 1:
                            break
        except (TelegramError, TimeoutError) as exc:
            if isinstance(exc, TelegramError):
                if exc.code in (401, 429):
                    raise
                if exc.channel_private or exc.code == 403:
                    return []
            if not older:
                return []
        if not available(reader, cid) or reader.content_versions.get(cid, 0) != version:
            return []
        try:
            with closing(sqlite3.connect(reader.path, timeout=0.05)) as db:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                if not permitted(db, anchor, anchor=True) or not permitted(db, older[0]):
                    return []
                for side in (older, newer):
                    for i, parts in enumerate(side):
                        if not permitted(db, parts):
                            del side[i:]
                            break
                manual = {
                    mid: (category, bool(broad))
                    for mid, category, broad in db.execute(
                        """SELECT c.mid,c.category,b.mid IS NOT NULL
                        FROM corrections c JOIN posts USING(source,mid,revision)
                        LEFT JOIN broad_topics b USING(source,mid,revision,category)
                        WHERE c.source=? AND c.mid IN (SELECT value FROM json_each(?))""",
                        (str(cid), json.dumps([g[-1]["id"] for g in older + newer])),
                    )
                }
        except sqlite3.OperationalError:
            return []
        index = {(cid, p["id"]): p for group in [anchor, *older, *newer] for p in group}
        result = []
        for group in [*reversed(older), *newer]:
            msg = reader.bundle(group, index)
            if q := msg.get("replyTo"):
                if (int(q["source"]), int(q["mid"])) not in index:
                    msg.update(replyTo=None, reply="")
                else:
                    q["pending"] = False
            msg["manualTopic"], msg["broadTopic"] = manual.get(group[-1]["id"], (None, False))
            if legacy:
                msg["manualTopic"] = {"military": "politics", "it": "tech"}.get(
                    msg["manualTopic"], msg["manualTopic"]
                )
            result.append(dict(msg, name=reader.chats[cid]["name"], rateable=False))
        return result

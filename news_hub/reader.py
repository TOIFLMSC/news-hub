"""Telegram history stays in TDLib. Only selected channel originals enter SQLite."""

import asyncio
import base64
import hashlib
import shutil
import time
from contextlib import suppress
from pathlib import Path

from . import store
from .telegram import TelegramError


def channel(chat):
    return bool(chat["type"].get("is_channel"))


def eligible(m):
    return (
        m.get("is_channel_post")
        and not m.get("is_outgoing")
        and not m.get("self_destruct_type")
        and m.get("can_be_saved", False)
        and not m.get("restriction_info")
    )


def body(msg):
    data = msg.get("content", {})
    field = data.get("text") or data.get("caption") or {}
    return field.get("text", "") if isinstance(field, dict) else ""


def media(msg):
    c = msg["content"]
    if c.get("is_secret") or msg.get("self_destruct_type"):
        return None
    if c["@type"] == "messagePhoto":
        sizes = [s for s in c["photo"]["sizes"] if s["type"] not in ("i", "t")]
        if sizes:
            size = max(sizes, key=lambda s: min(1280, s["width"]))
            return size["photo"], "image/jpeg", size["width"], size["height"]
    for kind, mime in (
        ("video", "video/mp4"),
        ("video_note", "video/mp4"),
        ("animation", "video/mp4"),
        ("audio", "audio/mpeg"),
        ("voice_note", "audio/ogg"),
    ):
        if kind in c and c[kind] and kind in c[kind]:
            data = c[kind]
            mt = data.get("mime_type", mime)
            if mt not in (
                "video/mp4",
                "video/webm",
                "audio/ogg",
                "audio/mp4",
                "audio/mpeg",
                "audio/wav",
            ):
                mt = mime
            return data[kind], mt, data.get("width", 0), data.get("height", 0)
    return None


def present(msg):
    data = msg["content"]
    result = {
        "mid": str(msg["id"]),
        "source": str(msg["chat_id"]),
        "published": msg["date"],
        "body": body(msg),
        "kind": data["@type"],
        "album": str(msg.get("media_album_id", "0")),
        "out": msg.get("is_outgoing", False),
        "rateable": bool(eligible(msg)),
    }
    media_info = media(msg)
    if media_info:
        file, mime, w, h = media_info
        size = file.get("size") or file.get("expected_size")
        if size:
            result["media"] = {
                "mime": mime,
                "width": w,
                "height": h,
                "spoiler": data.get("has_spoiler", False),
            }
    return result


def folder_key(cl):
    if cl["@type"] == "chatListFolder":
        return str(cl["chat_folder_id"])
    return "archive" if cl["@type"] == "chatListArchive" else "main"


def original(db, m):
    store.ingest(
        db,
        str(m["chat_id"]),
        m["id"],
        m["date"],
        body(m),
        m.get("edit_date") or m["date"],
        kind="channel",
    )


class Reader:
    def __init__(self, tg):
        self.tg = tg
        self.path = tg.path
        self.call = tg.call
        self.file_lock = asyncio.Lock()
        self.chat_lock = asyncio.Lock()
        self.clear()

    def clear(self):
        self.folders = {}
        self.chats = {}
        self.active = set()
        self.checked = set()
        self.opened = None
        self.due = {}
        self.paused = False
        self.full = set()
        self.loads = set()

    def start(self):
        with store.transaction(self.path) as db:
            self.active = {int(r[0]) for r in db.execute("SELECT id FROM sources WHERE active")}
        self.due = dict.fromkeys(self.active, 0)
        for key in ("main", "archive"):
            self.tg.background(self.load(key))
        self.tg.background(self.sync())

    def remember(self, c):
        cid = c["id"]
        if c["type"]["@type"] == "chatTypeSecret":
            return
        self.chats[cid] = {
            "id": str(cid),
            "name": c["title"],
            "channel": channel(c),
            "protected": c.get("has_protected_content", False),
            "saved": c["type"].get("user_id") == self.tg.me,
            "unread": c["unread_count"],
            "boundary": c.get("last_read_inbox_message_id"),
            "positions": {folder_key(p["list"]): int(p["order"]) for p in c.get("positions", [])},
            "preview": body(c.get("last_message") or {})[:90],
        }

    def update(self, e):
        typ = e["@type"]
        if typ == "updateChatFolders":
            self.folders = {str(f["id"]): f["name"]["text"]["text"] for f in e["chat_folders"]}
        if typ == "updateNewChat":
            self.remember(e["chat"])
        cid = e.get("chat_id") or (e.get("message") or {}).get("chat_id")
        c = self.chats.get(cid)
        if c:
            if typ == "updateChatHasProtectedContent":
                c["protected"] = e["has_protected_content"]
            if typ == "updateChatPosition":
                p = e["position"]
                c["positions"][folder_key(p["list"])] = int(p["order"])
            if typ == "updateChatLastMessage":
                c["preview"] = body(e.get("last_message") or {})[:90]
                c["positions"] = {folder_key(p["list"]): int(p["order"]) for p in e["positions"]}
            if typ == "updateChatTitle":
                c["name"] = e["title"]
            if typ == "updateChatReadInbox":
                c.update(boundary=e["last_read_inbox_message_id"], unread=e["unread_count"])
        if self.tg.state != "ready" or cid not in self.active:
            return
        if typ == "updateChatHasProtectedContent" and e["has_protected_content"]:
            self.revoke(cid)
        elif typ == "updateNewMessage":
            self.due[cid] = 0
        elif typ == "updateChatReadInbox":
            with store.transaction(self.path) as db:
                store.read_to(db, str(cid), e["last_read_inbox_message_id"])
        elif typ == "updateDeleteMessages" and e.get("is_permanent") and not e.get("from_cache"):
            with store.transaction(self.path) as db:
                db.executemany(
                    "DELETE FROM posts WHERE source=? AND mid=?",
                    [(str(cid), i) for i in e["message_ids"]],
                )
                store._refresh(db)
        elif typ == "updateMessageContent":
            with store.transaction(self.path) as db:
                mid = e["message_id"]
                # Replace the queued revision atomically. Never mutate an existing vote.
                if db.execute(
                    "SELECT 1 FROM jobs WHERE source=? AND mid=?", (str(cid), mid)
                ).fetchone():
                    db.execute(
                        "UPDATE posts SET body=?,revision=revision+1 WHERE source=? AND mid=?",
                        (body({"content": e["new_content"]}), str(cid), mid),
                    )
                    db.execute(
                        "UPDATE jobs SET lease=NULL,expires=NULL,score=NULL,pending=1 WHERE source=? AND mid=?",
                        (str(cid), mid),
                    )

    def revoke(self, cid):
        self.active.discard(cid)
        self.checked.discard(cid)
        self.due.pop(cid, None)
        with store.transaction(self.path) as db:
            store.exclude(db, str(cid))
            db.execute("DELETE FROM posts WHERE source=?", (str(cid),))
            store._refresh(db)

    async def load(self, key):
        if key in self.loads or key in self.full:
            return
        self.loads.add(key)
        try:
            cl = {"@type": "chatListArchive" if key == "archive" else "chatListMain"}
            if key not in ("main", "archive"):
                cl = {"@type": "chatListFolder", "chat_folder_id": int(key)}
            while self.tg.state == "ready":
                await self.call("loadChats", chat_list=cl, limit=100)
                await asyncio.sleep(0.3)
        except TelegramError as exc:
            if exc.code == 404:
                self.full.add(key)
        finally:
            self.loads.discard(key)

    def directory(self, key):
        if key not in ("active", "main", "archive") and key not in self.folders:
            raise TelegramError(404)
        if key != "active" and key not in self.full:
            self.tg.background(self.load(key))
        rows = []
        for cid, c in self.chats.items():
            pos = c["positions"].get(key, 0)
            if not (cid in self.active if key == "active" else pos):
                continue
            rows.append(dict(c, active=cid in self.active))
        rows.sort(key=lambda c: (c["positions"].get(key, 0), int(c["id"])), reverse=True)
        return {
            "chats": rows,
            "folders": self.folders,
            "total": len(self.active),
            "paused": self.paused,
            "loading": key != "active" and key not in self.full,
        }

    async def chat(self, cid):
        chat = await self.call("getChat", chat_id=cid)
        if chat["type"]["@type"] == "chatTypeSecret":
            raise TelegramError(403)
        self.remember(chat)
        return chat

    async def message(self, cid, mid):
        return await self.call("getMessage", chat_id=cid, message_id=mid)

    async def switch(self, cid):
        async with self.chat_lock:
            await self._switch(cid)

    async def _switch(self, cid):
        if self.opened and self.opened != cid:
            with suppress(TelegramError):
                await self.call("closeChat", chat_id=self.opened)
            self.opened = None
        if cid and cid != self.opened:
            await self.chat(cid)
            await self.call("openChat", chat_id=cid)
            self.opened = cid

    async def page(self, cid, start=0, offset=0, limit=40):
        reply = await self.call(
            "getChatHistory",
            chat_id=cid,
            from_message_id=start,
            offset=offset,
            limit=limit,
            only_local=False,
        )
        return reply["messages"]

    async def history(self, cid, anchor, direction):
        if cid != self.opened:
            raise TelegramError(409)
        c = self.chats[cid]
        if not anchor and direction == "first" and c["unread"]:
            anchor = c["boundary"] or 0
        newer = direction == "after"
        msgs = await self.page(
            cid, anchor, -39 if newer else (-20 if anchor and direction == "first" else 0)
        )
        if direction in ("after", "before"):
            msgs = [m for m in msgs if (m["id"] > anchor if newer else m["id"] < anchor)]
        with store.transaction(self.path) as db:
            ratings = {
                r["mid"]: r["label"]
                for r in db.execute("SELECT mid,label FROM ratings WHERE source=?", (str(cid),))
            }
            blocked = db.execute("SELECT excluded FROM sources WHERE id=?", (str(cid),)).fetchone()
        return {
            "gap": direction == "first"
            and c["unread"] > 0
            and not c["boundary"]
            and len(msgs) < c["unread"],
            "messages": [dict(present(m), label=ratings.get(m["id"])) for m in reversed(msgs)],
            "excluded": bool(blocked and blocked[0]),
            "boundary": str(c["boundary"] or 0),
        }

    async def decide(self, cid, mid, label):
        chat = await self.chat(cid)
        if not channel(chat) or chat.get("has_protected_content"):
            raise TelegramError(403)
        m = await self.message(cid, mid)
        if not eligible(m):
            raise TelegramError(403)
        with store.transaction(self.path) as db:
            if not store.room(db, self.path):
                raise TelegramError(507)
            if chat.get("last_read_inbox_message_id") is not None:
                store.read_to(db, str(cid), chat["last_read_inbox_message_id"])
            original(db, m)
            store.rate(db, str(cid), mid, label)
        self.active.add(cid)
        self.due[cid] = 0

    async def sync(self):
        while self.tg.state == "ready" and not self.tg.stopping:
            now = time.monotonic()
            cid = min(self.due, key=self.due.get, default=None)
            if cid is None or self.due[cid] > now:
                await asyncio.sleep(1)
                continue
            self.due[cid] = now + 300
            try:
                with store.transaction(self.path) as db:
                    self.paused = not store.room(db, self.path)
                if self.paused:
                    self.due[cid] = now + 30
                    await asyncio.sleep(10)
                    continue
                await self.scan(cid)
            except TelegramError as exc:
                if exc.code in (400, 404):
                    self.due[cid] = time.monotonic() + 15
                if exc.code == 429:
                    await asyncio.sleep(60)
            await asyncio.sleep(0.45)

    async def scan(self, cid):
        chat = await self.chat(cid)
        src = str(cid)
        boundary = chat.get("last_read_inbox_message_id")
        if chat.get("has_protected_content"):
            self.revoke(cid)
            return
        if not channel(chat) or boundary is None or cid not in self.active:
            return
        with store.transaction(self.path) as db:
            store.read_to(db, src, boundary)
            self.checked.add(cid)
            db.execute("INSERT OR IGNORE INTO scans(source) VALUES(?)", (src,))
            cursor, high, synced = db.execute(
                "SELECT cursor,high,synced FROM scans WHERE source=?", (src,)
            ).fetchone()
        msgs = await self.page(cid, cursor, limit=64)
        if cid not in self.active or self.tg.state != "ready":
            return
        if cursor:
            msgs = [m for m in msgs if m["id"] < cursor]
        high = max([high, *[m["id"] for m in msgs]])
        low = min((m["id"] for m in msgs), default=0)
        with store.transaction(self.path) as db:
            row = db.execute(
                "SELECT read_until FROM sources WHERE id=? AND active", (src,)
            ).fetchone()
            if not row or not store.room(db, self.path):
                return
            stop = max(row[0], synced)
            for m in msgs:
                if m["id"] > stop and eligible(m):
                    original(db, m)
            store.compact(db, src)
            if low <= stop:
                db.execute(
                    "UPDATE scans SET cursor=0,high=0,synced=? WHERE source=?",
                    (max(high, synced), src),
                )
            else:
                db.execute("UPDATE scans SET cursor=?,high=? WHERE source=?", (low, high, src))
                self.due[cid] = time.monotonic()

    async def examples(self, known):
        with store.transaction(self.path) as db:
            rows = db.execute("""SELECT r.* FROM ratings r JOIN posts p USING(source,mid,revision)
                WHERE label IN ('like','dislike','topic') ORDER BY r.rowid DESC LIMIT 256""").fetchall()
        keys = {}
        fresh = {}
        for r in rows:
            chat = self.chats.get(int(r["source"]))
            if not chat or chat.get("protected") or not chat["channel"]:
                continue
            key = hashlib.sha256(f"{r['source']}/{r['mid']}/{r['revision']}".encode()).hexdigest()
            keys[key] = r["label"]
            if key in known or len(fresh) >= 16:
                continue
            try:
                m = await self.message(int(r["source"]), r["mid"])
                if (m.get("edit_date") or m["date"]) == r["revision"] and eligible(m):
                    fresh[key] = body(m)
            except TelegramError:
                continue
        return {"labels": keys, "texts": fresh}

    async def chunk(self, file_id, start, count):
        async with self.file_lock:
            if shutil.disk_usage(Path(self.tg.config["files_directory"])).free < 16 * 1024**2:
                raise TelegramError(507)
            try:
                await self.call(
                    "downloadFile",
                    file_id=file_id,
                    priority=16,
                    offset=start,
                    limit=count,
                    synchronous=True,
                    timeout=40,
                )
                part = await self.call("readFilePart", file_id=file_id, offset=start, count=count)
                data = base64.b64decode(part["data"])
                if len(data) != count:
                    raise TelegramError(502)
                return data
            except (TelegramError, asyncio.CancelledError):
                with suppress(TelegramError):
                    await self.call("cancelDownloadFile", file_id=file_id, only_if_pending=False)
                raise
            finally:
                with suppress(TelegramError):
                    await self.call("deleteFile", file_id=file_id)

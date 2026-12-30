"""Resolve Telegram forwards and apply an explicitly confirmed channel subscription."""

import asyncio
import secrets
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from . import store
from .channel_access import can_analyze, can_process
from .dialogs import forum_id
from .forward import fingerprint, owner
from .gallery import check_access
from .interactions import message_stamp
from .reader import channel, original, window_id
from .telegram import TelegramError


class Reference(BaseModel, extra="forbid"):
    ref: str = Field(pattern=r"^[\w-]{32}$")


class Channel(BaseModel, extra="forbid"):
    source: int = Field(lt=0, gt=-(2**53))


@dataclass(frozen=True)
class Forward:
    source: int
    mid: int
    target: int
    origin: int
    proof: str


class ChangedPublication(HTTPException):
    """An approved request can be retired only on a verified change of its input."""


def unchanged(condition):
    if not condition:
        raise ChangedPublication(409, "Публикация изменилась. Открой её снова.")


def require(condition, why="Публикация или доступ изменились. Открой её снова."):
    if not condition:
        raise HTTPException(409, why)


def forwarded(parts):
    origins = [
        (part.get("forward_info") or {}).get("origin") or {} for part in parts
    ]
    links = [
        (o["chat_id"], o["message_id"])
        for o in origins
        if o.get("@type") == "messageOriginChannel" and o.get("chat_id") and o.get("message_id")
    ]
    if not links or len(links) != len(parts) or len({cid for cid, _ in links}) != 1:
        return None
    cid, mid = links[0]
    if cid >= 0 or mid <= 0:
        return None
    proof = fingerprint([message_stamp(parts), links]).hex()
    return Forward(parts[-1]["chat_id"], parts[-1]["id"], cid, mid, proof)


class Origins:
    def __init__(self, reader):
        self.r = reader
        self.refs = {}
        self.tickets = {}
        self.media = {}
        self.lock = asyncio.Lock()
        self.next_check = 0
        self.cursor = ""
        self.rejoins = {}

    def recheck(self, cid):
        if cid in self.r.left:
            self.rejoins.setdefault(cid, 0)
            self.next_check = 0

    @staticmethod
    def issue(cache, value, timeout):
        if len(cache) >= 4096:
            cache.pop(next(iter(cache)))
        token = secrets.token_urlsafe(24)
        cache[token] = (time.monotonic() + timeout, window_id.get(), value)
        return token

    @staticmethod
    def get(cache, token, *, consume=False):
        item = cache.get(token)
        require(item and item[0] > time.monotonic() and item[1] == window_id.get())
        if consume:
            del cache[token]
        return item[2]

    def reference(self, parts):
        link = forwarded(parts)
        if link:
            return self.issue(self.refs, link, 3600)

    def snapshot(self, cid):
        r = self.r
        check_access(r, cid)
        return cid, r.content_versions.get(cid, 0), r.playback_epoch.get(cid, 0)

    def validate(self, *snapshots):
        for cid, version, epoch in snapshots:
            check_access(self.r, cid, epoch)
            require(version == self.r.content_versions.get(cid, 0))

    def check_media(self, ref, cid, mid):
        source, stamps, snapshots = self.get(self.media, ref)
        require(cid == source and mid in stamps)
        self.validate(*snapshots)
        return stamps[mid]

    async def parts(self, cid, mid, *snapshots):
        self.validate(*snapshots)
        msg = await self.r.message(cid, mid)
        self.validate(*snapshots)
        require(msg["chat_id"] == cid and msg["id"] == mid)
        parts = await self.r.parts(msg)
        self.validate(*snapshots)
        require(
            0 < len(parts) <= 10 and all(
                p["chat_id"] == cid and not p.get("restriction_info")
                and not p.get("self_destruct_type") for p in parts
            )
        )
        return parts

    def liked(self, db, link):
        return db.execute(
            """SELECT p.revision FROM ratings r JOIN posts p USING(source,mid,revision)
            JOIN sources s ON s.id=p.source WHERE source=? AND mid=? AND r.label='like'
            AND s.active AND NOT s.excluded AND NOT EXISTS(
              SELECT 1 FROM private_posts x WHERE x.source=p.source AND x.mid=p.mid AND x.suspended)""", (str(link.source), link.mid)
        ).fetchone()

    async def verify(self, link, *, like=False, background=False):
        r = self.r
        if background:
            chat = await r.chat(link.source)
            require(chat["id"] == link.source and channel(chat))
        require(link.source not in r.blocked and link.source in r.chats)
        require(background or r.opened == link.source or link.source in r.active)
        if r.chats[link.source].get("channel"):
            await r.confirm_visibility(link.source)
        source = self.snapshot(link.source)
        parts = await self.parts(link.source, link.mid, source)
        unchanged(forwarded(parts) == link)
        if like:
            require(all(can_process(r, p) for p in parts))
            with store.transaction(r.path) as db:
                rating = self.liked(db, link)
                require(rating and rating[0] == max(p.get("edit_date") or p["date"] for p in parts))
        elif link.source == r.opened and r.topic:
            require(all(forum_id(p) == r.topic for p in parts))
        elif link.source != r.opened:
            require(link.source in r.checked)
        return source

    async def membership(self, cid, *, rejoining=False):
        r = self.r
        chat = await r.chat(cid)
        kind = chat["type"]
        require(chat["id"] == cid and channel(chat) and kind["@type"] == "chatTypeSupergroup")
        gid = kind["supergroup_id"]
        version = r.content_versions.get(cid, 0)
        group = await r.call("getSupergroup", supergroup_id=gid)
        require(version == r.content_versions.get(cid, 0))
        require(group["id"] == gid and group.get("is_channel") and not group.get("restriction_info"))
        r.dialogs.update({"@type": "updateSupergroup", "supergroup": group})
        status = group["status"]
        role = status["@type"].removeprefix("chatMemberStatus")
        require(role in ("Member", "Administrator", "Creator", "Left"))
        require(status.get("is_member", True))
        public = bool((group.get("usernames") or {}).get("active_usernames"))
        hidden = group.get("is_hidden_from_chat_lists", False)
        if role != "Left" or (public and not rejoining):
            r.restore_channel(cid)
            if cid not in r.chats:
                r.remember(chat)
        visible = not hidden and any(
            cid in r.chats and key in r.chat_lists(cid) and r.chats[cid]["positions"].get(key)
            for key in ("main", "archive")
        )
        return chat, role, public, hidden, visible

    async def target(self, link, source, target):
        parts = await self.parts(link.target, link.origin, source, target)
        require(all(p.get("is_channel_post") for p in parts))
        return parts

    async def pending_target(self, link, row):
        """Called after membership verification for a confirmed, still pending request."""
        r, cid = self.r, link.target
        if cid not in r.blocked:
            target = self.snapshot(cid)
            source = await self.verify(link, like=True, background=True)
            parts = await self.target(link, source, target)
            unchanged(message_stamp(parts) == row["original_stamp"])
            return parts

        # Active channels recover through scan(). A new hidden channel can only
        # be checked by fetching the exact original that the owner confirmed.
        require(cid not in r.active and cid not in r.left and cid not in r.excluded)
        require(r.chats.get(cid, {}).get("visibility") in ("private", "public"))
        version = r.content_versions.get(cid, 0)
        epoch = r.playback_epoch.get(cid, 0)
        source = await self.verify(link, like=True, background=True)
        parts = await self.parts(cid, link.origin, source)
        require(
            version == r.content_versions.get(cid, 0)
            and epoch == r.playback_epoch.get(cid, 0)
            and cid not in r.active and cid not in r.left and cid not in r.excluded
            and cid not in r.dialogs.banned.values()
            and r.chats.get(cid, {}).get("visibility") in ("private", "public")
            and self.request(cid) == row
        )
        unchanged(message_stamp(parts) == row["original_stamp"])
        r.blocked.discard(cid)
        if not all(can_process(r, p) for p in parts):
            r.blocked.add(cid)
            raise HTTPException(403)
        return parts

    @staticmethod
    def photo_missing(db, parts):
        if not any(p["content"]["@type"] == "messagePhoto" for p in parts):
            return False
        return bool(db.execute(
            """SELECT 1 FROM origin_links WHERE target=? AND original=?
            AND NOT EXISTS(SELECT 1 FROM origin_work WHERE source=target AND mid=original)
            AND NOT EXISTS(SELECT 1 FROM origin_context
                WHERE source=target AND mid=original AND created>?)""",
            (str(parts[-1]["chat_id"]), parts[-1]["id"], time.time() - store.PHOTO_TTL),
        ).fetchone())

    async def open(self, ref):
        link = self.get(self.refs, ref)
        source = await self.verify(link)
        chat, role, public, _, visible = await self.membership(link.target)
        require(role != "Left" or public)
        target = self.snapshot(link.target)
        parts = await self.target(link, source, target)
        r = self.r
        mid = parts[-1]["id"]
        with store.transaction(r.path) as db:
            label = db.execute(
                "SELECT label FROM ratings WHERE source=? AND mid=?", (str(link.target), mid)
            ).fetchone()
            photo_missing = self.photo_missing(db, parts)
        item = r.bundle(parts)
        media = self.issue(self.media, (
            link.target, {p["id"]: message_stamp([p]) for p in parts},
            (source, target)
        ), 900)
        return {
            "name": chat["title"], "source": str(link.target), "message": item,
            "label": label[0] if label else None, "media": media,
            "subscribed": role != "Left", "visible": visible,
            "active": link.target in r.active,
            "photoMissing": photo_missing,
        }

    def request(self, cid):
        with store.transaction(self.r.path) as db:
            return db.execute("SELECT * FROM origin_requests WHERE target=?", (str(cid),)).fetchone()

    async def preview(self, who, *, ref=None, source=None):
        link = self.get(self.refs, ref) if ref else None
        if link:
            source_proof = await self.verify(link, like=True)
            cid = link.target
        else:
            cid = source
            require(cid == self.r.opened and not self.r.topic)
        chat, role, public, hidden, visible = await self.membership(cid)
        if link:
            self.validate(source_proof)
            target = self.snapshot(cid)
        name = chat["title"]
        pending = self.request(cid)
        if pending:
            if pending["state"] == "declined":
                self.delete_request(cid)
                return {"name": name, "state": "declined"}
            if pending["state"] == "show_approved" or (
                pending["state"] == "approved" and role == "Left"
            ):
                return {"name": name, "state": "checking"}
            if pending["state"] in ("guard", "pending", "show_guard", "show_pending"):
                return {"name": name, "state": pending["state"].removeprefix("show_")}
        if link:
            require(cid not in self.r.excluded, "Канал исключён из разбора. Верни его в разбор.")
            require(role != "Left" or public, "Канал доступен только по приглашению.")
            require(can_analyze(self.r, cid), "Канал недоступен для разбора.")
            parts = await self.target(link, source_proof, target)
            stamp = message_stamp(parts)
            with store.transaction(self.r.path) as db:
                require(all(can_process(self.r, p) for p in parts))
                previous = db.execute(
                    "SELECT label FROM ratings WHERE source=? AND mid=?",
                    (str(cid), parts[-1]["id"]),
                ).fetchone()
                if previous and previous[0] != "like":
                    return {"name": name, "state": "conflict"}
                if db.execute(
                    """SELECT 1 FROM origin_links WHERE (source,mid,target,original)=(?,?,?,?)""",
                    (str(link.source), link.mid, str(cid), parts[-1]["id"]),
                ).fetchone():
                    return {"name": name, "state": (
                        "linkedMissing" if self.photo_missing(db, parts) else "linked"
                    )}
            action = "link"
        else:
            stamp = None
            if role == "Left":
                require(public, "Канал доступен только по приглашению.")
                action = "join"
            elif hidden:
                action = "show"
            elif role == "Member":
                action = "leave"
            else:
                return {"name": name, "state": "managed"}
        ticket = self.issue(self.tickets, (who, cid, link, action, role, stamp, name, pending), 180)
        return {
            "ticket": ticket, "action": action, "name": name, "private": not public,
            "subscribed": role != "Left", "visible": visible,
        }

    async def confirm(self, who, ref):
        async with self.lock:
            actor, cid, link, action, before, stamp, name, previous = self.get(
                self.tickets, ref, consume=True
            )
            require(who == actor)
            if link:
                source = await self.verify(link, like=True)
                require(cid not in self.r.excluded)
            else:
                require(cid == self.r.opened and not self.r.topic)
            chat, role, public, hidden, visible = await self.membership(cid)
            require(name == chat["title"])
            if action == "leave":
                require(role == before == "Member")
                result = await self.r.call("leaveChat", chat_id=cid)
                require(result["@type"] == "ok")
                try:
                    _, role, _, _, _ = await self.membership(cid)
                    require(role == "Left", "Telegram ещё не подтвердил выход из канала.")
                except TelegramError as exc:
                    if public or not exc.channel_private:
                        raise
                self.r.left_channel(cid)
                return self.result("left")
            require(role != "Left" or (before == "Left" and public))
            if link:
                target = self.snapshot(cid)
                parts = await self.target(link, source, target)
                require(stamp == message_stamp(parts))
                self.check_rating(link, parts)
            if role == "Left":
                pending = self.request(cid)
                if pending and (pending != previous or pending["state"] != "checking"):
                    return self.result(pending["state"].removeprefix("show_"))
                self.save_request(cid, link, "checking", stamp)
                try:
                    reply = await self.r.call("joinChat", chat_id=cid)
                except TelegramError as exc:
                    if exc.code in (400, 403, 404, 429):
                        self.delete_request(cid)
                    raise
                state = self.join_state(cid, link, reply, stamp)
                if state:
                    return self.result(state)
                chat, role, public, hidden, visible = await self.membership(cid)
            require(role != "Left", "Telegram ещё не подтвердил подписку.")
            if hidden:
                if link:
                    self.validate(source, self.snapshot(cid))
                pending = self.request(cid)
                if pending and pending["state"] == "show_approved":
                    return self.result("checking")
                if pending and pending["state"] in ("guard", "show_guard", "show_pending"):
                    return self.result(pending["state"].removeprefix("show_"))
                state = await self.show(cid, link, stamp)
                if state:
                    return self.result(state)
                chat, role, public, hidden, visible = await self.membership(cid)
            require(role != "Left" and visible, "Канал ещё не появился в чатах Telegram.")
            if link:
                source = await self.verify(link, like=True)
                target = self.snapshot(cid)
                parts = await self.target(link, source, target)
                require(stamp == message_stamp(parts))
                chat, role, _, _, visible = await self.membership(cid)
                self.validate(source, target)
                require(role != "Left" and visible)
                return self.apply(chat, link, parts)
            self.delete_request(cid)
            return self.result("subscribed")

    def result(self, state):
        return {"state": state, "sources": len(self.r.active)}

    def save_request(self, cid, link, state, stamp, query_id=None):
        with store.transaction(self.r.path) as db:
            db.execute(
                "INSERT OR REPLACE INTO origin_requests VALUES(?,?,?,?,?,?,?,?,?)",
                (str(cid), state, str(link.source) if link else None, link.mid if link else None,
                 link.origin if link else None, link.proof if link else None, stamp,
                 int(time.time()), query_id),
            )

    def delete_request(self, cid):
        with store.transaction(self.r.path) as db:
            db.execute("DELETE FROM origin_requests WHERE target=?", (str(cid),))

    async def show(self, cid, link, stamp):
        # Record the dispatch before awaiting TDLib: a restart must never repeat it.
        self.save_request(cid, link, "show_checking", stamp)
        reply = await self.r.call(
            "toggleChatIsHiddenFromChatLists", chat_id=cid, is_hidden_from_chat_lists=False,
        )
        return self.join_state(cid, link, reply, stamp, showing=True)

    def join_state(self, cid, link, reply, stamp, *, showing=False):
        kind = reply.get("@type")
        if kind == "chatJoinResultSuccess":
            require(reply.get("chat_id") == cid)
            return None
        if kind == "chatJoinResultDeclined":
            self.delete_request(cid)
            return "declined"
        state = {
            "chatJoinResultRequestSent": "pending",
            "chatJoinResultGuardBotApprovalRequired": "guard",
        }.get(kind)
        require(state, "Telegram не подтвердил подписку.")
        query = str(reply["query_id"]) if state == "guard" else None
        self.save_request(cid, link, "show_" + state if showing else state, stamp, query)
        return state

    def join_update(self, event):
        state = {
            "chatJoinRequestResultApproved": "approved",
            "chatJoinRequestResultDeclined": "declined",
            "chatJoinRequestResultQueued": "pending",
        }.get(event["result"]["@type"])
        if state:
            target = event["chat_id"]
            if (state == "approved") != bool(target):
                return
            with store.transaction(self.r.path) as db:
                changed = db.execute(
                    """UPDATE origin_requests SET state=CASE
                       WHEN state IN ('show_guard','show_pending') AND ?!='declined'
                       THEN 'show_' || ? ELSE ? END
                    WHERE query_id=? AND (?=0 OR target=?)
                    AND state IN ('guard','pending','show_guard','show_pending')""",
                    (state, state, state, str(event["query_id"]), target, str(target)),
                )
                if changed.rowcount:
                    self.next_check = 0

    def check_rating(self, link, parts, db=None):
        if db is None:
            with store.transaction(self.r.path) as conn:
                return self.check_rating(link, parts, conn)
        require(can_analyze(self.r, link.source) and self.liked(db, link))
        require(all(can_process(self.r, p) for p in parts))
        previous = db.execute(
            "SELECT label FROM ratings WHERE source=? AND mid=?", (str(link.target), parts[-1]["id"])
        ).fetchone()
        if previous and previous[0] != "like":
            raise ChangedPublication(409, "Оригинал уже оценён иначе.")

    def apply(self, chat, link, parts):
        cid, mid = link.target, parts[-1]["id"]
        src = str(cid)
        r = self.r
        require(cid not in r.excluded and cid not in r.blocked)
        require(cid == chat["id"] and can_analyze(self.r, cid))
        stamp = message_stamp(parts)
        with store.transaction(r.path) as db:
            self.check_rating(link, parts, db)
            require(store.room(db, r.path), "Недостаточно места для разбора.")
            original(db, parts, protected=r.chats[cid].get("protected", False))
            revision = max(p.get("edit_date") or p["date"] for p in parts)
            require(db.execute(
                "SELECT 1 FROM posts WHERE source=? AND mid=? AND revision=?",
                (src, mid, revision),
            ).fetchone())
            paid = store.paid_original(db, src, mid, revision, stamp)
            if paid:
                db.execute("DELETE FROM jobs WHERE source=? AND mid=?", (src, mid))
            ready = paid or db.execute(
                """SELECT 1 FROM origin_context WHERE source=? AND mid=? AND revision=? AND stamp=?
                UNION SELECT 1 FROM origin_work WHERE source=? AND mid=? AND stamp=?""",
                (src, mid, revision, stamp, src, mid, stamp),
            ).fetchone()
            store.rate(db, src, mid, "like", analyze=None if ready else stamp)
            db.execute(
                """INSERT OR REPLACE INTO origin_links VALUES(?,?,?,?,?,?)""",
                (str(link.source), link.mid, self.liked(db, link)[0], src, mid, revision),
            )
            db.execute("DELETE FROM origin_requests WHERE target=?", (src,))
            if chat.get("last_read_inbox_message_id") is not None:
                store.read_to(db, src, chat["last_read_inbox_message_id"])
            store._refresh(db)
            db.execute("UPDATE pilot SET requested=1")
            missing = self.photo_missing(db, parts)
        r.active.add(cid)
        r.due[cid] = 0
        return self.result("linkedMissing" if missing else "linked")

    async def check_pending(self):
        if self.lock.locked() or self.next_check > time.monotonic():
            return
        self.next_check = time.monotonic() + 60
        # A transient failure belongs to this channel. Keep its retry deadline
        # even when a new Telegram update wakes the rest of the queue.
        due = sorted(self.rejoins.items(), key=lambda entry: (entry[1], entry[0]))
        for cid, retry_at in due[:8]:
            if retry_at > time.monotonic():
                break
            del self.rejoins[cid]
            if cid not in self.r.left:
                continue
            try:
                await self.membership(cid, rejoining=True)
            except HTTPException:
                continue
            except TelegramError as exc:
                if exc.code in (401, 429):
                    self.rejoins[cid] = 0
                    raise
                if exc.code in (502, 503, 504):
                    self.rejoins[cid] = time.monotonic() + 60
        with store.transaction(self.r.path) as db:
            waiting = db.execute(
                """SELECT * FROM origin_requests WHERE state!='declined'
                ORDER BY target<=?, target LIMIT 8""",
                (self.cursor,),
            ).fetchall()
        for row in waiting:
            self.cursor = row["target"]
            cid = int(row["target"])
            if self.rejoins.get(cid, 0) > time.monotonic():
                continue
            async with self.lock:
                if self.request(cid) != row:
                    continue
                try:
                    chat, role, _, hidden, visible = await self.membership(cid)
                    if role == "Left":
                        continue
                    link = None
                    if row["source"]:
                        link = Forward(
                            int(row["source"]), row["mid"], cid, row["origin"], row["proof"]
                        )
                        parts = await self.pending_target(link, row)
                        self.check_rating(link, parts)
                    if hidden and row["state"] in ("pending", "approved", "checking"):
                        require(self.request(cid) == row)
                        if await self.show(cid, link, row["original_stamp"]):
                            continue
                        row = self.request(cid)
                        if not row or row["state"] != "show_checking":
                            continue
                        chat, role, _, _, visible = await self.membership(cid)
                        if link:
                            parts = await self.pending_target(link, row)
                    if role != "Left" and visible:
                        if link:
                            require(self.request(cid) == row)
                            self.apply(chat, link, parts)
                        else:
                            self.delete_request(cid)
                except ChangedPublication:
                    if self.request(cid) == row:
                        self.delete_request(cid)
                except HTTPException:
                    # A concurrent update, unavailable channel or storage pressure can clear.
                    continue
                except TelegramError as exc:
                    if exc.code in (401, 429):
                        raise


def register(app, reader):
    @app.post("/api/origin/open")
    async def open_origin(item: Reference):
        return await reader().origins.open(item.ref)

    @app.post("/api/origin/preview")
    async def preview_origin(request: Request, item: Reference):
        return await reader().origins.preview(owner(request), ref=item.ref)

    @app.post("/api/subscription/preview")
    async def preview_subscription(request: Request, item: Channel):
        return await reader().origins.preview(owner(request), source=item.source)

    @app.post("/api/subscription/confirm")
    async def confirm_subscription(request: Request, item: Reference):
        return await reader().origins.confirm(owner(request), item.ref)

"""Presentation metadata held in RAM. No dialog list or avatar archive."""

import asyncio
import hashlib
from collections import OrderedDict

from .telegram import TelegramError


def visibility(group):
    """Only a complete channel identity and current membership can grant the exception."""
    if group.get("is_channel") is not True:
        return None
    if group.get("restriction_info"):
        return "denied"
    status = group.get("status") or {}
    role = status.get("@type")
    if role == "chatMemberStatusBanned":
        return "denied"
    names = group.get("usernames")
    if names is not None:
        if not isinstance(names, dict) or not isinstance(names.get("active_usernames"), list):
            return None
        if names["active_usernames"]:
            return "public"
    if role in ("chatMemberStatusAdministrator", "chatMemberStatusMember") or (
        role in ("chatMemberStatusCreator", "chatMemberStatusRestricted")
        and status.get("is_member") is True
    ):
        return "private"
    if role in (
        "chatMemberStatusLeft", "chatMemberStatusCreator", "chatMemberStatusRestricted",
    ):
        return "denied"
    return None


def topic_summary(t):
    info = t["info"]
    return {
        "id": info["forum_topic_id"],
        "name": info["name"],
        "general": info["is_general"],
        "hidden": info["is_hidden"],
        "closed": info["is_closed"],
        "pinned": t["is_pinned"],
        "unread": t["unread_count"],
        "boundary": str(t["last_read_inbox_message_id"]),
        "date": (t.get("last_message") or {}).get("date", 0),
    }


def forum_id(m):
    return (m.get("topic_id") or {}).get("forum_topic_id")


def user_name(user):
    return (
        " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "Пользователь"
    )


class Dialogs:
    def __init__(self, reader):
        self.r = reader
        self.users = {}
        self.groups = {}
        self.group_chats = {}
        self.visibility = {}
        self.denials = {}
        self.banned = {}
        self.photos = {}
        self.cache = OrderedDict()
        self.loading = {}
        self.slots = asyncio.Semaphore(3)

    def photo(self, cid, info):
        f = (info or {}).get("small")
        if not f:
            self.photos.pop(cid, None)
            return None
        identity = f.get("remote", {}).get("unique_id") or str(f["id"])
        ref = hashlib.sha256(identity.encode()).hexdigest()[:20]
        self.photos[cid] = (ref, f["id"], f.get("size") or f.get("expected_size") or 0)
        return ref

    def metadata(self, c):
        kind = c["type"]
        gid = kind.get("supergroup_id")
        # Basic groups and supergroups have independent identifier spaces.
        key = ("basic", kind["basic_group_id"]) if kind.get("basic_group_id") else gid
        if key:
            self.group_chats[key] = c["id"]
            if key in self.banned:
                self.banned[key] = c["id"]
                self.r.unavailable(c["id"], reason=self.denials.get(key, "updateSupergroup"))
        return {
            "avatar": self.photo(c["id"], c.get("photo")),
            "group": kind["@type"] == "chatTypeBasicGroup"
            or bool(gid and not kind.get("is_channel")),
            "forum": bool(gid and self.groups.get(gid, c.get("view_as_topics", False))),
        }

    def update(self, e):
        kind = e["@type"]
        if kind == "updateSupergroup":
            group = e["supergroup"]
            gid = group["id"]
            cid = self.group_chats.get(gid)
            c = self.r.chats.get(cid)
            if "is_forum" in group:
                self.groups[gid] = group["is_forum"]
                if c:
                    c["forum"] = group["is_forum"]
            previous = self.visibility.get(gid)
            self.visibility[gid] = visibility(group)
            if self.visibility[gid] == "denied":
                self.denials[gid] = (
                    "restriction_info" if group.get("restriction_info")
                    else (group.get("status") or {}).get("@type", "updateSupergroup")
                )
            else:
                self.denials.pop(gid, None)
            if c and c["channel"] and previous != self.visibility[gid]:
                self.r.change_visibility(cid, self.visibility[gid])
            self.update_membership(gid, group, channel=group.get("is_channel", bool(c and c["channel"])))
        if kind == "updateBasicGroup":
            group = e["basic_group"]
            self.update_membership(("basic", group["id"]), group, channel=False)
        if kind == "updateUser":
            user = e["user"]
            uid = user["id"]
            self.users[uid] = {
                "name": user_name(user),
                "avatar": self.photo("u" + str(uid), user.get("profile_photo")),
            }
        if kind == "updateChatPhoto" and e["chat_id"] in self.r.chats:
            self.r.chats[e["chat_id"]]["avatar"] = self.photo(e["chat_id"], e.get("photo"))

    def update_membership(self, key, group, *, channel):
        status = group.get("status") or {}
        role = status.get("@type")
        if not role:
            return
        cid = self.group_chats.get(key)
        public = bool((group.get("usernames") or {}).get("active_usernames"))
        departed = role == "chatMemberStatusLeft" or status.get("is_member") is False
        if role == "chatMemberStatusBanned" or (departed and not channel and not public):
            self.banned[key] = cid
            if cid is not None and cid not in self.r.blocked:
                self.r.unavailable(cid, reason=role)
        elif key in self.banned:
            del self.banned[key]
            if cid in self.r.active:
                self.r.due[cid] = 0

    def author(self, sender):
        uid = sender.get("user_id") or sender.get("sender_user_id")
        cid = sender.get("chat_id") or sender.get("sender_chat_id")
        if uid:
            item = self.users.get(uid)
            if item:
                return dict(item, id="u" + str(uid))
        if cid and cid in self.r.chats:
            c = self.r.chats[cid]
            return {"name": c["name"], "avatar": c["avatar"], "id": str(cid)}
        if sender.get("sender_name"):
            return {"name": sender["sender_name"]}
        return None

    async def avatar(self, identity, ref):
        key = identity if identity.startswith("u") else int(identity)
        found = self.photos.get(key)
        if not found or found[0] != ref:
            raise TelegramError(404)
        if ref in self.cache:
            self.cache.move_to_end(ref)
            return self.cache[ref]
        if ref not in self.loading:
            task = asyncio.create_task(self._load(key, *found))
            self.loading[ref] = task
            task.add_done_callback(lambda _: self.loading.pop(ref, None))
        return await asyncio.shield(self.loading[ref])

    async def _load(self, key, ref, fid, size):
        async with self.slots:
            if size > 512 * 1024:
                raise TelegramError(413)
            data = await self.r.chunk(fid, 0, size, avatar=True)
            if not data or len(data) > 512 * 1024 or self.photos.get(key, (None,))[0] != ref:
                raise TelegramError(404)
            self.cache[ref] = data
            while len(self.cache) > 256 or sum(map(len, self.cache.values())) > 8 * 1024**2:
                self.cache.popitem(last=False)
            return data

    async def topics(self, cid, query="", cursor=""):
        if cid not in self.r.chats:
            await self.r.chat(cid)
        offsets = (0, 0, 0)
        if cursor:
            try:
                offsets = tuple(map(int, cursor.split(",")))
            except ValueError:
                raise TelegramError(400) from None
            if len(offsets) != 3:
                raise TelegramError(400)
        if not query and not cursor:
            self.r.forums.watch(cid, opened=True)
        topics, seq = await self.topic_page(cid, query, offsets)
        return self.topic_rows(topics, seq, offsets)

    def topic_rows(self, topics, seq, offsets=(0, 0, 0)):
        rows = [
            dict(topic_summary(t), preview=self.r.preview(t.get("last_message"), True))
            for t in topics
        ]
        more = rows and any(seq) and seq != offsets
        return {"topics": rows, "next": ",".join(map(str, seq)) if more else None}

    async def topic_page(self, cid, query, offsets):
        result = await self.r.call(
            "getForumTopics",
            chat_id=cid,
            query=query,
            icon_custom_emoji_id="0",
            exclude_open=False,
            exclude_closed=False,
            offset_date=offsets[0],
            offset_message_id=offsets[1],
            offset_forum_topic_id=offsets[2],
            limit=100,
        )
        seq = tuple(result["next_offset_" + k] for k in ("date", "message_id", "forum_topic_id"))
        return result["topics"], seq

    async def topic(self, cid, tid):
        t = await self.r.call("getForumTopic", chat_id=cid, forum_topic_id=tid)
        if t["info"]["forum_topic_id"] != tid or t["info"]["chat_id"] != cid:
            raise TelegramError(409)
        return t

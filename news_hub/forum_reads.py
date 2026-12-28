"""Forum counters and explicit topic reads. Scanning alone never marks anything read."""

import asyncio
import time

from .dialogs import forum_id
from .telegram import TelegramError

PAGE_DELAY = 0.35
GROUP_SCOPE = "notificationSettingsScopeGroupChats"


def published(m, cid):
    return (
        m
        and m.get("chat_id") == cid
        and m.get("id", 0) > 0
        and not m.get("sending_state")
        and not m.get("scheduling_state")
    )


def mute_until(settings):
    if settings.get("use_default_mute_for", True):
        return None
    return time.monotonic() + settings.get("mute_for", 0)


class ForumReads:
    def __init__(self, reader):
        self.r = reader
        self.counts = {}
        self.badges = {}
        self.latest = {}
        self.heads = {}
        self.mutes = {}
        self.default_mute = 0
        self.due = {}
        self.last = {}
        self.watched = {}
        self.running = None
        self.scanned = {}
        self.collecting = {}
        self.generation = 0
        self.wake = asyncio.Event()

    def badge(self, cid):
        c = self.r.chats[cid]
        return self.badges.get(cid) if c.get("forum") else c["unread"]

    def last_message(self, cid):
        c = self.r.chats[cid]
        last = self.latest.get(cid) if c.get("forum") else None
        if last and last["date"] > c["date"]:
            return last
        return {"date": c["date"], "preview": c["preview"]}

    def watch(self, cid, *, opened=False, background=False):
        if not self.r.chats.get(cid, {}).get("forum"):
            return
        now = time.monotonic()
        self.watched[cid] = now + 90
        ttl = 15 if opened else 600 if background else 120
        if now - self.last.get(cid, -ttl) >= ttl and cid != self.running:
            when = now + (2 if background else 0)
            self.due[cid] = min(self.due.get(cid, when), when)
            self.wake.set()

    def changed(self, cid, *, urgent=False, invalidate=True):
        if cid not in self.watched:
            return
        now = time.monotonic()
        self.generation += int(invalidate and cid == self.running)
        if self.watched[cid] < now:
            self.last.pop(cid, None)
            return
        when = max(now + 0.45, self.last.get(cid, 0) + (1 if urgent else 8))
        self.due[cid] = min(self.due.get(cid, when), when)
        self.wake.set()

    def update(self, e):
        kind = e["@type"]
        if kind == "updateScopeNotificationSettings" and e["scope"]["@type"] == GROUP_SCOPE:
            self.default_mute = time.monotonic() + e["notification_settings"]["mute_for"]
            for cid in self.watched:
                self.changed(cid)
            return
        if kind == "updateNewChat":
            chat = e["chat"]
            if chat["type"].get("supergroup_id"):
                self.mutes[chat["id"]] = mute_until(chat.get("notification_settings", {}))
            return
        if kind not in (
            "updateForumTopic",
            "updateForumTopicInfo",
            "updateChatReadInbox",
            "updateChatNotificationSettings",
            "updateChatViewAsTopics",
            "updateNewMessage",
            "updateChatLastMessage",
            "updateDeleteMessages",
        ):
            return
        cid = (
            e.get("chat_id")
            or (e.get("message") or {}).get("chat_id")
            or (e.get("info") or {}).get("chat_id")
        )
        if kind == "updateChatNotificationSettings" and self.r.chats.get(cid, {}).get("supergroup"):
            self.mutes[cid] = mute_until(e["notification_settings"])
        if kind == "updateNewMessage" and cid in self.collecting:
            self.collecting[cid].add(forum_id(e["message"]))
        if cid not in self.watched:
            return
        if kind in ("updateForumTopic", "updateForumTopicInfo"):
            # getForumTopics itself can emit these events. Do not loop on our own responses.
            earlier = self.scanned.get(e.get("forum_topic_id"))
            if self.running != cid or (
                earlier is not None and earlier != e.get("last_read_inbox_message_id")
            ):
                self.changed(cid, urgent=True)
        else:
            if kind == "updateDeleteMessages" and e.get("from_cache"):
                return
            if kind == "updateDeleteMessages":
                self.latest.pop(cid, None)
            # Incoming traffic can also increase unread_count without moving the read boundary.
            # Finish the snapshot and coalesce a follow-up, even on a constantly active forum.
            read = kind == "updateChatReadInbox" and (
                e["last_read_inbox_message_id"] != self.r.chats[cid]["boundary"]
            )
            self.changed(
                cid,
                urgent=read,
                invalidate=read
                or kind
                in (
                    "updateChatNotificationSettings",
                    "updateChatViewAsTopics",
                    "updateDeleteMessages",
                ),
            )

    async def read_all(self, cid):
        if cid in self.collecting:
            raise TelegramError(409)
        self.collecting[cid] = set()
        try:
            await self._read_snapshot(cid)
        finally:
            del self.collecting[cid]
            # Reconcile partial success and incoming traffic using the normal scan queue.
            self.watch(cid, opened=True)
            self.changed(cid, urgent=True)

    async def _read_snapshot(self, cid):
        # Take a complete snapshot before the first read. Never mix topics in viewMessages.
        offsets = (0, 0, 0)
        visited = set()
        found = set()
        targets = {}
        while True:
            if offsets in visited or len(visited) >= 100:
                raise TelegramError(409)
            visited.add(offsets)
            topics, cursor = await self.r.dialogs.topic_page(cid, "", offsets)
            for t in topics:
                info = t["info"]
                tid = info["forum_topic_id"]
                if info["chat_id"] != cid or tid <= 0 or t["unread_count"] < 0:
                    raise TelegramError(409)
                found.add(tid)
                if not t["unread_count"]:
                    continue
                last = t.get("last_message")
                if not published(last, cid) or forum_id(last) != tid:
                    data = await self.r.call(
                        "getForumTopicHistory", chat_id=cid, forum_topic_id=tid,
                        from_message_id=0, offset=0, limit=20,
                    )
                    last = next(
                        (m for m in data["messages"] if published(m, cid) and forum_id(m) == tid),
                        None,
                    )
                if not last or last["id"] <= t.get("last_read_inbox_message_id", 0):
                    raise TelegramError(409)
                targets.setdefault(tid, last["id"])
            if not topics or not any(cursor):
                break
            offsets = cursor
            await asyncio.sleep(PAGE_DELAY)

        # A newly active topic can jump above the cursor before its page arrives.
        if self.collecting[cid] - found:
            raise TelegramError(409)
        for mid in targets.values():
            await self.r.call(
                "viewMessages", chat_id=cid, message_ids=[mid],
                source={"@type": "messageSourceForumTopicHistory"}, force_read=True,
            )

    async def scan(self, cid):
        self.running = cid
        generation = self.generation
        try:
            offsets = (0, 0, 0)
            visited = set()
            counts = {}
            head = None
            last = {"date": 0, "preview": ""}
            muted = set()
            default = self.mutes.get(cid)
            if default is None:
                default = self.default_mute
            while offsets not in visited and len(visited) < 100:
                visited.add(offsets)
                topics, cursor = await self.r.dialogs.topic_page(cid, "", offsets)
                if generation != self.generation or not self.r.chats.get(cid, {}).get("forum"):
                    return
                if not any(offsets) and topics and all("name" in t["info"] for t in topics):
                    head = self.r.dialogs.topic_rows(topics, cursor)
                for t in topics:
                    info = t["info"]
                    if info["chat_id"] != cid:
                        return
                    message = t.get("last_message")
                    if message and message["date"] > last["date"]:
                        last = {"date": message["date"], "preview": self.r.preview(message, True)}
                    tid = str(info["forum_topic_id"])
                    self.scanned[info["forum_topic_id"]] = t.get("last_read_inbox_message_id", 0)
                    count = t["unread_count"]
                    if count < 0:
                        return
                    if count:
                        counts[tid] = count
                        until = mute_until(t.get("notification_settings", {}))
                        if (default if until is None else until) > time.monotonic():
                            muted.add(tid)
                        else:
                            muted.discard(tid)
                    else:
                        counts.pop(tid, None)
                        muted.discard(tid)
                if not topics or not any(cursor):
                    break
                if cursor in visited:
                    return
                offsets = cursor
                await asyncio.sleep(PAGE_DELAY)
            else:
                return
            # Desktop counts unmuted unread topics, falling back to all if all are muted.
            badge = len(counts) - len(muted) or len(counts)
            if head and len(visited) == 2 and not topics:
                head["next"] = None
            if head != self.heads.get(cid):
                if head:
                    self.heads[cid] = head
                else:
                    self.heads.pop(cid, None)
                self.r.read_changed(cid)
            if (
                counts != self.counts.get(cid)
                or badge != self.badges.get(cid)
                or last != self.latest.get(cid)
            ):
                self.counts[cid] = counts
                self.badges[cid] = badge
                self.latest[cid] = last
                self.r.read_changed(cid)
        finally:
            self.running = None
            self.scanned.clear()

    async def run(self):
        # One paced queue, only while the client is using the directory.
        try:
            scope = await self.r.call("getScopeNotificationSettings", scope={"@type": GROUP_SCOPE})
            self.default_mute = time.monotonic() + scope.get("mute_for", 0)
        except TelegramError:
            pass
        while self.r.tg.state == "ready" and not self.r.tg.stopping:
            self.wake.clear()
            cid = min(self.due, key=self.due.get, default=None)
            if cid is None:
                await self.wake.wait()
                continue
            delay = self.due[cid] - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(self.wake.wait(), delay)
                except TimeoutError:
                    pass
                continue
            self.due.pop(cid)
            if not self.r.chats.get(cid, {}).get("forum") or self.watched[cid] < time.monotonic():
                continue
            self.last[cid] = time.monotonic()
            try:
                await self.scan(cid)
            except TelegramError as exc:
                if exc.code == 429:
                    await asyncio.sleep(60)
                elif exc.code not in (400, 403, 404):
                    self.due[cid] = time.monotonic() + 30
            await asyncio.sleep(PAGE_DELAY)

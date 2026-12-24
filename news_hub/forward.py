"""Explicit, single-use native forwards. Never retry an ambiguous dispatch."""

import hashlib
import json
import secrets
import time

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from . import albums
from .dialogs import user_name
from .telegram import TelegramError


class Draft(BaseModel):
    source: int
    target: int
    mids: list[int] = Field(min_length=1, max_length=100)
    topic: int = Field(default=0, ge=0, lt=2**31)


class Confirmation(BaseModel):
    ticket: str = Field(min_length=32, max_length=80)


def reject(why):
    raise HTTPException(409, detail=why)


def permission(msg):
    return {
        "messagePhoto": "photos",
        "messageVideo": "videos",
        "messageAudio": "audios",
        "messageVoiceNote": "voice_notes",
        "messageVideoNote": "video_notes",
        "messageDocument": "documents",
        "messagePoll": "polls",
        "messageAnimation": "other_messages",
        "messageSticker": "other_messages",
        "messageGame": "other_messages",
    }.get(msg["content"]["@type"], "basic_messages")


def owner(req):
    return hashlib.sha256(req.headers["authorization"].encode()).digest()


def stable(data):
    # TDLib changes download progress, temporary paths and file IDs independently
    # of message edits. Compare the remote identity instead.
    if isinstance(data, dict):
        if data.get("@type") == "file":
            return (data.get("remote", {}).get("unique_id"), data.get("size"))
        return {k: stable(v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [stable(v) for v in data]
    return data


def fingerprint(data):
    return hashlib.sha256(
        json.dumps(stable(data), sort_keys=True, ensure_ascii=False).encode()
    ).digest()


class Forwards:
    def __init__(self, reader):
        self.r = reader
        self.tickets = {}
        self.events = {}
        self.pending = {}

    def prune(self):
        now = time.monotonic()
        self.tickets = {k: v for k, v in self.tickets.items() if v["expires"] > now}
        self.events = {k: v for k, v in self.events.items() if v[0] > now}
        self.pending = {k: v for k, v in self.pending.items() if v[0] in self.tickets}

    def update(self, event):
        kind = event["@type"]
        if kind in (
            "updateMessageContent",
            "updateMessageEdited",
            "updateDeleteMessages",
            "updateChatMessageSender",
        ):
            self.prune()
            ids = set(event.get("message_ids", [event.get("message_id")]))
            for entry in self.tickets.values():
                d = entry["draft"]
                if (d.source == event["chat_id"] and ids.intersection(d.mids)) or (
                    kind == "updateChatMessageSender" and d.target == event["chat_id"]
                ):
                    entry["changed"] = True
            return
        if kind not in ("updateMessageSendSucceeded", "updateMessageSendFailed"):
            return
        self.prune()
        key = (event["message"]["chat_id"], event["old_message_id"])
        status = "sent" if kind == "updateMessageSendSucceeded" else "failed"
        ref = self.pending.pop(key, None)
        if ref:
            ticket, index = ref
            self.tickets[ticket]["states"][index] = status
        elif any(
            entry.get("dispatching") and entry["draft"].target == key[0]
            for entry in self.tickets.values()
        ):
            self.events[key] = (time.monotonic() + 60, status)

    async def destination(self, draft, msgs):
        cid = draft.target
        c = await self.r.chat(cid)
        kind = c["type"]
        channel = kind.get("is_channel", False)
        forum = False
        manage = False
        anonymous = False
        name = c["title"]
        if kind["@type"] == "chatTypePrivate":
            if kind["user_id"] == self.r.tg.me:
                name = "Избранное"
            else:
                check = await self.r.call(
                    "canSendMessageToUser", user_id=kind["user_id"], only_local=False
                )
                if check["@type"] != "canSendMessageToUserResultOk":
                    reject("Отправка недоступна или требует оплаты.")
                if any(permission(m) in ("voice_notes", "video_notes") for m in msgs):
                    user = await self.r.call("getUserFullInfo", user_id=kind["user_id"])
                    if user.get("has_restricted_voice_and_video_note_messages"):
                        reject("Адресат ограничил голосовые сообщения и кружки.")
        else:
            if kind["@type"] == "chatTypeSupergroup":
                g = await self.r.call("getSupergroup", supergroup_id=kind["supergroup_id"])
                forum = g["is_forum"]
                if g.get("is_direct_messages_group"):
                    reject("Для этого адресата нужен отдельный диалог.")
            elif kind["@type"] == "chatTypeBasicGroup":
                g = await self.r.call("getBasicGroup", basic_group_id=kind["basic_group_id"])
                if not g["is_active"]:
                    reject("Группа больше не активна.")
            else:
                reject("Пересылка в этот чат недоступна.")
            status = g["status"]
            role = status["@type"].removeprefix("chatMemberStatus")
            rights = status.get("rights", {})
            anonymous = status.get("is_anonymous") or rights.get("is_anonymous")
            manage = role == "Creator" or rights.get("can_manage_topics", False)
            if role not in ("Creator", "Administrator", "Member", "Restricted") or not status.get(
                "is_member", True
            ):
                reject("Нет доступа к отправке в этот чат.")
            if channel or g.get("is_broadcast_group"):
                if role != "Creator" and not rights.get("can_post_messages"):
                    reject("Нет права публиковать в этом канале.")
            elif role not in ("Administrator", "Creator"):
                if g.get("paid_message_star_count"):
                    reject("Платные отправки отключены.")
                perms = status.get("permissions", c["permissions"])
                if any(not perms.get("can_send_" + permission(m)) for m in msgs):
                    reject("У группы есть ограничения на этот тип сообщения.")
        topic = None
        if forum:
            if not draft.topic:
                reject("Выбери тему группы.")
            topic = (await self.r.dialogs.topic(cid, draft.topic))["info"]
            if topic["is_hidden"] or (topic["is_closed"] and not (manage or topic["is_outgoing"])):
                reject("Тема закрыта или скрыта.")
        elif draft.topic:
            reject("Адресат больше не поддерживает темы.")
        sender = c.get("message_sender_id") or {}
        sender_id = sender.get("chat_id") or (
            cid if not sender and (channel or anonymous) else None
        )
        if sender_id:
            sender_name = (await self.r.chat(sender_id))["title"]
        else:
            uid = sender.get("user_id") or self.r.tg.me
            sender_name = user_name(await self.r.call("getUser", user_id=uid))
        return {
            "target": name,
            "topic": topic["name"] if topic else None,
            "sender": sender_name,
            "senderId": str(sender_id or uid),
            "avatar": self.r.chats[cid].get("avatar"),
        }

    async def check(self, draft):
        source = await self.r.chat(draft.source)
        if source.get("has_protected_content"):
            reject("Автор запретил пересылку.")
        msgs = []
        for mid in draft.mids:
            m = await self.r.message(draft.source, mid)
            if m.get("self_destruct_type") or m.get("sending_state") or m.get("restriction_info"):
                reject("Оригинал недоступен для пересылки.")
            rights = await self.r.call("getMessageProperties", chat_id=draft.source, message_id=mid)
            if not rights["can_be_forwarded"]:
                reject("Telegram не разрешает пересылку этого сообщения.")
            msgs.append(m)
        complete = albums.groups(msgs)
        for group in complete:
            if albums.key(group[0]):
                expected = await self.r.parts(group[0])
                if [x["id"] for x in expected] != [x["id"] for x in group]:
                    reject("Состав альбома изменился. Открой публикацию заново.")
        target = await self.destination(draft, msgs)
        stamp = fingerprint(
            [
                draft.model_dump(),
                source["title"],
                target,
                [
                    (m.get("edit_date"), m["content"], m.get("sender_id"), m.get("media_album_id"))
                    for m in msgs
                ],
            ]
        )
        return stamp, dict(
            target,
            source=source["title"],
            items=[self.r.bundle(group) for group in complete],
            count=len(msgs),
        )

    async def preview(self, draft, who):
        self.prune()
        if len(self.tickets) >= 128:
            reject("Слишком много предпросмотров. Повтори позже.")
        draft.mids = sorted(set(draft.mids))
        stamp, summary = await self.check(draft)
        key = secrets.token_urlsafe(32)
        self.tickets[key] = {
            "owner": who,
            "expires": time.monotonic() + 120,
            "draft": draft,
            "stamp": stamp,
        }
        return dict(summary, ticket=key)

    def entry(self, key, who):
        self.prune()
        entry = self.tickets.get(key)
        if not entry or entry["owner"] != who:
            reject("Обнови предпросмотр.")
        return entry

    def status(self, key, who):
        entry = self.entry(key, who)
        return {"states": entry.get("states", [])}

    async def confirm(self, key, who):
        entry = self.entry(key, who)
        d = entry["draft"]
        if "states" in entry:
            return self.status(key, who)
        entry["states"] = ["checking"] * len(d.mids)
        try:
            stamp, _ = await self.check(d)
            if (
                entry.get("changed")
                or stamp != entry["stamp"]
                or time.monotonic() > entry["expires"]
            ):
                reject("Изменились оригинал или адресат. Обнови предпросмотр.")
        except Exception:
            self.tickets.pop(key, None)
            raise
        entry.update(
            expires=time.monotonic() + 600, dispatching=True, states=["unknown"] * len(d.mids)
        )
        try:
            reply = await self.r.call(
                "forwardMessages",
                chat_id=d.target,
                topic_id={"@type": "messageTopicForum", "forum_topic_id": d.topic}
                if d.topic
                else None,
                from_chat_id=d.source,
                message_ids=d.mids,
                send_copy=False,
                remove_caption=False,
                options={
                    "@type": "messageSendOptions",
                    "sending_id": secrets.randbelow(2**31 - 1) + 1,
                    "allow_paid_broadcast": False,
                    "paid_message_star_count": 0,
                },
            )
        except TelegramError as exc:
            if exc.code in (400, 403, 404, 429):
                entry["states"] = ["failed"] * len(d.mids)
            return self.status(key, who)
        finally:
            entry["dispatching"] = False
        for index, m in enumerate(reply["messages"][: len(d.mids)]):
            state = "failed"
            if m:
                ref = (d.target, m["id"])
                sending = m.get("sending_state")
                if ref in self.events:
                    state = self.events.pop(ref)[1]
                elif not sending:
                    state = "sent"
                elif sending["@type"] == "messageSendingStatePending":
                    self.pending[ref] = (key, index)
                    state = "pending"
            entry["states"][index] = state
        return self.status(key, who)


def routes(app, reader):
    @app.post("/api/forward/preview")
    async def preview(request: Request, draft: Draft):
        return await reader().forwards.preview(draft, owner(request))

    @app.post("/api/forward/confirm")
    async def confirm(request: Request, confirmation: Confirmation):
        return await reader().forwards.confirm(confirmation.ticket, owner(request))

    @app.post("/api/forward/status")
    async def status(request: Request, confirmation: Confirmation):
        return reader().forwards.status(confirmation.ticket, owner(request))

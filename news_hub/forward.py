"""Explicit, single-use native forwards. Never retry an ambiguous dispatch."""

import asyncio
import hashlib
import json
import secrets
import time

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from . import albums
from .channel_access import can_export
from .dialogs import forum_id, user_name
from .telegram import TelegramError


class Target(BaseModel):
    target: int
    topic: int = Field(default=0, ge=0, lt=2**31)


class TextMessage(Target):
    reply_id: int | None = Field(default=None, gt=0, lt=2**53)
    text: str = Field(min_length=1, max_length=16384)
    stamp: str
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class Draft(Target):
    source: int
    mids: list[int] = Field(min_length=1, max_length=100)
    single: bool = False


class Original(BaseModel):
    source: int
    mids: list[int] = Field(min_length=1, max_length=10)


class Story(Target):
    originals: list[Original] = Field(min_length=1, max_length=8)
    article: str | None = Field(default=None, min_length=1, max_length=16384)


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
        self.text_limit = None

    def prune(self):
        now = time.monotonic()
        self.tickets = {k: v for k, v in self.tickets.items() if v["expires"] > now}
        self.events = {k: v for k, v in self.events.items() if v[0] > now}
        self.pending = {k: v for k, v in self.pending.items() if v[0] in self.tickets}

    def revoke(self, cid):
        self.prune()
        for entry in self.tickets.values():
            draft = entry["draft"]
            if (isinstance(draft, Story) and any(o.source == cid for o in draft.originals)) or (
                isinstance(draft, Draft) and draft.source == cid
            ):
                entry["changed"] = True

    def update(self, event):
        kind = event["@type"]
        if kind == "updateChatHasProtectedContent" and event["has_protected_content"]:
            self.revoke(event["chat_id"])
            return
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
                if (
                    (
                        isinstance(d, Draft)
                        and d.source == event["chat_id"]
                        and ids.intersection(d.mids)
                    )
                    or (
                        isinstance(d, Story)
                        and any(
                            o.source == event["chat_id"] and ids.intersection(o.mids)
                            for o in d.originals
                        )
                    )
                    or (kind == "updateChatMessageSender" and d.target == event["chat_id"])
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
            rights = await self.r.read_call(
                "getMessageProperties", chat_id=draft.source, message_id=mid
            )
            if not rights["can_be_forwarded"]:
                reject("Telegram не разрешает пересылку этого сообщения.")
            msgs.append(m)
        complete = albums.groups(msgs)
        if draft.single and (
            len(msgs) != 1
            or msgs[0]["content"]["@type"]
            not in ("messagePhoto", "messageVideo", "messageAnimation", "messageVideoNote")
        ):
            reject("Выбери одно фото или видео.")
        for group in complete:
            if albums.key(group[0]) and not draft.single:
                expected = await self.r.parts(group[0])
                if [x["id"] for x in expected] != [x["id"] for x in group]:
                    reject("Состав альбома изменился. Открой публикацию заново.")
        if (
            draft.single and albums.key(msgs[0])
            and self.r.chats[draft.source].get("visibility") == "private"
            and not can_export(self.r, await self.r.parts(msgs[0]))
        ):
            reject("Автор запретил пересылку альбома.")
        target = await self.destination(draft, msgs)
        if not can_export(self.r, msgs):
            reject("Автор запретил пересылку.")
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

    async def check_story(self, draft):
        if len({o.source for o in draft.originals}) != len(draft.originals):
            reject("Выбери по одному оригиналу каждого автора.")
        stamps, items, links = [], [], []
        target = None
        for origin in draft.originals:
            if origin.source not in self.r.active or origin.mids != sorted(set(origin.mids)):
                reject("Обнови состав события.")
            d = Draft(target=draft.target, topic=draft.topic, **origin.model_dump())
            stamp, summary = await self.check(d)
            if len(summary["items"]) != 1:
                reject("Выбери одну публикацию каждого автора.")
            dest = {k: v for k, v in summary.items() if k not in ("source", "items", "count")}
            if target and target != dest:
                reject("Отправитель изменился.")
            target = dest
            stamps.append(stamp.hex())
            items.append(dict(summary["items"][0], name=summary["source"]))
            if draft.article is not None:
                link = await self.r.call(
                    "getMessageLink",
                    chat_id=d.source,
                    message_id=d.mids[-1],
                    media_timestamp=0,
                    checklist_task_id=0,
                    poll_option_id="",
                    for_album=True,
                    in_message_thread=False,
                )
                url = link["link"]
                if not url.startswith("https://t.me/") or url.startswith("https://t.me/c/"):
                    reject("Для статьи нужны публичные ссылки на все источники.")
                links.append(summary["source"] + " · " + url)
        text = None
        count = sum(len(o.mids) for o in draft.originals)
        if draft.article is not None:
            if not draft.article.strip():
                reject("Добавь текст статьи.")
            dest = await self.destination(draft, [{"content": {"@type": "messageText"}}])
            if dest != target:
                reject("Отправитель изменился.")
            text = draft.article.strip() + "\n\nИсточники\n" + "\n".join(links)
            limit = int((await self.r.call("getOption", name="message_text_length_max"))["value"])
            if len(text) > limit:
                reject("Статья со ссылками слишком длинная. Сократи текст.")
            count = 1
        if any(
            o.source not in self.r.active or self.r.chats.get(o.source, {}).get("protected")
            for o in draft.originals
        ):
            reject("Обнови состав события.")
        return fingerprint([stamps, text, target]), dict(
            target, items=items, article=text, count=count
        )

    async def preview(self, draft, who):
        self.prune()
        if sum(isinstance(t["draft"], (Draft, Story)) for t in self.tickets.values()) >= 128:
            reject("Слишком много предпросмотров. Повтори позже.")
        if isinstance(draft, Story):
            stamp, summary = await self.check_story(draft)
        else:
            draft.mids = sorted(set(draft.mids))
            stamp, summary = await self.check(draft)
        key = secrets.token_urlsafe(32)
        self.tickets[key] = {
            "owner": who,
            "expires": time.monotonic() + 120,
            "draft": draft,
            "stamp": stamp,
            "count": summary["count"],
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

    def active(self, d):
        if (self.r.opened, self.r.topic) != (d.target, d.topic):
            reject("Чат изменился. Открой диалог заново.")

    async def compose(self, d):
        self.active(d)
        dest = await self.destination(d, [{"content": {"@type": "messageText"}}])
        if self.text_limit is None:
            opt = await self.r.call("getOption", name="message_text_length_max")
            self.text_limit = int(opt["value"])
        return dict(dest, limit=self.text_limit, stamp=fingerprint([d.target, d.topic, dest]).hex())

    async def send(self, message, who):
        self.prune()
        key = "text-" + message.request_id
        digest = fingerprint(message.model_dump())
        if key in self.tickets:
            entry = self.entry(key, who)
            if entry["digest"] != digest:
                reject("Изменился текст или получатель.")
            return dict(self.status(key, who), ticket=key)
        if (
            not message.text.strip()
            or sum(not isinstance(t["draft"], Draft) for t in self.tickets.values()) >= 256
        ):
            reject("Проверь текст или повтори позже.")
        d = Target(target=message.target, topic=message.topic)
        entry = {
            "owner": who,
            "expires": time.monotonic() + 600,
            "draft": d,
            "digest": digest,
            "states": ["checking"],
        }
        self.tickets[key] = entry
        try:
            dest = await self.compose(d)
            if message.reply_id is not None:
                try:
                    original = await self.r.message(d.target, message.reply_id)
                    props = await self.r.read_call(
                        "getMessageProperties", chat_id=d.target, message_id=message.reply_id
                    )
                except TelegramError as exc:
                    if exc.code in (401, 429):
                        raise
                    reject("Не удалось проверить исходное сообщение. Ответ не отправлен.")
                if (
                    original["chat_id"] != d.target
                    or original["id"] != message.reply_id
                    or (forum_id(original) or 0) != d.topic
                    or not props.get("can_be_replied")
                ):
                    reject("На это сообщение больше нельзя ответить в текущем чате или теме.")
                entry["reply"] = {
                    "@type": "inputMessageReplyToMessage",
                    "message_id": message.reply_id,
                    "quote": None,
                    "checklist_task_id": 0,
                    "poll_option_id": "",
                }
            self.active(d)
            if entry.get("changed") or message.stamp != dest["stamp"]:
                reject("Отправитель или адресат изменился. Проверь чат заново.")
            if len(message.text) > dest["limit"]:
                reject("Слишком длинное сообщение.")
        except Exception:
            self.tickets.pop(key, None)
            raise
        result = await self.dispatch(key, who, entry, message.text)
        return dict(result, ticket=key)

    async def confirm(self, key, who):
        entry = self.entry(key, who)
        d = entry["draft"]
        if "states" in entry:
            return self.status(key, who)
        entry["states"] = ["checking"] * entry["count"]
        try:
            if isinstance(d, Story):
                stamp, summary = await self.check_story(d)
            else:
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
        if not isinstance(d, Story):
            return await self.dispatch(key, who, entry)
        if d.article is not None:
            return await self.dispatch(key, who, entry, summary["article"])
        entry["states"] = ["skipped"] * entry["count"]
        offset = 0
        for origin in d.originals:
            if entry.get("changed") or origin.source not in self.r.active:
                break
            child = Draft(target=d.target, topic=d.topic, **origin.model_dump())
            await self.dispatch(key, who, entry, part=child, offset=offset)
            for _ in range(20):
                if "pending" not in entry["states"]:
                    break
                await asyncio.sleep(0.15)
            if any(s != "sent" for s in entry["states"][offset : offset + len(child.mids)]):
                break
            offset += len(child.mids)
        return self.status(key, who)

    async def dispatch(self, key, who, entry, text=None, part=None, offset=0):
        d = part or entry["draft"]
        count = len(part.mids) if part else len(entry["states"])
        entry.update(expires=time.monotonic() + 600, dispatching=True)
        entry["states"][offset : offset + count] = ["unknown"] * count
        args = {
            "chat_id": d.target,
            "topic_id": {"@type": "messageTopicForum", "forum_topic_id": d.topic}
            if d.topic
            else None,
            "options": {
                "@type": "messageSendOptions",
                "sending_id": secrets.randbelow(2**31 - 1) + 1,
                "allow_paid_broadcast": False,
                "paid_message_star_count": 0,
            },
        }
        try:
            if text is not None:
                msg = await self.r.call(
                    "sendMessage",
                    **args,
                    reply_to=entry.get("reply"),
                    reply_markup=None,
                    input_message_content={
                        "@type": "inputMessageText",
                        "text": {"@type": "formattedText", "text": text, "entities": []},
                        "link_preview_options": {
                            "@type": "linkPreviewOptions",
                            "is_disabled": isinstance(d, Story),
                        },
                        "clear_draft": False,
                    },
                )
                messages = [msg]
            else:
                reply = await self.r.call(
                    "forwardMessages",
                    **args,
                    from_chat_id=d.source,
                    message_ids=d.mids,
                    send_copy=False,
                    remove_caption=False,
                )
                messages = reply["messages"]
        except TelegramError as exc:
            if exc.code in (400, 403, 404, 429):
                entry["states"][offset : offset + count] = ["failed"] * count
            if exc.code in (401, 429):
                raise
            return self.status(key, who)
        finally:
            entry["dispatching"] = False
        for index, m in enumerate(messages[:count], start=offset):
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
    @app.post("/api/compose")
    async def compose(target: Target):
        return await reader().forwards.compose(target)

    @app.post("/api/send")
    async def send(request: Request, message: TextMessage):
        return await reader().forwards.send(message, owner(request))

    @app.post("/api/forward/preview")
    async def preview(request: Request, draft: Draft):
        return await reader().forwards.preview(draft, owner(request))

    @app.post("/api/story/preview")
    async def story(request: Request, draft: Story):
        return await reader().forwards.preview(draft, owner(request))

    @app.post("/api/forward/confirm")
    async def confirm(request: Request, confirmation: Confirmation):
        return await reader().forwards.confirm(confirmation.ticket, owner(request))

    @app.post("/api/forward/status")
    async def status(request: Request, confirmation: Confirmation):
        return reader().forwards.status(confirmation.ticket, owner(request))

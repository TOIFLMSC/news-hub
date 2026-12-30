"""Telegram reactions and message buttons, independent of private feed ratings."""

import asyncio
from collections import OrderedDict
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .channel_access import can_analyze, can_export, paid_post
from .dialogs import forum_id
from .forward import fingerprint
from .telegram import TelegramError

MENU_BUDGET = 0.12


async def gather_lookups(*lookups):
    """Finish all lookups before returning a page or propagating its first error."""
    tasks = [asyncio.create_task(lookup) for lookup in lookups]
    try:
        return await asyncio.gather(*tasks)
    finally:
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


class Reaction(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    selected: bool


class MenuAction(BaseModel):
    refund_warning_accepted: bool = False
    action: Literal["pin", "pinSelf", "unpin", "deleteSelf", "deleteAll"]
    stamp: str = Field(pattern="^[a-f0-9]{64}$")
    topic: int = Field(default=0, ge=0, lt=2**31)


class Click(BaseModel):
    row: int = Field(ge=0, lt=256)
    column: int = Field(ge=0, lt=64)
    revision: str = Field(max_length=64)


def message_stamp(parts):
    return fingerprint(
        [
            (m["chat_id"], m["id"], forum_id(m), m.get("edit_date"), paid_post(m), m["content"])
            for m in parts
        ]
    ).hex()


def key(t):
    if t["@type"] == "reactionTypeEmoji":
        return t["emoji"]
    if t["@type"] == "reactionTypeCustomEmoji":
        return "custom:" + str(t["custom_emoji_id"])
    return "paid"


def keyboard(msg, reply=False):
    markup = msg.get("reply_markup") or {}
    style = markup.get("@type")
    if style != ("replyMarkupShowKeyboard" if reply else "replyMarkupInlineKeyboard"):
        return None
    revision = fingerprint(
        [msg["chat_id"], msg["id"], msg.get("edit_date"), msg["content"], markup]
    ).hex()
    rows = []
    for row in markup["rows"]:
        items = []
        for b in row:
            t = b["type"]
            kind = {
                "inlineKeyboardButtonTypeCallback": "callback",
                "inlineKeyboardButtonTypeUrl": "link",
                "inlineKeyboardButtonTypeCopyText": "copy",
                "keyboardButtonTypeText": "draft",
            }.get(t["@type"], "unsupported")
            if markup.get("force_reply") and kind == "draft":
                kind = "unsupported"
            item = {"text": b["text"], "kind": kind}
            if kind == "link":
                item["url"] = t["url"]
            if kind == "copy":
                item["copy"] = t["text"]
            items.append(item)
        rows.append(items)
    return {"rows": rows, "revision": revision, "once": bool(markup.get("one_time"))}


def summary(msg, dialogs):
    if (
        msg.get("restriction_info")
        or msg.get("self_destruct_type")
        or msg["content"].get("is_secret")
    ):
        return {}
    info = (msg.get("interaction_info") or {}).get("reactions") or {}
    reactions = []
    for item in info.get("reactions", []):
        senders = [dialogs.author(s) for s in item.get("recent_sender_ids", [])[:3]]
        reactions.append(
            {
                "key": key(item["type"]),
                "count": item["total_count"],
                "chosen": item["is_chosen"],
                "people": [s for s in senders if s],
            }
        )
    return {
        "reactions": reactions,
        "tags": bool(info.get("are_tags")),
        "pinned": bool(msg.get("is_pinned")),
        "keyboard": keyboard(msg),
        "interactive": not msg.get("sending_state") and not msg.get("scheduling_state"),
    }


class Interactions:
    def __init__(self, r):
        self.r = r
        self.emoji = []
        self.changes = OrderedDict()
        self.edits = OrderedDict()
        self.edit_floor = 0
        self.revision = 0
        self.busy = set()

    def update(self, event):
        typ = event["@type"]
        if typ == "updateActiveEmojiReactions":
            self.emoji = event["emojis"]
        if typ in ("updateMessageEdited", "updateMessageContent", "updateMessageIsPinned") or (
            typ == "updateDeleteMessages" and not event.get("from_cache")
        ):
            self.revision += 1
            for mid in (
                event["message_ids"] if typ == "updateDeleteMessages" else [event["message_id"]]
            ):
                pair = (event["chat_id"], mid)
                self.edits[pair] = self.revision
                self.edits.move_to_end(pair)
                if len(self.edits) > 1024:
                    _, self.edit_floor = self.edits.popitem(last=False)
        if typ in (
            "updateMessageInteractionInfo",
            "updateMessageEdited",
            "updateMessageContent",
            "updateMessageIsPinned",
        ):
            self.revision += 1
            pair = (event["chat_id"], event["message_id"])
            self.changes[pair] = self.revision
            self.changes.move_to_end(pair)
            if len(self.changes) > 1024:
                self.changes.popitem(last=False)

    def scope(self, cid):
        if cid != self.r.opened and cid not in self.r.active:
            raise HTTPException(403)

    async def current(self, cid, mid):
        self.scope(cid)
        m = await self.r.message(cid, mid)
        self.scope(cid)
        if (
            m["chat_id"] != cid
            or m["id"] != mid
            or (cid == self.r.opened and self.r.topic and forum_id(m) != self.r.topic)
        ):
            raise HTTPException(409, "Чат или тема изменились.")
        if not summary(m, self.r.dialogs).get("interactive"):
            raise HTTPException(403)
        return m

    def check_open(self, cid, topic):
        if (self.r.opened, self.r.topic) != (cid, topic):
            raise HTTPException(409, "Чат или тема изменились.")

    async def menu(self, cid, mid, topic, with_link=True, known=""):
        self.check_open(cid, topic)
        before = self.revision
        msg = await self.current(cid, mid)
        parts = await self.r.parts(msg) if int(msg.get("media_album_id") or 0) else [msg]
        rights = await self.describe(msg, parts, topic, before, with_link)
        if known and known != rights["stamp"]:
            return {"changed": self.r.bundle(parts)}
        return rights

    async def describe(self, msg, parts, topic, before, with_link=True):
        cid, mid = msg["chat_id"], msg["id"]
        actual_topic = forum_id(msg) or 0
        if not 1 <= len(parts) <= 10 or any(
            m["chat_id"] != cid or (forum_id(m) or 0) != actual_topic for m in parts
        ):
            raise HTTPException(409, "Проверь тему сообщения.")
        ids = [m["id"] for m in parts]
        props = await gather_lookups(
            *(self.r.read_call("getMessageProperties", chat_id=cid, message_id=i) for i in ids)
        )
        p = props[ids.index(mid)]
        link = None
        if with_link and p.get("can_get_link"):
            try:
                res = await self.r.call(
                    "getMessageLink",
                    chat_id=cid,
                    message_id=mid,
                    media_timestamp=0,
                    checklist_task_id=0,
                    poll_option_id="",
                    for_album=len(parts) > 1,
                    in_message_thread=bool(
                        actual_topic or (msg.get("topic_id") or {}).get("message_thread_id")
                    ),
                )
                if res["link"].startswith("https://t.me/"):
                    link = res["link"]
            except TelegramError:
                pass
        self.check_open(cid, topic)
        if before < self.edit_floor or any(self.edits.get((cid, i), 0) > before for i in ids):
            raise HTTPException(409, "Сообщение изменилось во время проверки.")
        chat = self.r.chats[cid]

        def all_can(field):
            return all(x.get(field, False) for x in props)

        stamp = message_stamp(parts)
        exportable = can_export(self.r, parts)
        return {
            "ids": list(map(str, ids)),
            "stamp": stamp,
            "paid": any(paid_post(m) for m in parts),
            "link": link if exportable else None,
            "reply": p.get("can_be_replied", False),
            "copy": exportable and all_can("can_be_saved"),
            "forward": exportable and all_can("can_be_forwarded"),
            "pin": p.get("can_be_pinned", False),
            "pinned": msg.get("is_pinned", False),
            "private": chat.get("private", False),
            "self": not chat.get("supergroup") and all_can("can_be_deleted_only_for_self"),
            "everyone": all_can("can_be_deleted_for_all_users"),
        }

    async def prepare(self, groups, messages, topic, before):
        """Use the page we already have. Never repeat history or wait on slow metadata."""
        # An unavailable reaction list must not starve local property checks or vice versa.
        properties = asyncio.Semaphore(6)
        choices = asyncio.Semaphore(4)

        async def load(parts, item, reactions):
            cid = parts[0]["chat_id"]
            async with choices if reactions else properties:
                if (cid, topic) != (self.r.opened, self.r.topic):
                    return
                try:
                    if reactions:
                        mid = int(item.get("interactionId", item["mid"]))
                        item["quick"] = list(await self.choices(cid, mid))[:6]
                    else:
                        item["menu"] = await self.describe(parts[0], parts, topic, before)
                except TelegramError as exc:
                    if not reactions and (exc.channel_private or exc.code in (401, 429)):
                        raise
                except HTTPException:
                    # The client retries missing metadata only near the viewport.
                    pass

        try:
            async with asyncio.timeout(MENU_BUDGET):
                await gather_lookups(
                    *(
                        load(parts, item, reactions)
                        for reactions in (False, True)
                        for parts, item in zip(groups, messages, strict=True)
                        if item.get("interactive")
                    )
                )
        except TimeoutError:
            pass

    async def apply(self, cid, mid, command):
        token = (cid, mid)
        if token in self.busy:
            raise HTTPException(409, "Действие уже выполняется.")
        self.busy.add(token)
        try:
            rights = await self.menu(cid, mid, command.topic, False)
            action = command.action
            if rights["stamp"] != command.stamp:
                raise HTTPException(409, "Сообщение изменилось. Открой меню заново.")
            if action in ("deleteAll", "deleteSelf"):
                if rights["paid"] and not command.refund_warning_accepted:
                    raise HTTPException(409, "Подтверди предупреждение о возврате оплаты.")
                revoke = action == "deleteAll"
                if not rights["everyone" if revoke else "self"]:
                    raise HTTPException(403)
                await self.r.call(
                    "deleteMessages",
                    chat_id=cid,
                    message_ids=list(map(int, rights["ids"])),
                    revoke=revoke,
                )
            else:
                if (
                    not rights["pin"]
                    or rights["pinned"] != (action == "unpin")
                    or (action == "pinSelf" and not rights["private"])
                ):
                    raise HTTPException(409, "Закрепление изменилось или недоступно.")
                if action == "unpin":
                    await self.r.call("unpinChatMessage", chat_id=cid, message_id=mid)
                else:
                    await self.r.call(
                        "pinChatMessage",
                        chat_id=cid,
                        message_id=mid,
                        disable_notification=True,
                        only_for_self=action == "pinSelf",
                    )
            return {"ok": True}
        finally:
            self.busy.discard(token)

    async def choices(self, cid, mid):
        res = await self.r.call(
            "getMessageAvailableReactions", chat_id=cid, message_id=mid, row_size=8
        )
        options = {}
        if not res.get("unavailability_reason"):
            for name in ("top_reactions", "recent_reactions", "popular_reactions"):
                for item in res.get(name, []):
                    t = item["type"]
                    if key(t) != "paid" and not item.get("needs_premium"):
                        options[key(t)] = t
        return options

    async def reply_keyboard(self, cid):
        if self.r.opened != cid:
            raise HTTPException(403)
        mid = self.r.chats[cid].get("replyMarkup")
        if not mid or mid == "0":
            return None
        m = await self.current(cid, int(mid))
        if self.r.chats[cid].get("replyMarkup") != mid:
            return None
        return keyboard(m, reply=True)

    async def react(self, cid, mid, action):
        token = (cid, mid)
        if token in self.busy:
            raise HTTPException(409, "Подожди завершения действия.")
        self.busy.add(token)
        try:
            m = await self.current(cid, mid)
            info = (m.get("interaction_info") or {}).get("reactions") or {}
            chosen = {
                key(x["type"]): x["type"] for x in info.get("reactions", []) if x["is_chosen"]
            }
            k = action.key
            if k == "paid":
                raise HTTPException(403)
            if action.selected and k not in chosen:
                allowed = await self.choices(cid, mid)
                if k not in allowed:
                    raise HTTPException(409, "Эта реакция недоступна.")
                self.scope(cid)
                await self.r.call(
                    "addMessageReaction",
                    chat_id=cid,
                    message_id=mid,
                    reaction_type=allowed[k],
                    is_big=False,
                    update_recent_reactions=True,
                )
            elif not action.selected and k in chosen:
                await self.r.call(
                    "removeMessageReaction", chat_id=cid, message_id=mid, reaction_type=chosen[k]
                )
            return summary(await self.current(cid, mid), self.r.dialogs)
        finally:
            self.busy.discard(token)

    async def press(self, cid, mid, click):
        token = (cid, mid)
        if token in self.busy:
            raise HTTPException(409, "Подожди завершения действия.")
        self.busy.add(token)
        try:
            msg = await self.current(cid, mid)
            keys = keyboard(msg)
            if not keys or keys["revision"] != click.revision:
                raise HTTPException(409, "Кнопки изменились. Открой сообщение заново.")
            try:
                btn = msg["reply_markup"]["rows"][click.row][click.column]["type"]
            except IndexError:
                raise HTTPException(409, "Кнопка недоступна.") from None
            if btn["@type"] != "inlineKeyboardButtonTypeCallback":
                raise HTTPException(403)
            answer = await self.r.call(
                "getCallbackQueryAnswer",
                chat_id=cid,
                message_id=mid,
                payload={"@type": "callbackQueryPayloadData", "data": btn["data"]},
            )
            return {
                "text": answer.get("text", ""),
                "alert": answer.get("show_alert", False),
                "url": answer.get("url", ""),
            }
        finally:
            self.busy.discard(token)


def register(app, reader):
    @app.get("/api/menu/{cid}/{mid}")
    async def menu_info(cid: int, mid: int, topic: int = 0, known: str = ""):
        return await reader().interactions.menu(cid, mid, topic, known=known)

    @app.post("/api/menu/{cid}/{mid}")
    async def menu_apply(cid: int, mid: int, command: MenuAction):
        return await reader().interactions.apply(cid, mid, command)

    @app.get("/api/keyboard/{cid}")
    async def active_keyboard(cid: int):
        return {"keyboard": await reader().interactions.reply_keyboard(cid)}

    @app.get("/api/reactions/{cid}/{mid}")
    async def reactions(cid: int, mid: int):
        s = reader().interactions
        m = await s.current(cid, mid)
        return dict(summary(m, s.r.dialogs), options=list(await s.choices(cid, mid)))

    @app.post("/api/reactions/{cid}/{mid}")
    async def react(cid: int, mid: int, action: Reaction):
        return await reader().interactions.react(cid, mid, action)

    @app.post("/api/buttons/{cid}/{mid}")
    async def press(cid: int, mid: int, click: Click):
        return await reader().interactions.press(cid, mid, click)

    @app.get("/api/changes/{cid}")
    async def changes(cid: int, after: int = 0):
        s = reader().interactions
        s.scope(cid)
        return {
            "analyzable": can_analyze(s.r, cid),
            "protected": s.r.chats[cid].get("protected", False),
            "replyMarkup": s.r.chats[cid].get("replyMarkup"),
            "revision": s.revision,
            "ids": [
                str(mid) for (chat, mid), rev in s.changes.items() if chat == cid and rev > after
            ],
        }

    @app.get("/api/updated/{cid}/{mid}")
    async def updated(cid: int, mid: int):
        s = reader().interactions
        before = s.revision
        m = await s.current(cid, mid)
        parts = await s.r.parts(m) if int(m.get("media_album_id") or 0) else [m]
        s.scope(cid)
        item = s.r.bundle(parts)
        if cid == s.r.opened:
            await s.prepare([parts], [item], s.r.topic, before)
        return item

    @app.get("/api/emoji")
    async def emoji():
        r = reader()
        values = list(r.interactions.emoji)
        try:
            data = await r.call(
                "getEmojiCategories", type={"@type": "emojiCategoryTypeDefault"}, timeout=4
            )
            for category in data["categories"]:
                values.extend(category["source"].get("emojis", []))
        except TelegramError:
            pass
        return {"emoji": list(dict.fromkeys(values))}

    @app.post("/api/emoji/custom")
    async def custom(ids: list[str]):
        if len(ids) > 100 or not all(
            x.isascii() and x.isdecimal() and 0 < int(x) < 2**63 for x in ids
        ):
            raise HTTPException(400)
        stickers = await reader().call("getCustomEmojiStickers", custom_emoji_ids=ids)
        return {
            str(s["full_type"]["custom_emoji_id"]): s["emoji"]
            for s in stickers["stickers"]
            if "custom_emoji_id" in s["full_type"]
        }

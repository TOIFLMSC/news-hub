"""Telegram reactions and message buttons, independent of private feed ratings."""

from collections import OrderedDict

from fastapi import HTTPException
from pydantic import BaseModel, Field

from .dialogs import forum_id
from .forward import fingerprint
from .telegram import TelegramError


class Reaction(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    selected: bool


class Click(BaseModel):
    row: int = Field(ge=0, lt=256)
    column: int = Field(ge=0, lt=64)
    revision: str = Field(max_length=64)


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
        "keyboard": keyboard(msg),
        "interactive": not msg.get("sending_state") and not msg.get("scheduling_state"),
    }


class Interactions:
    def __init__(self, r):
        self.r = r
        self.emoji = []
        self.changes = OrderedDict()
        self.revision = 0
        self.busy = set()

    def update(self, event):
        typ = event["@type"]
        if typ == "updateActiveEmojiReactions":
            self.emoji = event["emojis"]
        if typ in ("updateMessageInteractionInfo", "updateMessageEdited", "updateMessageContent"):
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
            "replyMarkup": s.r.chats[cid].get("replyMarkup"),
            "revision": s.revision,
            "ids": [
                str(mid) for (chat, mid), rev in s.changes.items() if chat == cid and rev > after
            ],
        }

    @app.get("/api/updated/{cid}/{mid}")
    async def updated(cid: int, mid: int):
        s = reader().interactions
        m = await s.current(cid, mid)
        return s.r.bundle([m])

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

"""Loopback reader, private one-time browser launch, and bounded media transfer."""

import asyncio
import gzip
import re
import secrets
import time
from pathlib import Path
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from . import gallery, interactions, rich
from .dialogs import forum_id
from .reader import link_media, media, present, video_poster
from .telegram import TelegramError

WEB = Path(__file__).parent / "web"
PUBLIC = {"/", "/reader.js", "/reader.css", "/favicon.svg", "/healthz", "/session"}
PUBLIC.update({"/access.js", "/access.css", "/icon-180.png"})
BLOCK = 1024 * 1024
FIRST_PAGE_SECONDS = 4


class Access:
    def __init__(self):
        self.tickets = {}
        self.sessions = {}
        self.media = {}

    def issue(self, group, seconds):
        now = time.monotonic()
        for key in list(group):
            if group[key] <= now:
                del group[key]
        if len(group) >= 32:
            del group[next(iter(group))]
        value = secrets.token_urlsafe(32)
        group[value] = now + seconds
        return value

    def valid(self, key, media=False):
        return (self.media if media else self.sessions).get(key, 0) > time.monotonic()


def bounds(value, size):
    if not value:
        return 0, size - 1
    match = re.fullmatch(r"bytes=(\d{0,16})-(\d{0,16})", value)
    if match and any(match.groups()):
        a, b = match.groups()
        left = int(a) if a else max(0, size - int(b))
        right = min(size - 1, int(b)) if a and b else size - 1
        if left <= right:
            return left, min(right, left + BLOCK - 1)
    raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})


async def value(request, field):
    try:
        payload = await request.json()
        data = payload[field]
        if isinstance(data, str) and 0 < len(data) <= 1024:
            return data
    except (ValueError, TypeError, KeyError):
        pass
    raise HTTPException(400)


def register(app, tg, access):
    @app.get("/access.js")
    def access_script():
        return FileResponse(WEB / "access.js", media_type="application/javascript")

    @app.get("/access.css")
    def access_css():
        return FileResponse(WEB / "access.css")

    @app.get("/icon-180.png")
    def icon():
        return FileResponse(WEB / "icon-180.png")

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    @app.get("/reader.js")
    def javascript():
        return FileResponse(WEB / "reader.js", media_type="application/javascript")

    @app.get("/reader.css")
    def stylesheet():
        return FileResponse(WEB / "reader.css")

    @app.get("/favicon.svg")
    def favicon():
        return FileResponse(WEB / "favicon.svg", media_type="image/svg+xml")

    @app.post("/api/ticket")
    def ticket():
        return {"ticket": access.issue(access.tickets, 60)}

    @app.post("/session")
    async def enter(request: Request):
        code = await value(request, "ticket")
        if access.tickets.pop(code, 0) <= time.monotonic():
            raise HTTPException(401)
        session = access.issue(access.sessions, 12 * 3600)
        resp = JSONResponse({"session": session})
        resp.set_cookie(
            "nh_media",
            access.issue(access.media, 12 * 3600),
            httponly=True,
            samesite="strict",
            path="/media/",
        )
        return resp

    @app.exception_handler(TelegramError)
    async def failure(request, exc):
        code = exc.code if exc.code in (400, 403, 404, 409, 429, 502, 503, 504, 507) else 502
        return JSONResponse({"detail": "Telegram request unavailable"}, code)

    @app.get("/api/auth")
    async def auth():
        status = tg.status() if tg else {"state": "disabled"}
        if hasattr(app.state, "portal"):
            status = dict(status, protection=True)
        if status["state"] == "ready":
            status["sources"] = len(tg.reader_state.active)
        return status

    @app.post("/api/auth/qr")
    async def login():
        if not tg:
            raise HTTPException(503)
        await tg.login()
        return tg.status()

    @app.get("/api/auth/image")
    async def image(generation: int):
        if not tg or not tg.qr or tg.generation != generation:
            raise HTTPException(409)
        return Response(tg.qr, media_type="image/png")

    @app.post("/api/auth/password")
    async def password(request: Request):
        if not tg:
            raise HTTPException(503)
        await tg.login(await value(request, "password"))
        return tg.status()

    def reader():
        if not tg or tg.state != "ready":
            raise HTTPException(409)
        return tg.reader_state

    from . import origins
    from .forward import routes

    routes(app, reader)
    origins.register(app, reader)
    interactions.register(app, reader)

    @app.get("/api/topics/{cid}")
    async def topics(cid: int, query: str = "", cursor: str = ""):
        return await reader().dialogs.topics(cid, query, cursor)

    @app.get("/api/original/{cid}/{mid}")
    async def original_link(cid: int, mid: int):
        # getMessageLink is offline. A forwarded origin can exist without the
        # corresponding message being cached in this session.
        r = reader()
        await r.message(cid, mid)
        link = await r.call(
            "getMessageLink",
            chat_id=cid,
            message_id=mid,
            media_timestamp=0,
            checklist_task_id=0,
            poll_option_id="",
            for_album=True,
            in_message_thread=False,
        )
        if not link["link"].startswith("https://t.me/"):
            raise HTTPException(404)
        return {"url": link["link"]}

    @app.get("/media/avatar/{identity}/{ref}")
    async def avatar(identity: str, ref: str):
        data = await reader().dialogs.avatar(identity, ref)
        return Response(
            data, media_type="image/jpeg", headers={"Cross-Origin-Resource-Policy": "same-origin"}
        )

    @app.get("/api/chats")
    async def directory(request: Request, folder: str = "main"):
        response = JSONResponse(reader().directory(folder))
        headers = {"Vary": "Accept-Encoding"}
        if len(response.body) > 4096 and "gzip" in {
            s.strip() for s in request.headers.get("accept-encoding", "").split(",")
        }:
            data = await asyncio.to_thread(gzip.compress, response.body, compresslevel=2)
            return Response(
                data, media_type="application/json", headers={**headers, "Content-Encoding": "gzip"}
            )
        response.headers.update(headers)
        return response

    @app.post("/api/read-all/{cid}")
    async def read_all(
        cid: int, scope: Literal["channel", "chat", "forum"] = "channel", through: int | None = None
    ):
        boundary = await reader().read_all(cid, scope, through)
        return {"ok": True, "boundary": str(boundary)}

    @app.get("/api/preview/{cid}")
    async def channel_preview(cid: int):
        return await reader().preview_channel(cid)

    async def full_message(r, cid, mid, topic):
        gallery.scoped(r, cid, topic)
        msg = await r.message(cid, mid)
        gallery.scoped(r, cid, topic)
        if msg["chat_id"] != cid or msg["id"] != mid or (topic and forum_id(msg) != topic):
            raise HTTPException(403)
        if not rich.document(msg):
            raise HTTPException(404)
        full = await r.expand_rich(msg)
        gallery.scoped(r, cid, topic)
        return full

    @app.get("/api/rich/{cid}/{mid}")
    async def rich_post(cid: int, mid: int, topic: int = 0):
        return present(await full_message(reader(), cid, mid, topic))

    @app.post("/api/open/{cid}")
    async def switch(cid: int, topic: int = 0, first: bool = False):
        r = reader()
        try:
            async with asyncio.timeout(FIRST_PAGE_SECONDS if first else None):
                info = await r.switch(cid, topic)
                if first and cid:
                    return await r.history(cid, 0, "first", topic, info)
        except TimeoutError:
            raise TelegramError(504) from None
        return {"ok": True}

    @app.get("/api/gallery/{cid}/{mid}")
    async def neighbors(
        cid: int, mid: int, newer: bool = False, topic: int = 0, inclusive: bool = False
    ):
        return await gallery.neighbors(reader(), cid, mid, newer, topic, inclusive)

    @app.get("/media/download/{cid}/{mid}")
    async def download(cid: int, mid: int, topic: int = 0):
        return await gallery.download(reader(), cid, mid, topic, BLOCK)

    @app.get("/api/playback/{cid}/{mid}")
    async def next_playback(cid: int, mid: int, playback: str, topic: int = 0):
        try:
            async with asyncio.timeout(20):
                return await gallery.next_playback(reader(), cid, mid, topic, playback)
        except TimeoutError:
            raise TelegramError(504) from None

    @app.get("/api/history/{cid}")
    async def history(
        cid: int, anchor: int = 0, direction: str = "first", topic: int = 0, tail: bool = False
    ):
        return await reader().history(cid, anchor, direction, topic, tail=tail)

    @app.get("/api/reply/{cid}/{mid}")
    async def reply_preview(cid: int, mid: int):
        r = reader()
        m = await r.interactions.current(cid, mid)
        preview = r.reply_preview(m)
        if preview and preview["pending"]:
            try:
                original = await r.call("getRepliedMessage", chat_id=cid, message_id=mid)
            except TelegramError as exc:
                if exc.code not in (400, 403, 404):
                    raise
            else:
                r.interactions.scope(cid)
                preview = r.reply_preview(m, {(original["chat_id"], original["id"]): original})
        if preview:
            preview["pending"] = False
        return preview

    @app.get("/api/unread")
    async def unread(after: int, folder: str = "main"):
        return await reader().unread(after, folder)

    @app.post("/api/visible/{cid}/{mid}")
    async def visible(cid: int, mid: int, topic: int = 0, parts: str = ""):
        r = reader()
        if r.opened != cid or r.topic != topic:
            raise HTTPException(409)
        ids = [mid]
        if parts:
            try:
                ids = list(map(int, parts.split(",")))
            except ValueError:
                raise HTTPException(400) from None
            if not 1 <= len(ids) <= 100 or ids != sorted(set(ids)) or ids[-1] != mid:
                raise HTTPException(400)
        await r.read_call(
            "viewMessages",
            chat_id=cid,
            message_ids=ids,
            source={
                "@type": "messageSourceForumTopicHistory" if topic else "messageSourceChatHistory"
            },
            force_read=False,
        )
        if topic:
            r.forums.changed(cid, urgent=True)
        return {"ok": True}

    @app.get("/api/sponsors/{cid}")
    async def sponsored(cid: int):
        r = reader()
        if r.opened != cid or not r.chats[cid]["channel"]:
            raise HTTPException(409)
        ads = await r.call("getChatSponsoredMessages", chat_id=cid)
        return {
            "ads": [
                {
                    "mid": str(a["message_id"]),
                    "title": a["title"],
                    "text": a["content"]["text"]["text"],
                    "info": a.get("additional_info"),
                    "url": a["sponsor"]["url"],
                    "button": a["button_text"],
                    "sponsor": a["sponsor"].get("info"),
                    "recommended": a["is_recommended"],
                }
                for a in ads["messages"]
                if a["content"]["@type"] == "messageText"
            ],
            "between": ads["messages_between"],
        }

    @app.post("/api/sponsor/{cid}/{mid}")
    async def click(cid: int, mid: int):
        r = reader()
        if r.opened != cid:
            raise HTTPException(409)
        await r.call(
            "clickChatSponsoredMessage",
            chat_id=cid,
            message_id=mid,
            is_media_click=False,
            from_fullscreen=False,
        )
        return {"ok": True}

    @app.post("/worker/examples")
    async def examples(known: list[str]):
        if len(known) > 256:
            raise HTTPException(400)
        return await reader().examples(set(known))

    @app.get("/media/{cid}/{mid}")
    async def attachment(
        request: Request, cid: int, mid: int, preview: bool = False, block: int = -1,
        topic: int = 0, poster: bool = False, playback: str = "", origin: str = "",
    ):
        r = reader()
        if playback and (preview or poster or block >= 0):
            raise HTTPException(403)
        if origin and (preview or block >= 0 or topic or playback):
            raise HTTPException(403)
        if not playback and not origin and r.opened != cid and cid not in r.active:
            raise HTTPException(403)

        epoch = r.playback_epoch.get(cid, 0)

        def check_scope():
            gallery.check_access(r, cid, epoch)
            if origin:
                return r.origins.check_media(origin, cid, mid)
            if playback:
                gallery.check_playback(r, cid, mid, topic, playback)
            elif "hub_window" in request.scope or poster:
                gallery.scoped(r, cid, topic)

        stamp = check_scope()
        if block >= 0:
            m = await full_message(r, cid, mid, topic)
            content = rich.attachment(m, block)
            if not content:
                raise HTTPException(404)
            m = dict(m, content=content)
        else:
            m = await r.message(cid, mid)
            if topic and forum_id(m) != topic:
                raise HTTPException(403)
        check_scope()
        if origin and (
            m["chat_id"] != cid or m["id"] != mid or interactions.message_stamp([m]) != stamp
        ):
            raise HTTPException(409)
        if playback:
            gallery.verify_playback(m, cid, mid, topic, playback)
        if poster:
            if preview or m["chat_id"] != cid or m["id"] != mid:
                raise HTTPException(403)
            thumb = video_poster(m)
            target = (thumb, "image/jpeg", 0, 0) if thumb else None
        else:
            target = link_media(m) if preview else media(m)
        if not target:
            raise HTTPException(404)
        f, mime, _, _ = target
        size = f.get("size") or f.get("expected_size")
        if not size:
            raise HTTPException(409)
        raw = request.headers.get("range")
        if not raw and mime == "image/gif" and size > BLOCK:

            async def gif_parts():
                for offset in range(0, size, BLOCK):
                    data = await r.chunk(f["id"], offset, min(BLOCK, size - offset))
                    check_scope()
                    yield data

            return StreamingResponse(
                gif_parts(),
                media_type=mime,
                headers={
                    "Content-Length": str(size),
                    "Cross-Origin-Resource-Policy": "same-origin",
                },
            )
        left, right = bounds(raw, size)
        if not raw and size > BLOCK:
            if mime == "image/jpeg" and size <= 8 * BLOCK:
                pass
            else:
                right = BLOCK - 1
        partial = bool(raw) or right != size - 1
        chunk = await r.chunk(f["id"], left, right - left + 1)
        check_scope()
        headers = {"Accept-Ranges": "bytes", "Cross-Origin-Resource-Policy": "same-origin"}
        if partial:
            headers["Content-Range"] = f"bytes {left}-{right}/{size}"
        return Response(chunk, 206 if partial else 200, headers, media_type=mime)

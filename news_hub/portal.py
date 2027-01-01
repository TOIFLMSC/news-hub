"""Second loopback listener. Only Caddy forwards the public hostname here."""

import asyncio
import base64
import contextlib
import io
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Literal

import pyotp
import segno
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from .http_reader import WEB
from .protection import COOKIE, LOCK, TRUST, Owner, digest, required

GET = re.compile(
    r"/api/(?:settings/(?:budget|categorization|source-health)|chats|unread|emoji|timeline"
    r"|feed/report"
    r"|(?:topics|preview|sponsors|history|keyboard|changes)/-?\d+"
    r"|(?:original|rich|gallery|playback|reply|menu|reactions|updated)/-?\d+/\d+)"
)
POST = re.compile(
    r"/api/(?:feed/(?:control|answer|enter|anchor))|"
    r"/api/(?:settings/(?:budget|categorization/rollback)|resume|exclude|decision|compose|send|emoji/custom|story/preview"
    r"|forward/(?:preview|confirm|status)|pilot/(?:topic|not-ad|bookmark|time|split)"
    r"|origin/(?:open|preview)|subscription/(?:preview|confirm)"
    r"|(?:read-all|open)/-?\d+|(?:visible|sponsor|menu|reactions|buttons)/-?\d+/\d+)"
)
MEDIA = re.compile(r"/media/(?:avatar/[\w-]+/[\w.-]+|(?:download/)?-?\d+/\d+)")
ASSETS = {
    "/reader.js",
    "/reader.css",
    "/favicon.svg",
    "/access.js",
    "/access.css",
    "/app.webmanifest",
    "/icon-180.png",
    "/icon-192.png",
    "/icon-512.png",
}
SECURITY = {
    "cache-control": "private, no-store",
    "content-security-policy": "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
    "connect-src 'self'; worker-src 'none'",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cross-origin-resource-policy": "same-origin",
    "x-frame-options": "DENY",
}


class Setup(BaseModel):
    login: str = Field(default="", max_length=96)
    password: str = Field(default="", max_length=512)
    code: str = Field(default="", max_length=32)
    pin: str = Field(max_length=6)
    old_password: str = Field(default="", max_length=512)
    old_code: str = Field(default="", max_length=32)
    old_pin: str = Field(default="", max_length=6)


class Step(BaseModel, extra="forbid"):
    client: str = Field(pattern="^[0-9a-f]{64}$", max_length=64)


class AccountStep(Step):
    step: Literal["full"]
    login: str = Field(min_length=1, max_length=96)
    password: str = Field(min_length=1, max_length=512)


class CodeStep(Step):
    step: Literal["code"]
    code: str = Field(pattern="^([0-9]{6}|[0-9a-f]{24})$", max_length=24)
    challenge: str = Field(default="", pattern="^[a-zA-Z0-9_-]{43}$", max_length=43)


class PinStep(Step):
    step: Literal["pin"]
    pin: str = Field(pattern="^[0-9]{6}$", max_length=6)
    challenge: str = Field(default="", pattern="^[a-zA-Z0-9_-]{43}$", max_length=43)


class WindowEvent(BaseModel):
    phase: int | None = Field(default=None, ge=0, strict=True)


@dataclass
class Window:
    device: str
    key: str
    until: float
    tasks: set = field(default_factory=set)
    phase: int = 0
    sleeping: bool = False

    def transition(self, action, phase):
        # A late keepalive must never undo a later visibility change.
        if phase is None:
            phase = self.phase + 1
        sleeping = action == "sleep"
        if phase < self.phase or (phase == self.phase and sleeping != self.sleeping):
            raise HTTPException(409)
        if phase > self.phase:
            self.phase = phase
            if not self.sleeping or not sleeping:
                self.until = time.monotonic() + LOCK
            self.sleeping = sleeping


class Listener(uvicorn.Server):
    def capture_signals(self):
        # The main server owns shutdown and TDLib.
        return contextlib.nullcontext()


def trust(resp, token):
    resp.set_cookie(COOKIE, token, max_age=TRUST, secure=True, httponly=True, samesite="strict")
    return resp


class Portal:
    def __init__(self, private, tg, owner: Owner, host):
        self.private, self.tg, self.owner, self.host = private, tg, owner, host
        self.windows = {}
        self.pending = {}
        self.auth_lock = asyncio.Lock()
        self.api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        self.routes()
        self.api.mount("/", self.proxy)

    async def start(self):
        self.server = Listener(
            uvicorn.Config(
                self,
                host="127.0.0.1",
                port=18880,
                access_log=False,
                proxy_headers=False,
                lifespan="off",
                ws="none",
                timeout_graceful_shutdown=4,
            )
        )
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            if self.task.done():
                await self.task
                raise RuntimeError("portal did not start")
            await asyncio.sleep(0.03)
        self.reaper = asyncio.create_task(self.sweep())

    async def stop(self):
        self.server.should_exit = True
        self.reaper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.reaper
        await self.task

    async def sweep(self):
        while True:
            await asyncio.sleep(5)
            await self.sweep_windows()
            self.pending = {k: v for k, v in self.pending.items() if v[0] > time.monotonic()}

    async def sweep_windows(self):
        now = time.monotonic()
        expired = [(key, w) for key, w in self.windows.items() if now >= w.until]
        if not expired:
            return
        trusted = self.owner.trusted_devices()
        for key, w in expired:
            if w.sleeping or w.device not in trusted:
                await self.drop(key)

    async def drop(self, key):
        w = self.windows.pop(key, None)
        if w:
            for task in list(w.tasks):
                task.cancel()
            if self.tg and self.tg.state == "ready":
                await self.tg.reader_state.release(w.key)

    async def reconcile(self, rows):
        valid = {d["id"] for d in rows}
        for key, w in list(self.windows.items()):
            if w.device not in valid:
                await self.drop(key)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        req = Request(scope)
        h = req.headers
        origin = "https://" + self.host

        async def secure(event):
            if event["type"] == "http.response.start":
                headers = [
                    (k, v) for k, v in event["headers"] if k.decode().lower() not in SECURITY
                ]
                headers.extend((k.encode(), v.encode()) for k, v in SECURITY.items())
                event["headers"] = headers
            await send(event)

        if (
            h.getlist("host") != [self.host]
            or "authorization" in h
            or h.getlist("origin") not in ([], [origin])
            or h.get("sec-fetch-site") not in (None, "none", "same-origin")
            and req.url.path != "/"
            or req.method not in ("GET", "POST")
            or req.method == "POST"
            and (
                h.get("origin") != origin
                or h.get("x-hub") != "1"
                or h.get("content-type") != "application/json"
            )
        ):
            return await Response(status_code=403)(scope, receive, secure)
        if req.method == "POST":
            size = h.get("content-length", "")
            if not size.isdecimal() or len(size) > 6 or int(size) > 131072:
                return await Response(status_code=413)(scope, receive, secure)
        await self.api(scope, receive, secure)

    def window(self, req, media=False, action=""):
        row = self.owner.device(req.cookies.get(COOKIE))
        key = digest(req.headers.get("x-window", ""))
        if media:
            if req.headers.get("sec-fetch-dest") in (
                "document",
                "iframe",
                "object",
            ) and not req.url.path.startswith("/media/download/"):
                raise HTTPException(403)
            grant = req.query_params.get("view", "")
            key = next((k for k, w in self.windows.items() if w.key == grant), None)
        w = self.windows.get(key)
        if (
            not w
            or (w.sleeping and not action)
            or required(row, time.time()) != "pin"
            or row["id"] != w.device
        ):
            raise HTTPException(401)
        # No data, media or activity is authorized by the recovery credential.
        # Only an awake window can reopen its lease after an outage.
        recoverable = not w.sleeping and action in ("visible", "resume", "sleep")
        if time.monotonic() >= w.until and not recoverable and action not in ("lock", "logout"):
            raise HTTPException(401)
        return key, w

    async def proxy(self, scope, receive, send):
        req = Request(scope)
        path = scope["path"]
        media = bool(MEDIA.fullmatch(path)) and req.method == "GET"
        if not media and not (POST if req.method == "POST" else GET).fullmatch(path):
            raise HTTPException(404)
        if any(
            x not in ("first", "after", "before") for x in req.query_params.getlist("direction")
        ):
            raise HTTPException(403)
        key, w = self.window(req, media)
        # Rebuild trusted internal headers. Never pass cookies or proxy headers.
        headers = [
            (k, v)
            for k, v in scope["headers"]
            if k in (b"content-type", b"accept-encoding", b"range", b"content-length")
        ]
        headers.extend([(b"host", b"127.0.0.1"), (b"authorization", b"Window " + w.key.encode())])
        inner = dict(scope, headers=headers, hub_window=w.key)
        task = asyncio.current_task()
        w.tasks.add(task)

        receipt = req.method == "POST" and path in ("/api/decision", "/api/pilot/time")

        async def checked(event):
            if key not in self.windows or (w.sleeping and not receipt) or time.monotonic() >= w.until:
                raise asyncio.CancelledError
            await send(event)

        try:
            await self.private(inner, receive, checked)
        finally:
            w.tasks.discard(task)

    def routes(self):
        api, owner = self.api, self.owner

        @api.exception_handler(RequestValidationError)
        async def invalid(request, exc):
            return Response(status_code=400)

        @self.private.post("/api/protection/start")
        async def start_setup(request: Request):
            key = digest(request.headers["authorization"])
            secret = pyotp.random_base32()
            self.pending[key] = (time.monotonic() + 600, secret)
            uri = pyotp.TOTP(secret).provisioning_uri(name=self.host, issuer_name="Telegram Hub")
            buf = io.BytesIO()
            segno.make(uri, micro=False).save(buf, kind="png", scale=5)
            return {
                "configured": owner.configured(),
                "qr": base64.b64encode(buf.getvalue()).decode(),
            }

        @self.private.post("/api/protection/finish")
        async def finish(request: Request, data: Setup):
            key = digest(request.headers["authorization"])
            async with self.auth_lock:
                expires, secret = self.pending.get(key, (0, None))
                if expires <= time.monotonic():
                    raise HTTPException(409)
                codes = await asyncio.to_thread(owner.enroll, secret, data)
                self.pending.clear()
                await self.reconcile([])
                return {"codes": codes}

        @api.get("/")
        async def page():
            html = (WEB / "index.html").read_text(encoding="utf8")
            return HTMLResponse(
                html.replace('<html lang="ru">', '<html lang="ru" class="locked public">').replace(
                    "<head>", '<head><link rel="manifest" href="/app.webmanifest">'
                )
            )

        @api.get("/{asset}")
        async def static(asset: str):
            if "/" + asset not in ASSETS:
                raise HTTPException(404)
            return FileResponse(
                WEB / asset,
                media_type="application/manifest+json" if asset.endswith("webmanifest") else None,
            )

        @api.get("/access/state")
        async def state(request: Request):
            return {"mode": required(owner.device(request.cookies.get(COOKIE)), time.time())}

        @api.post("/access/unlock")
        async def unlock(request: Request, data: AccountStep | CodeStep | PinStep):
            if self.auth_lock.locked():
                raise HTTPException(429)
            ua = request.headers.get("user-agent", "")
            name = next(
                (
                    s
                    for s in ("iPad", "iPhone", "Android", "Windows", "Macintosh", "Linux")
                    if s in ua
                ),
                "Браузер",
            )
            async with self.auth_lock:
                result = await asyncio.to_thread(
                    owner.login,
                    request.cookies.get(COOKIE, ""),
                    data,
                    request.headers.get("x-hub-ip", "local"),
                    name,
                )
                await self.reconcile(owner.devices(""))
                if result is False:
                    raise HTTPException(409)
                if not result:
                    raise HTTPException(401)
                if isinstance(result, dict):
                    return result
                token = result
                row = owner.device(token)
                if not row:
                    raise HTTPException(401)
                device = row["id"]
                while len(self.windows) >= 32:
                    await self.drop(next(iter(self.windows)))
                value = secrets.token_urlsafe(32)
                w = Window(device, secrets.token_urlsafe(24), time.monotonic() + LOCK)
                self.windows[digest(value)] = w
                return trust(JSONResponse({"window": value, "view": w.key}), token)

        @api.post("/access/{action}")
        async def control(request: Request, action: str, event: WindowEvent, target: str = ""):
            key, w = self.window(request, action=action)
            if action == "lock":
                await self.drop(key)
            elif action in ("sleep", "resume"):
                if time.monotonic() >= w.until and (
                    event.phase is None or event.phase <= w.phase
                ):
                    raise HTTPException(401)
                w.transition(action, event.phase)
            elif action in ("visible", "active", "check"):
                if (action == "visible" or event.phase is not None) and event.phase != w.phase:
                    raise HTTPException(409)
                if w.sleeping:
                    raise HTTPException(401)
                if action == "visible":
                    # A visible window needs a short lease even during passive reading.
                    # Only deliberate activity below extends the device trust period.
                    w.until = time.monotonic() + LOCK
                if action == "active":
                    with owner.tx() as db:
                        db.execute(
                            "UPDATE web_devices SET used=? WHERE id=?", (int(time.time()), w.device)
                        )
                    w.until = time.monotonic() + LOCK
                    return trust(JSONResponse({}), request.cookies[COOKIE])
            elif action in ("devices", "revoke", "logout"):
                if w.sleeping and action != "logout":
                    raise HTTPException(401)
                if action == "logout":
                    target = w.device
                rows = owner.devices(w.device, target if action != "devices" else "")
                if action != "devices":
                    await self.reconcile(rows)
                resp = JSONResponse({"devices": rows})
                if target == w.device:
                    resp.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
                return resp
            else:
                raise HTTPException(404)
            return {}

        @api.get("/api/auth")
        async def status(request: Request):
            self.window(request)
            if self.tg and self.tg.state == "ready":
                return {
                    "state": "ready",
                    "connection": self.tg.status().get("connection"),
                    "sources": len(self.tg.reader_state.active),
                }
            return {"state": "offline"}

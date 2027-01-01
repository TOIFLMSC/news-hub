import asyncio
import hmac
import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from typing import Literal
from weakref import WeakValueDictionary

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import categorization, cloud, feed_state, pilot, recommendations, source_health, store
from .channel_access import can_analyze, can_process
from .http_reader import PUBLIC, Access, register
from .reader import Reader, window_id
from .telegram import Telegram, TelegramError, parameters


class Result(BaseModel):
    lease: str = Field(min_length=16, max_length=128)
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    model: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,60}$")


class Decision(BaseModel):
    source: str = Field(min_length=1, max_length=80)
    mid: int = Field(gt=0, lt=2**63)
    label: Literal[
        "like", "dislike", "topic", "repeat", "style", "ad", "remove", "seen", "exposed", "unread"
    ]
    revision: int | None = Field(default=None, ge=0, lt=2**63)
    stamp: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    mode: Literal["all", "selected", "missed", "saved"] | None = None
    proof: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    actionId: str | None = Field(default=None, min_length=1, max_length=128)
    hint: bool = False


class FeedMode(BaseModel):
    mode: Literal["all", "selected", "missed", "saved", "chat", "review", "help"]


def create_app(path, revision, telegram=None):
    with closing(sqlite3.connect(path)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise RuntimeError("migrate first")
        db.execute("PRAGMA journal_mode=WAL")
    tg = telegram
    if tg is None and os.getenv("NEWS_HUB_TELEGRAM_DIR"):
        tg = Telegram(path, parameters())
    if tg:
        tg.reader_state = Reader(tg)

    portal = None
    @asynccontextmanager
    async def lifespan(app):
        recommendations.recover_interrupted(path)
        if tg:
            await tg.start()
        if portal:
            await portal.start()
        if runner:
            runner.task=asyncio.create_task(runner.run())
        try:
            yield
        finally:
            if runner:
                runner.stopping.set()
                await runner.task
            if portal:
                await portal.stop()
            if tg:
                await tg.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    access = Access()
    register(app, tg, access)
    recommendations.register(app, path, tg)
    from . import vision_source

    vision_source.register(app, path, tg)
    runner = cloud.register(app, path, tg)
    categorization.register(app, path)
    tokens = {k: os.getenv(f"NEWS_HUB_{k}_TOKEN", "") for k in ("UI", "WORKER")}
    if tokens["UI"] and tokens["UI"] == tokens["WORKER"]:
        raise RuntimeError("separate credentials required")

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        route = request.url.path
        if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
            return JSONResponse({"detail": "invalid origin"}, status_code=403)
        if route not in PUBLIC:
            role = "WORKER" if route.startswith("/worker/") else "UI"
            token = tokens[role]
            auth = request.headers.get("authorization", "")
            master = len(token) >= 32 and hmac.compare_digest(
                auth.encode(), ("Bearer " + token).encode()
            )
            session = auth[7:] if auth.startswith("Bearer ") else ""
            if route.startswith("/media/"):
                session = request.cookies.get("nh_media", "")
            if "hub_window" not in request.scope and not master and (
                role == "WORKER"
                or route == "/api/ticket"
                or not access.valid(session, route.startswith("/media/"))
            ):
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
            if (
                tg
                and tg.state != "ready"
                and not (route.startswith("/api/auth") or route in ("/api/ticket", "/api/status"))
            ):
                return JSONResponse({"detail": "not linked"}, 409)
        window = request.scope.get("hub_window")
        if not window and route not in PUBLIC:
            window = pilot.token("local", auth)
        context = window_id.set(window or "local")
        guard = feed_state.authorized.set(lambda: (
            any(w.key == window and w.until > time.monotonic() and not w.sleeping
                for w in portal.windows.values())
            if "hub_window" in request.scope and portal else master or access.valid(session)
        ) if route not in PUBLIC else None)
        try:
            response = await call_next(request)
        finally:
            window_id.reset(context)
            feed_state.authorized.reset(guard)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.get("/healthz")
    def health():
        with store.transaction(path) as db:
            db.execute("SELECT 1 FROM jobs LIMIT 1")
        return {"status": "ok", "revision": revision}

    @app.get("/api/status")
    def status():
        with store.transaction(path) as db:
            return store.status(db)

    @app.get("/api/feed")
    async def feed():
        def candidates():
            verified = json.dumps([str(cid) for cid in tg.reader_state.checked]) if tg else None
            with store.transaction(path) as db:
                return store.feed(db, verified)

        rows = candidates()
        if not tg:
            return rows

        async def resolve(row):
            cid = int(row["source"])
            if cid not in tg.reader_state.checked:
                return None
            try:
                msg = await tg.reader_state.message(cid, int(row["mid"]))
                parts = await tg.reader_state.parts(msg)
            except TelegramError as exc:
                if exc.channel_private or exc.code == 403:
                    return None
                if exc.code != 404:
                    raise
                if cid in tg.reader_state.blocked:
                    return None
                with store.transaction(path) as db:
                    db.execute(
                        "DELETE FROM posts WHERE source=? AND mid=? AND seen=0",
                        (str(cid), row["mid"]),
                    )
                return None
            chat = tg.reader_state.chats.get(cid)
            if cid not in tg.reader_state.active or not parts or not all(
                p.get("chat_id") == cid and can_process(tg.reader_state, p) for p in parts
            ):
                return None
            if parts[-1]["id"] != int(row["mid"]):
                tg.reader_state.due[cid] = 0
                return None
            return dict(tg.reader_state.bundle(parts), name=chat["name"], avatar=chat.get("avatar"))

        # Resolve a bounded window concurrently. gather retains publication order.
        out = []
        attempted = set()
        budget = len(rows)
        while rows and budget:
            size = min(budget, 4)
            current, rows = rows[:size], rows[size:]
            budget -= len(current)
            attempted.update((row["source"], row["mid"]) for row in current)
            batch = await asyncio.gather(*(resolve(row) for row in current))
            out.extend(m for m in batch if m)
            # A blocked source may have occupied the entire first window.
            lost = any(int(row["source"]) not in tg.reader_state.checked for row in current)
            if len(out) < 24 and rows and budget and not lost:
                continue
            fresh = candidates()
            if lost:
                rows = [row for row in fresh if (row["source"], row["mid"]) not in attempted]
            eligible = {(row["source"], row["mid"]) for row in fresh}
            out = [
                m
                for m in out
                if (m["source"], m["mid"]) in eligible
                and int(m["source"]) in tg.reader_state.checked
                and can_analyze(tg.reader_state, int(m["source"]))
            ]
            if len(out) >= 24:
                break
        return out[:24]

    decision_locks = WeakValueDictionary()

    @app.post("/api/feed/enter")
    async def enter_feed(item: FeedMode):
        with store.transaction(path) as db:
            feed_state.enter(db, item.mode, reset=True)
        return {"ok": True}

    @app.post("/api/decision")
    async def decide(item: Decision):
        # A later vote or removal must wait for the earlier Telegram lookup and
        # commit, without blocking decisions for other publications.
        lock = decision_locks.setdefault((item.source, item.mid), asyncio.Lock())
        async with lock:
            return await apply_decision(item)

    async def apply_decision(item: Decision):
        try:
            if item.mode:
                with store.transaction(path) as db:
                    if feed_state.validate(db, item)[-1]:
                        return feed_state.apply(db, item, None)
                if tg:
                    return await tg.reader_state.decide(
                        int(item.source), item.mid, item.label, impression=item
                    )
                with store.transaction(path) as db:
                    return feed_state.apply(db, item, None)
            if item.proof or item.label in ("seen", "unread", "exposed"):
                feed_state.conflict()
            if tg:
                await tg.reader_state.decide(
                    int(item.source), item.mid, item.label, impression=item if item.stamp else None
                )
                return status()
            with store.transaction(path) as db:
                store.rate(
                    db, item.source, item.mid, None if item.label == "remove" else item.label
                )
                return store.status(db)
        except KeyError:
            raise HTTPException(404, "original unavailable") from None
        except ValueError:
            raise HTTPException(409, "resume channel before rating") from None

    @app.post("/api/resume")
    async def resume(source: str):
        if tg and not can_analyze(tg.reader_state, int(source)):
            raise HTTPException(403, "Канал недоступен для разбора.")
        with store.transaction(path) as db:
            store.resume(db, source)
            if (
                tg
                and db.execute("SELECT 1 FROM sources WHERE active AND id=?", (source,)).fetchone()
            ):
                if int(source) not in tg.reader_state.active:
                    tg.reader_state.access_changed(int(source))
                tg.reader_state.active.add(int(source))
                tg.reader_state.excluded.discard(int(source))
                tg.reader_state.due[int(source)] = 0
            return store.status(db)

    @app.post("/api/exclude")
    async def exclude(source: str):
        tracked = False
        with store.transaction(path) as db:
            if tg:
                cid = int(source)
                tracked = cid in tg.reader_state.active
                count = source_health.snapshot(db, source) if tracked else None
            store.exclude(db, source)
            status = store.status(db)
        if tg:
            tg.reader_state.access_changed(cid)
            tg.reader_state.active.discard(cid)
            tg.reader_state.pending_checks.discard(cid)
            tg.reader_state.excluded.add(cid)
            tg.reader_state.invalidate_scan(cid)
            tg.reader_state.checked.discard(cid)
            tg.reader_state.due.pop(cid, None)
            if tracked:
                source_health.journal(path, cid, "excluded", "exclude", outcome="excluded", count=count)
        return status

    @app.post("/worker/claim")
    async def claim():
        if tg:
            raise HTTPException(409, "Обнови Worker для расчёта рекомендаций")
        with store.transaction(path) as db:
            return store.claim(db)

    @app.post("/worker/results")
    def complete(items: list[Result]):
        if tg:
            raise HTTPException(409, "Обнови Worker для расчёта рекомендаций")
        if len(items) > 64:
            raise HTTPException(400, "batch too large")
        with store.transaction(path) as db:
            return {"accepted": sum(store.finish(db, i.lease, i.score, i.model) for i in items)}

    if os.getenv("NEWS_HUB_PUBLIC_HOST"):
        from .portal import Portal
        from .protection import Owner

        portal = Portal(app, tg, Owner(path, os.environ["NEWS_HUB_SEAL"],
                                      os.environ["NEWS_HUB_PEPPER"]), os.environ["NEWS_HUB_PUBLIC_HOST"])
        app.state.portal = portal
    return app

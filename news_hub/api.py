import hmac
import os
import sqlite3
from contextlib import closing
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import store


class Result(BaseModel):
    lease: str = Field(min_length=16, max_length=128)
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    model: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,60}$")


class Decision(BaseModel):
    source: str
    mid: int
    label: Literal["like", "dislike", "topic", "repeat", "style", "remove", "seen"]


def create_app(path, revision):
    with closing(sqlite3.connect(path)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise RuntimeError("migrate first")
        db.execute("PRAGMA journal_mode=WAL")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    tokens = {k: os.getenv(f"NEWS_HUB_{k}_TOKEN", "") for k in ("UI", "WORKER")}
    if tokens["UI"] and tokens["UI"] == tokens["WORKER"]:
        raise RuntimeError("separate credentials required")

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        if request.url.path != "/healthz":
            role = "WORKER" if request.url.path.startswith("/worker/") else "UI"
            token = tokens[role]
            auth = request.headers.get("authorization", "")
            if len(token) < 32 or not hmac.compare_digest(
                auth.encode(), ("Bearer " + token).encode()
            ):
                return JSONResponse({"detail": "unauthorized"}, status_code=401)
            if request.headers.get("origin") not in (None, str(request.base_url).rstrip("/")):
                return JSONResponse({"detail": "invalid origin"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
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
    def feed():
        with store.transaction(path) as db:
            return store.feed(db)

    @app.post("/api/decision")
    def decide(item: Decision):
        try:
            with store.transaction(path) as db:
                if item.label == "seen":
                    store.mark(db, item.source, item.mid)
                else:
                    store.rate(
                        db, item.source, item.mid, None if item.label == "remove" else item.label
                    )
                return store.status(db)
        except KeyError:
            raise HTTPException(404, "original unavailable") from None
        except ValueError:
            raise HTTPException(409, "resume channel before rating") from None

    @app.post("/api/resume")
    def resume(source: str):
        with store.transaction(path) as db:
            store.resume(db, source)
            return store.status(db)

    @app.post("/api/exclude")
    def exclude(source: str):
        with store.transaction(path) as db:
            store.exclude(db, source)
            return store.status(db)

    @app.post("/worker/claim")
    def claim():
        with store.transaction(path) as db:
            return store.claim(db)

    @app.post("/worker/results")
    def complete(items: list[Result]):
        if len(items) > 64:
            raise HTTPException(400, "batch too large")
        with store.transaction(path) as db:
            return {"accepted": sum(store.finish(db, i.lease, i.score, i.model) for i in items)}

    return app

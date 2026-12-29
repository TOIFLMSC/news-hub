"""Read-only material for the authenticated desktop worker. No chat or file-id lookup API."""

import asyncio
import base64
import json
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import albums, pilot
from .interactions import message_stamp, paid_post
from .reader import combined, eligible, media
from .telegram import TelegramError


class Scope(BaseModel, extra="forbid"):
    scope: Literal["bench", "feed"]


class Pick(Scope):
    key: str = Field(pattern="^[0-9a-f]{64}$")
    stamp: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class Checks(BaseModel, extra="forbid"):
    stamps: dict[str, str] = Field(max_length=256)


def allowed(row, reader):
    cid = int(row["source"])
    chat = reader.chats.get(cid)
    return (
        cid in reader.checked
        and cid in reader.active
        and chat
        and chat["channel"]
        and not chat.get("protected")
    )


def grants(path):
    policy = Path(path).with_name("vision-sources.json")
    try:
        if not stat.S_ISREG(policy.lstat().st_mode):
            return set()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(policy, flags), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                return set()
            doc = json.loads(handle.read(65537))
        if (
            not policy.is_symlink()
            and isinstance(doc, list)
            and all(isinstance(k, str) for k in doc)
        ):
            return set(doc)
    except (OSError, ValueError, RecursionError):
        pass
    return set()


def candidates(db, scope, reader, permitted, address=None):
    where = (
        "c.mid IS NOT NULL"
        if scope == "bench"
        else "j.mid IS NOT NULL AND NOT p.seen AND p.mid>s.read_until"
    )
    if address:
        where += " AND p.source=? AND p.mid=?"
    rows = db.execute(
        f"""SELECT p.source,p.mid,p.revision,p.published,c.category,b.mid AS broad
        FROM posts p JOIN sources s ON p.source=s.id
        LEFT JOIN corrections c USING(source,mid,revision)
        LEFT JOIN broad_topics b USING(source,mid,revision)
        LEFT JOIN jobs j USING(source,mid)
        WHERE s.active AND NOT s.excluded AND {where}
        ORDER BY p.published DESC,p.source,p.mid DESC""",
        address or (),
    )
    selected = {}
    for r in rows:
        if pilot.token(r["source"]) not in permitted or not allowed(r, reader):
            continue
        key = pilot.token(r["source"], r["mid"], r["revision"])
        if scope == "bench":
            key = pilot.token(key, r["category"], r["broad"] is not None)
        selected[key] = r
    return selected


def require(ok):
    if not ok:
        raise HTTPException(409, "Original unavailable")


@contextmanager
def reading(path):
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    ) as db:
        db.row_factory = sqlite3.Row
        yield db


def check_parts(parts, row):
    require(0 < len(parts) <= 10 and parts[-1]["id"] == row["mid"])
    require(max(m.get("edit_date") or m["date"] for m in parts) == row["revision"])
    require([m["id"] for m in parts] == (row["album"] or [row["mid"]]))
    require(bool(row["album"]) == bool(albums.key(parts[-1])))
    for part in parts:
        c = part["content"]
        require(
            str(part["chat_id"]) == row["source"]
            and albums.key(part) == albums.key(parts[-1])
            and eligible(part)
            and not part.get("forward_info")
            and not paid_post(part)
            and not c.get("has_spoiler")
            and not c.get("is_secret")
            and c["@type"]
            in {"messageText", "messagePhoto", "messageVideo", "messageAudio", "messageAnimation"}
        )


def with_album(db, r):
    members = [
        x[0]
        for x in db.execute(
            "SELECT part FROM album_parts WHERE source=? AND mid=? ORDER BY part",
            (r["source"], r["mid"]),
        )
    ]
    return dict(r, album=members)


def record(path, reader, item, address=None):
    with reading(path) as db:
        row = candidates(db, item.scope, reader, grants(path), address).get(item.key)
        require(row)
        return with_album(db, row)


def parent_record(path, row, mid, scope, existing=None):
    # No history crawl. Only a separately retained, eligible channel original.
    if not mid:
        return None
    with nullcontext(existing) if existing is not None else reading(path) as db:
        r = db.execute(
            """SELECT p.source,p.mid,p.revision FROM posts p
            JOIN sources s ON s.id=p.source
            LEFT JOIN corrections c USING(source,mid,revision)
            LEFT JOIN jobs j USING(source,mid)
            WHERE p.source=? AND p.mid=coalesce((SELECT mid FROM album_parts
            WHERE source=? AND part=?),?) AND p.mid<? AND s.active AND NOT s.excluded
            AND ((?='bench' AND c.mid IS NOT NULL) OR (j.mid IS NOT NULL AND NOT p.seen AND p.mid>s.read_until))
            AND p.published BETWEEN ? AND ?""",
            (
                row["source"],
                row["source"],
                mid,
                mid,
                row["mid"],
                scope,
                row["published"] - 48 * 3600,
                row["published"],
            ),
        ).fetchone()
        return with_album(db, r) if r else None


async def material(path, reader, item, address):
    row = record(path, reader, item, address)
    cid = int(row["source"])
    address = (row["source"], row["mid"])
    version = reader.content_versions.get(cid, 0)
    parts = await reader.parts(await reader.message(cid, row["mid"]))
    check_parts(parts, row)
    parent = albums.parent(parts)
    prior = parent_record(path, row, parent, item.scope)
    parent_parts = []
    if prior:
        parent_parts = await reader.parts(await reader.message(cid, prior["mid"]))
        check_parts(parent_parts, prior)
        require(parent in {p["id"] for p in parent_parts})
    stamp = pilot.token(
        item.key,
        message_stamp(parts),
        message_stamp(parent_parts),
        parent,
        row["category"] if item.scope == "bench" else "",
        bool(row["broad"]),
    )

    def current():
        require(reader.content_versions.get(cid, 0) == version)
        require(
            record(path, reader, item, address) == row
            and parent_record(path, row, parent, item.scope) == prior
        )

    current()
    if item.stamp:
        require(item.stamp == stamp)
        if item.scope == "feed":
            # Short-lived proof for a batch validator. No texts, images or TDLib files.
            proofs = reader.vision_proofs
            proofs.pop(item.key, None)
            if len(proofs) >= 4096:
                proofs.pop(next(iter(proofs)))
            proofs[item.key] = (time.monotonic() + 900, stamp, version, row, parent, prior)
        return {"valid": True}
    photos = []
    total = 0
    for part in parts:
        if part["content"]["@type"] != "messagePhoto":
            continue
        target = media(part)
        require(target and target[1] == "image/jpeg")
        f = target[0]
        size = f.get("size") or f.get("expected_size") or 0
        total += size
        require(0 < size <= 4 * 1024**2 and total <= 12 * 1024**2)
        current()
        blob = await reader.chunk(f["id"], 0, size)
        require(len(blob) == size)
        photos.append(base64.b64encode(blob).decode("ascii"))
    current()
    return {
        "text": combined(parts),
        "parent": combined(parent_parts),
        "photos": photos,
        "stamp": stamp,
        "key": item.key,
        "author": pilot.token(row["source"]),
    }


def valid_keys(path, db, tg, stamps):
    if not tg or tg.state != "ready" or not stamps:
        return []
    reader = tg.reader_state
    permitted = grants(path)
    keys = []
    now = time.monotonic()
    for key, stamp in stamps.items():
        proof = reader.vision_proofs.get(key)
        if not proof:
            continue
        expires, expected, version, row, parent, prior = proof
        cid = int(row["source"])
        if now >= expires or expected != stamp or reader.content_versions.get(cid, 0) != version:
            continue
        address = (row["source"], row["mid"])
        current = candidates(db, "feed", reader, permitted, address).get(key)
        if (
            current
            and with_album(db, current) == row
            and parent_record(path, row, parent, "feed", db) == prior
        ):
            keys.append(key)
    return keys


def register(app, path, tg):
    limit = asyncio.Semaphore(2)
    addresses = {"bench": {}, "feed": {}}
    if tg:
        tg.reader_state.vision_proofs = {}

    @app.post("/worker/v2/vision/check")
    async def validate(item: Checks):
        with reading(path) as db:
            return {"valid": valid_keys(path, db, tg, item.stamps)}

    def reader():
        require(tg and tg.state == "ready")
        return tg.reader_state

    @app.post("/worker/v2/vision/list")
    async def listing(item: Scope):
        with reading(path) as db:
            results = []
            fresh = {}
            for key, r in candidates(db, item.scope, reader(), grants(path)).items():
                fresh[key] = (r["source"], r["mid"])
                entry = {"key": key, "author": pilot.token(r["source"])}
                if item.scope == "bench":
                    entry.update(label=r["category"], broad=r["broad"] is not None)
                results.append(entry)
            addresses[item.scope] = fresh
        return {"items": results}

    @app.post("/worker/v2/vision/get")
    async def get(item: Pick):
        try:
            async with limit, asyncio.timeout(25):
                data = await material(path, reader(), item, addresses[item.scope].get(item.key))
                return JSONResponse(data, headers={"Cache-Control": "no-store"})
        except (TelegramError, TimeoutError):
            raise HTTPException(409, "Unavailable") from None

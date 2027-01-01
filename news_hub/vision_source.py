"""Read-only material for the authenticated desktop worker. No chat or file-id lookup API."""

import asyncio
import base64
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import albums, pilot, store
from .channel_access import can_analyze, can_export, can_process, paid_post
from .interactions import message_stamp
from .reader import combined, media, original
from .telegram import TelegramError
from .vision_meter import Paused, uncertain_input


class Scope(BaseModel, extra="forbid"):
    scope: Literal["bench", "feed"]


class RevisionAdvanced(Exception):
    """The previous key is retired. Start over with the newly ingested original."""

    def __init__(self, *, local=False):
        self.local = local


class Pick(Scope):
    key: str = Field(pattern="^[0-9a-f]{64}$")
    stamp: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class Checks(BaseModel, extra="forbid"):
    stamps: dict[str, str] = Field(max_length=256)


def allowed(row, reader):
    cid = int(row["source"])
    return (
        cid in reader.checked
        and cid in reader.active
        and can_analyze(reader, cid)
    )


def candidates(db, scope, reader, address=None):
    # The cloud queue additionally accepts explicitly selected rated originals.
    where = (
        "c.mid IS NOT NULL"
        if scope == "bench"
        else "w.mid IS NOT NULL"
    )
    if address:
        where += " AND p.source=? AND p.mid=?"
    rows = db.execute(
        f"""SELECT p.source,p.mid,p.revision,p.published,c.category,b.mid AS broad,j.pending,j.score,
        w.stamp AS expected_stamp,
        x.mid IS NOT NULL AS private FROM posts p JOIN sources s ON p.source=s.id
        LEFT JOIN private_posts x USING(source,mid)
        LEFT JOIN corrections c USING(source,mid,revision)
        LEFT JOIN broad_topics b USING(source,mid,revision)
        LEFT JOIN jobs j USING(source,mid)
        LEFT JOIN cloud_work w USING(source,mid,revision)
        WHERE s.active AND NOT s.excluded AND {where}
        AND x.suspended IS NOT 1
        AND NOT EXISTS(SELECT 1 FROM private_context d JOIN private_posts h
                       ON h.source=d.source AND h.mid=d.parent
                       WHERE d.source=p.source AND d.mid=p.mid AND h.suspended)
        ORDER BY p.published DESC,p.source,p.mid DESC""",
        address or (),
    )
    selected = {}
    for r in rows:
        if not allowed(r, reader):
            continue
        key = pilot.token(r["source"], r["mid"], r["revision"])
        if scope == "bench":
            if reader.chats[int(r["source"])].get("protected") or r["private"]:
                continue
            key = pilot.token(key, r["category"], r["broad"] is not None)
        selected[key] = r
    return selected


class Unavailable(HTTPException):
    def __init__(self, reason):
        super().__init__(409, "Original unavailable")
        self.reason = reason


def require(ok, reason="unavailable"):
    if not ok:
        raise Unavailable(reason)


@contextmanager
def reading(path):
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    ) as db:
        db.row_factory = sqlite3.Row
        yield db


def check_parts(reader, parts, row):
    require(0 < len(parts) <= 10 and parts[-1]["id"] == row["mid"], "membership")
    require(max(m.get("edit_date") or m["date"] for m in parts) == row["revision"], "revision")
    require([m["id"] for m in parts] == (row["album"] or [row["mid"]]), "membership")
    require(bool(row["album"]) == bool(albums.key(parts[-1])), "membership")
    if row.get("expected_stamp"):
        require(message_stamp(parts) == row["expected_stamp"], "selection")
    for part in parts:
        require(
            str(part["chat_id"]) == row["source"]
            and albums.key(part) == albums.key(parts[-1])
            and can_process(reader, part), "access"
        )
    # A valid original can still lack supported cloud input. Never grant
    # local-only status to stale, unavailable or partially fetched material.
    return all(
        not part.get("forward_info")
        and not paid_post(part)
        and not part["content"].get("has_spoiler")
        and not part["content"].get("is_secret")
        and part["content"]["@type"]
        in {
            "messageText",
            "messagePhoto",
            "messageVideo",
            "messageAudio",
            "messageAnimation",
            "messagePoll",
        }
        for part in parts
    )


def with_album(db, r):
    members = [
        x[0]
        for x in db.execute(
            "SELECT part FROM album_parts WHERE source=? AND mid=? ORDER BY part",
            (r["source"], r["mid"]),
        )
    ]
    result = dict(r, album=members)
    # Queue progress is not part of the original or its sharing proof.
    result.pop("pending", None)
    result.pop("score", None)
    if not result.get("expected_stamp"):
        result.pop("expected_stamp", None)
    return result


def record(path, reader, item, address=None):
    with reading(path) as db:
        row = candidates(db, item.scope, reader, address).get(item.key)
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
            AND ((?='bench' AND c.mid IS NOT NULL) OR (NOT p.seen AND p.mid>s.read_until
                 AND (j.mid IS NOT NULL OR EXISTS(
                    SELECT 1 FROM private_context d JOIN private_posts x
                    ON x.source=d.source AND x.mid=d.parent
                    WHERE d.source=p.source AND d.parent=p.mid AND d.mid=?
                    AND NOT d.retired AND x.retired AND NOT x.suspended))))
            AND p.published BETWEEN ? AND ?""",
            (
                row["source"],
                row["source"],
                mid,
                mid,
                row["mid"],
                scope,
                row["mid"],
                row["published"] - 48 * 3600,
                row["published"],
            ),
        ).fetchone()
        return with_album(db, r) if r else None


def check_original(path, reader, item, row, parts, version, *, local_proof, child=None):
    """A newer original must pass access and membership, even for local-only use."""
    if not local_proof or item.scope != "feed":
        require(parts and can_export(reader, parts))
        return check_parts(reader, parts, row)
    if not parts:
        return check_parts(reader, parts, row)
    revision = max(p.get("edit_date") or p["date"] for p in parts)
    if revision <= row["revision"]:
        return check_parts(reader, parts, row)
    # A false return only denies cloud sharing. Invalid originals raise above.
    share = check_parts(reader, parts, {**row, "revision": revision})
    cid = int(row["source"])
    with store.transaction(path) as db:
        require(
            reader.tg.state == "ready"
            and getattr(reader.tg, "connection", "Ready") == "Ready"
            and reader.content_versions.get(cid, 0) == version, "changed"
        )
        target = (row["source"], row["mid"])
        old_key = pilot.token(*target, row["revision"])
        live = candidates(db, "feed", reader, target).get(old_key)
        require(live, "access")
        if child:
            address = (child["source"], child["mid"])
            reply = candidates(db, "feed", reader, address).get(item.key)
            require(reply and with_album(db, reply) == child, "changed")
            require(parent_record(path, child, row["mid"], "feed", db) == row, "changed")
        else:
            require(with_album(db, live) == row, "changed")
        require(store.room(db, path))
        original(db, parts, protected=reader.chats[cid].get("protected", False))
    reader.vision_proofs.pop(old_key, None)
    reader.vision_proofs.pop(item.key, None)
    raise RevisionAdvanced(local=not share)


async def material(
    path, reader, item, address, *, can_bill=True, local_proof=False, metadata_only=False,
    inspect_only=False, verify_text=False,
):
    row = record(path, reader, item, address)
    cid = int(row["source"])
    address = (row["source"], row["mid"])
    version = reader.content_versions.get(cid, 0)
    parts = await reader.parts(await reader.message(cid, row["mid"]))
    share = check_original(path, reader, item, row, parts, version, local_proof=local_proof)
    require(share or item.scope == "feed")
    parent = albums.parent(parts)
    prior = parent_record(path, row, parent, item.scope)
    parent_parts = []
    share_parent = False
    if prior and share:
        parent_parts = await reader.parts(await reader.message(cid, prior["mid"]))
        require(parent in {p["id"] for p in parent_parts})
        share_parent = check_original(
            path, reader, item, prior, parent_parts, version, local_proof=local_proof, child=row
        )
        require(share_parent or item.scope == "feed")
    files = []
    total = 0
    for part in parts:
        if not share or part["content"]["@type"] != "messagePhoto":
            continue
        target = media(part)
        if not target or target[1] != "image/jpeg":
            share = False
            break
        f = target[0]
        size = f.get("size") or f.get("expected_size") or 0
        if size <= 0:
            share = False
            break
        total += size
        if size > 4 * 1024**2 or total > 12 * 1024**2:
            share = False
            break
        files.append((f["id"], size))
    require(share or item.scope == "feed")
    stamp = pilot.token(
        item.key,
        message_stamp(parts),
        message_stamp(parent_parts),
        parent,
        row["category"] if item.scope == "bench" else "",
        bool(row["broad"]),
    )
    # Keep already paid, fully eligible stamps compatible. A restricted
    # original or parent must invalidate any previous grant even without edits.
    if not share or (prior and not share_parent):
        stamp = pilot.token(stamp, "restricted", share, share_parent)

    def current():
        require(reader.content_versions.get(cid, 0) == version, "changed")
        require(
            record(path, reader, item, address) == row
            and parent_record(path, row, parent, item.scope) == prior, "changed"
        )

    current()
    if metadata_only:
        return {"valid": True}
    if item.scope == "feed":
        old = reader.vision_proofs.get(item.key)
        if old and old[1] != stamp:
            reader.vision_proofs.pop(item.key, None)
    if item.stamp:
        require(item.stamp == stamp, "stamp")
        if item.scope == "feed":
            # Short-lived proof for a batch validator. No texts, images or TDLib files.
            proofs = reader.vision_proofs
            proofs.pop(item.key, None)
            if len(proofs) >= 4096:
                proofs.pop(next(iter(proofs)))
            proofs[item.key] = (time.monotonic() + 900, stamp, version, row, parent, prior)
        return {"valid": True}

    if inspect_only:
        return {"stamp": stamp}

    def local_only():
        require(item.scope == "feed")
        return {
            "key": item.key,
            "author": pilot.token(row["source"]),
            "stamp": stamp,
            "localOnly": True,
            "text": "",
            "parent": "",
            "photos": [],
        }

    if not share:
        return local_only()
    if not can_bill and (not verify_text or files):
        raise Paused("budget")
    photos = []
    for file_id, size in files:
        current()
        blob = await reader.chunk(file_id, 0, size)
        require(len(blob) == size)
        photos.append(base64.b64encode(blob).decode("ascii"))
    current()
    material = {
        "text": combined(parts),
        "parent": combined(parent_parts) if share_parent else "",
        "photos": photos,
        "stamp": stamp,
        "key": item.key,
        "author": pilot.token(row["source"]),
    }
    if local_proof:
        material["original_stamp"] = message_stamp(parts)
        material["parent_stamp"] = message_stamp(parent_parts) if parent_parts else None
    return material


def valid_rows(path, db, tg, stamps):
    if not tg or tg.state != "ready" or not stamps:
        return {}
    reader = tg.reader_state
    rows = {}
    now = time.monotonic()
    for key, stamp in stamps.items():
        proof = reader.vision_proofs.get(key)
        if not proof:
            continue
        expires, expected, version, row, parent, prior = proof
        cid = int(row["source"])
        if now >= expires or expected != stamp or reader.content_versions.get(cid, 0) != version:
            continue
        # A pending reservation is legitimate during transport. It must never
        # authorize an already cached result with an uncertain receipt.
        if db.execute(
            "SELECT 1 FROM cloud_cache WHERE id=? AND stamp=?", (key, stamp)
        ).fetchone() and uncertain_input(db, key):
            continue
        address = (row["source"], row["mid"])
        current = candidates(db, "feed", reader, address).get(key)
        if (
            current
            and with_album(db, current) == row
            and parent_record(path, row, parent, "feed", db) == prior
        ):
            rows[key] = address
    return rows


def valid_keys(path, db, tg, stamps):
    return list(valid_rows(path, db, tg, stamps))


def register(app, path, tg):
    limit = asyncio.Semaphore(2)
    locks = [asyncio.Lock() for _ in range(64)]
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

    def ensure_legacy(item):
        if item.scope == "feed":
            with reading(path) as db:
                require(not db.execute("SELECT 1 FROM cloud_control").fetchone())

    @app.post("/worker/v2/vision/list")
    async def listing(item: Scope):
        ensure_legacy(item)
        with reading(path) as db:
            results = []
            fresh = {}
            for key, r in candidates(db, item.scope, reader()).items():
                fresh[key] = (r["source"], r["mid"])
                entry = {"key": key, "author": pilot.token(r["source"])}
                if item.scope == "bench":
                    entry.update(label=r["category"], broad=r["broad"] is not None)
                else:
                    entry["pending"] = bool(r["pending"])
                results.append(entry)
            addresses[item.scope] = fresh
        return {"items": results}

    @app.post("/worker/v2/vision/get")
    async def get(item: Pick):
        ensure_legacy(item)
        try:
            async with asyncio.timeout(25), locks[int(item.key[:2], 16) % len(locks)], limit:
                state = reader()
                try:
                    data = await material(path, state, item, addresses[item.scope].get(item.key))
                except (HTTPException, TelegramError, TimeoutError, asyncio.CancelledError):
                    if item.scope == "feed":
                        state.vision_proofs.pop(item.key, None)
                    raise
                return JSONResponse(data, headers={"Cache-Control": "no-store"})
        except (TelegramError, TimeoutError):
            raise HTTPException(409, "Unavailable") from None

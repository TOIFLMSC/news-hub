"""The server owns the paid queue. The desktop can only rank verified input."""

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import time
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import (
    budget,
    pilot,
    prompt_learning,
    prompt_memory,
    store,
    topic_prompt,
    vision,
    vision_input,
)
from . import vision_source as source
from .telegram import TelegramError
from .vision_meter import (
    DOLLAR,
    PHOTO,
    TEXT,
    Meter,
    PaidInput,
    Paused,
    check_input,
    input_digest,
    paid_inputs,
)
from .vision_meter import FEED_VERSION as VERSION

TTL = store.PHOTO_TTL
log = logging.getLogger(__name__)


class Ack(BaseModel):
    ids: list[str] = Field(max_length=64)


def enabled(db):
    return db.execute("SELECT 1 FROM cloud_control WHERE id=1").fetchone() is not None


def pending_receipts(db):
    return [
        {
            "profile": "news.photo-context",
            "model": model,
            "request_id": key,
            "at": at,
            "tokens": tokens,
            "amount": None if cost is None else cost / DOLLAR,
        }
        for key, model, at, tokens, cost in db.execute("""
        SELECT id,coalesce(actual,model),started,inp+out,cost FROM calls
        WHERE kind='feed' AND sent=0 AND state NOT IN ('pending','cancelled')
        ORDER BY started,id LIMIT 64""")
    ]


def prepared(db, path, tg):
    # Only active, verified and unexpired inputs are ever handed to the ranker.
    stamps = dict(
        db.execute(
            """
        SELECT t.id,t.stamp FROM cloud_topics t JOIN jobs j USING(source,mid)
         JOIN cloud_cache c USING(id,stamp) WHERE c.created>?
         AND (j.source,j.mid) NOT IN (SELECT source,mid FROM origin_work)
         AND (j.pending OR (SELECT requested FROM pilot)=1)
         ORDER BY j.pending DESC,c.created DESC LIMIT 4096""",
            (time.time() - TTL,),
        )
    )
    return {k: stamps[k] for k in source.valid_keys(path, db, tg, stamps)}


class Cloud:
    def __init__(self, path, tg, config):
        self.path, self.tg = Path(path), tg
        tg.reader_state.cloud = self
        self.batch = config["batch"]
        self.provider = config["key"]
        self.cipher = Fernet(config["storage"].encode("ascii"))
        self.stopping = asyncio.Event()
        self.meter = Meter(self.path, self.paused, create=False)
        self.instructions = config["instructions"]
        topic_prompt.compose(self.instructions)
        self.meter.feed_limit = budget.limit
        self.budget_retry = {}
        self.period = None
        self.transport = vision.request
        self.task = None
        self.refresh_task = None
        self.learning_task = None
        self.slots = asyncio.Semaphore(2)
        self.retry = {}

    def paused(self):
        if self.stopping.is_set() or self.path.with_name("vision.stop").exists():
            return True
        with self.meter.db() as db:
            return not db.execute(
                """SELECT 1 FROM cloud_control
                WHERE id=1 AND batch=? AND enabled=1 AND imported>0
                AND imported <= (SELECT count(*) FROM calls WHERE kind='feed')""",
                (self.batch,),
            ).fetchone()

    def unpack(self, key, stamp, blob):
        data = json.loads(self.cipher.decrypt(blob))
        if data["key"] != key or data["stamp"] != stamp:
            raise ValueError("invalid cache")
        return data

    def attach(self, db, items):
        for item in items:
            key = item["key"]
            row = db.execute(
                """SELECT stamp,data FROM cloud_topics
                JOIN cloud_cache USING(id,stamp) WHERE id=? AND created>?""",
                (key, time.time() - TTL),
            ).fetchone()
            if not row or not source.valid_keys(self.path, db, self.tg, {key: row[0]}):
                raise HTTPException(409, "Context expired")
            item["context"] = self.unpack(key, *row)
            item["context"].pop("origin", None)

    def checked(self, key, stamp):
        if self.stopping.is_set() or self.tg.state != "ready":
            return False
        with source.reading(self.path) as db:
            return bool(source.valid_keys(self.path, db, self.tg, {key: stamp}))

    def analyze(self, raw, loop, proof, *, verify_only=False):
        key, stamp = raw["key"], raw["stamp"]
        post, _, _ = vision_input.fetch(
            lambda *_: raw, "feed", {"key": key, "author": raw["author"]}, local_on_unsupported=True
        )

        def stage(db, result, reason):
            row, parent_id, parent = proof
            address = (row["source"], row["mid"])
            # The receipt is still due after a revoke, but no content survives.
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if result and parent:
                # Payment and the missing dependency must commit together. A public
                # transition during transport can precede the first cache write.
                store.remember_private_dependency(
                    db, *address, row["revision"], parent["mid"], stamp
                )
            if not db.execute(
                "SELECT 1 FROM cloud_work WHERE source=? AND mid=? AND revision=?",
                (*address, row["revision"]),
            ).fetchone():
                return
            db.row_factory = sqlite3.Row
            if source.parent_record(self.path, row, parent_id, "feed", db) != parent:
                return
            data = {
                "key": key,
                "stamp": stamp,
                "local": reason,
                "category": result["category"] if result else None,
                "uncertain": result["uncertain"] if result else True,
                "summary": result["media_summary"][:1200] if result else "",
                "parent": post.parent[:1200] if post else "",
            }
            blob = self.cipher.encrypt(json.dumps(data, ensure_ascii=False).encode())
            created = int(time.time())
            db.execute(
                "INSERT OR IGNORE INTO cloud_cache VALUES(?,?,?,?,?,?,?)",
                (key, stamp, created, blob, *address, parent["mid"] if parent else None),
            )
            if result and post.photos and data["summary"]:
                added = db.execute(
                    "INSERT OR IGNORE INTO paid_photos VALUES(?,?,?,?,?,?)",
                    (*address, row["revision"], raw["original_stamp"],
                     self.cipher.encrypt(data["summary"].encode()), created),
                )
                if added.rowcount:
                    db.executemany(
                        "INSERT OR REPLACE INTO paid_photo_parts VALUES(?,?,?)",
                        [(row["source"], part, row["mid"]) for part in row["album"]],
                    )
            if result:
                origin = provenance(result["media_summary"])
                db.execute(
                    "INSERT OR IGNORE INTO prompt_pending VALUES(?,?,?)",
                    (key, stamp, prompt_memory.encrypt(self, origin)),
                )

        def provenance(summary):
            row, parent_id, parent = proof
            return {
                "stamp": raw["original_stamp"],
                "parent_stamp": raw["parent_stamp"],
                "fingerprint": pilot.token(
                    " ".join(post.text.casefold().split()),
                    " ".join(post.parent.casefold().split()),
                    *(hashlib.sha256(photo).hexdigest() for photo in post.photos),
                ),
                "reply": parent_id,
                "parts": row["album"] + (parent["album"] if parent else []),
                "parent": topic_prompt.features(post.parent),
                "photo": topic_prompt.features(summary),
            }

        prompt = None

        async def confirm():
            if not self.checked(key, stamp):
                return False
            if prompt:
                with source.reading(self.path) as db:
                    if prompt_learning.compose(db, self, examples).version != prompt.version:
                        return False
                    if prompt.decisions:
                        live = {
                            d["id"]
                            for d in prompt_memory.decisions(db, self, only=prompt.decisions)
                        }
                        return set(prompt.decisions) <= live
            return True

        def valid():
            return asyncio.run_coroutine_threadsafe(confirm(), loop).result(timeout=8)

        if post:
            base = [VERSION, key]
            models = (PHOTO, TEXT)
            tag = self.meter.next_tag(base, models)
            if not tag:
                # Only a confirmed terminal attempt for a different input
                # can justify a new bill. Missing input history fails closed.
                with self.meter.db() as db:
                    request = self.meter.confirmed_request(db, key, allow_refusal=True)
                    if not request:
                        return
                    known = db.execute(
                        """SELECT 1 FROM cloud_attempts a JOIN calls c ON c.id=a.request
                          WHERE a.id=? AND a.request=? AND a.stamp<>?
                          AND c.state IN ('ok','refusal') AND c.cost IS NOT NULL
                          AND NOT EXISTS(SELECT 1 FROM cloud_attempts b JOIN calls d ON d.id=b.request
                              WHERE b.id=a.id AND ((b.stamp=? AND d.state NOT IN ('cancelled','http_429')) OR d.state NOT IN ('ok','refusal','cancelled','http_429')))
                          """,
                        (key, request, stamp, stamp),
                    ).fetchone()
                if not known:
                    return
                tag = self.meter.next_tag([*base, "changed", stamp], models)
            if not tag:
                return
            with source.reading(self.path) as db:
                row, _, parent = proof
                examples = prompt_memory.similar(
                    db, self, post, (row["source"], row["mid"]), parent["mid"] if parent else None
                )
                prompt = prompt_learning.compose(db, self, examples)
            try:
                if verify_only:
                    if not valid():
                        raise Paused("revoked")
                    with self.meter.db() as db:
                        check_input(db, key, input_digest(vision.payload(TEXT, post)))
                    raise Paused("budget")
                self.meter.analyze(
                    "feed",
                    tag,
                    PHOTO if post.photos else TEXT,
                    post,
                    self.provider,
                    transport=self.transport,
                    valid=valid,
                    stage=stage,
                    identity=(key, stamp),
                    prompt=prompt,
                )
                return
            except PaidInput as exc:
                return exc.stamp, provenance("")
            except Paused as exc:
                if str(exc) in ("legacy_input", "input_limit"):
                    log.warning("Cloud queue reconciled (%s)", str(exc))
                    return None, None
                raise
            except vision.Invalid as exc:
                if str(exc) == "refusal":
                    return
                if str(exc) not in {"length", "dimensions", "bytes"}:
                    raise
        if valid():
            with self.meter.db() as db:
                stage(db, None, "unsupported")
                db.commit()

    def reuse_input(self, db, key, stamp, previous, origin, address):
        """Reuse only a still-live result. A removed result stays removed."""
        proof = self.tg.reader_state.vision_proofs[key]
        row, _, parent = proof[3:]
        if row.get("expected_stamp") or db.execute(
            "SELECT 1 FROM private_context WHERE source=? AND mid=?", address
        ).fetchone():
            return
        old = db.execute(
            """SELECT c.data,c.created,c.parent FROM cloud_cache c
               WHERE c.id=? AND c.stamp=? AND c.created>? AND c.source=? AND c.mid=?""",
            (key, previous, time.time() - TTL, *address),
        ).fetchone()
        parent_id = parent["mid"] if parent else None
        if row["private"]:
            if self.tg.reader_state.chats[int(row["source"])].get("visibility") != "private":
                return
            if not db.execute(
                """SELECT 1 FROM private_posts WHERE source=? AND mid=?
                   AND NOT suspended AND NOT retired""", address,
            ).fetchone():
                return
            # A refusal has no reusable answer. With fresh access it can
            # finish locally even if its empty cache was removed.
            if old and old["parent"] != parent_id:
                return
            if previous and not old and not db.execute(
                """SELECT 1 FROM cloud_attempts a JOIN calls c ON c.id=a.request
                   WHERE a.id=? AND a.stamp=? AND c.kind='feed'
                   AND c.state='refusal' AND c.cost>=0""", (key, previous),
            ).fetchone():
                return
        if old and old["parent"] == parent_id:
            data = self.unpack(key, previous, old["data"])
            data["stamp"] = stamp
            created = old["created"]
            if origin and data["category"]:
                origin["photo"] = topic_prompt.features(data["summary"])
                db.execute(
                    "INSERT OR IGNORE INTO prompt_pending VALUES(?,?,?)",
                    (key, stamp, prompt_memory.encrypt(self, origin)),
                )
        else:
            # The receipt is proof of payment, not permission to reconstruct its
            # deleted result. Give Qwen the existing local-only contract.
            data = {
                "key": key, "stamp": stamp, "local": "unsupported", "category": None,
                "uncertain": True, "summary": "", "parent": "",
            }
            created = int(time.time())
        encrypted = self.cipher.encrypt(json.dumps(data, ensure_ascii=False).encode())
        db.execute(
            "INSERT OR IGNORE INTO cloud_cache VALUES(?,?,?,?,?,?,?)",
            (key, stamp, created, encrypted, *address, parent_id),
        )

    async def process(self, key, address, *, metadata_only=False):
        reader = self.tg.reader_state

        async def read(stamp=None, *, can_bill=True, inspect_only=False, verify_text=False):
            async with asyncio.timeout(25):
                return await source.material(
                    self.path,
                    reader,
                    source.Pick(scope="feed", key=key, stamp=stamp),
                    address,
                    can_bill=can_bill,
                    local_proof=True,
                    metadata_only=metadata_only,
                    inspect_only=inspect_only,
                    verify_text=verify_text,
                )

        with source.reading(self.path) as db:
            selected = db.execute(
                "SELECT stamp,revision FROM origin_work JOIN posts USING(source,mid) "
                "WHERE source=? AND mid=?", address
            ).fetchone()
        if selected:
            with store.transaction(self.path) as db:
                if db.execute(
                    "SELECT 1 FROM cloud_work WHERE (source,mid,revision,stamp)=(?,?,?,?)",
                    (*address, selected["revision"], selected["stamp"]),
                ).fetchone() and store.paid_original(
                    db, *address, selected["revision"], selected["stamp"]
                ):
                    db.execute("DELETE FROM jobs WHERE source=? AND mid=?", address)
                    store._refresh(db)
                    db.execute("UPDATE pilot SET requested=1")
                    return True
        if metadata_only:
            await read(can_bill=False)
            log.warning("Cloud job deferred (paid_without_context)")
            return False

        with source.reading(self.path) as db:
            old = db.execute(
                """SELECT stamp FROM cloud_topics JOIN cloud_cache USING(id,stamp)
                   WHERE id=? AND created>?""", (key, time.time() - TTL),
            ).fetchone()
            history = db.execute(
                """SELECT 1 FROM cloud_cache WHERE id=? UNION ALL
                   SELECT 1 FROM cloud_attempts WHERE id=? LIMIT 1""", (key, key)
            ).fetchone()
            can_bill = budget.status(db)["remaining"] > 0
        if old and self.checked(key, old[0]):
            return True
        # Read one current snapshot, then address the exact cache/receipt by
        # key and stamp. Historical stamps must never cause a history crawl.
        raw = await read(can_bill=can_bill, inspect_only=bool(history))
        stamp = raw["stamp"]
        cached = None
        reused = None
        if history:
            with source.reading(self.path) as db:
                cached = db.execute(
                    "SELECT 1 FROM cloud_cache WHERE id=? AND stamp=? AND created>?",
                    (key, stamp, time.time() - TTL),
                ).fetchone()
                paid = db.execute(
                    """SELECT c.state,c.cost FROM cloud_attempts a JOIN calls c ON c.id=a.request
                       WHERE a.id=? AND a.stamp=? AND NOT
                       (c.state IN ('cancelled','http_429') AND c.cost IS 0)""",
                    (key, stamp),
                ).fetchone()
                if paid:
                    paid_inputs(db, key)
                    if not self.meter.confirmed_request(db, key, allow_refusal=True):
                        raise Paused("uncertain_input")
            if cached or paid:
                await read(stamp)
            if paid and not cached:
                reused = (stamp, None)
        if not cached and not reused:
            if history:
                raw = await read(can_bill=can_bill, verify_text=not can_bill)
                source.require(raw["stamp"] == stamp, "changed")
            await read(stamp)
            if self.stopping.is_set():
                return False
            proof = reader.vision_proofs[key]
            if proof[1] != stamp:
                return False
            async with self.slots:
                reused = await asyncio.to_thread(
                    self.analyze, raw, asyncio.get_running_loop(), proof[3:],
                    verify_only=not can_bill,
                )
            if self.stopping.is_set():
                return False
            await read(stamp)
        with store.transaction(self.path) as db:
            if source.valid_rows(self.path, db, self.tg, {key: stamp}).get(key) != address:
                return False
            if reused:
                previous, origin = reused
                if previous and store.retire_private(db, *address, key, previous):
                    log.warning("Cloud queue reconciled (private_context_removed)")
                    return True
                self.reuse_input(db, key, stamp, previous, origin, address)
            row = db.execute(
                "SELECT data FROM cloud_cache WHERE id=? AND stamp=? AND created>?",
                (key, stamp, time.time() - TTL),
            ).fetchone()
            if not row:
                return False
            data = self.unpack(key, stamp, row[0])
            selected = db.execute(
                "SELECT stamp,revision FROM cloud_work WHERE source=? AND mid=?", address
            ).fetchone()
            if selected and selected["stamp"]:
                # A liked original is evidence for the profile, never a feed card.
                # Keep only the encrypted description after retiring the paid job.
                if data["summary"]:
                    store.paid_original(db, *address, selected["revision"], selected["stamp"])
                    store._refresh(db)
                    db.execute("UPDATE pilot SET requested=1")
                db.execute("DELETE FROM jobs WHERE source=? AND mid=?", address)
                return True
            if not old or old[0] != stamp:
                if old:
                    prompt_memory.preserve_origin(db, self, address, key, old[0])
                # Keep only actual paid results and the current verified alias.
                db.execute(
                    """DELETE FROM cloud_cache WHERE id=? AND stamp<>?
                       AND NOT EXISTS(SELECT 1 FROM cloud_attempts a
                                      WHERE a.id=cloud_cache.id AND a.stamp=cloud_cache.stamp)""",
                    (key, stamp),
                )
                db.execute(
                    """INSERT OR REPLACE INTO cloud_topics SELECT source,mid,revision,?,?,?
                    FROM posts WHERE source=? AND mid=?""",
                    (key, stamp, data["category"], *address),
                )
                db.execute("UPDATE cloud_control SET changes=changes+1")
                prompt_memory.publish(
                    db, self, address, key, stamp, data, receipt_stamp=reused[0] if reused else stamp
                )
        return True

    def finish_refresh(self):
        if not self.refresh_task or not self.refresh_task.done():
            return
        task, self.refresh_task = self.refresh_task, None
        exc = task.exception()
        if isinstance(exc, TelegramError):
            raise exc
        if exc:
            log.warning("Prompt refresh deferred (%s)", type(exc).__name__)

    async def wave(self, *, improve=False):
        self.finish_refresh()
        with store.transaction(self.path) as db:
            db.execute("DELETE FROM cloud_cache WHERE created<=?", (time.time() - TTL,))
            store.expire_photos(db)
            prompt_memory.expire(db)
            retired = store.retire_imported(db)
        if retired:
            log.warning("Cloud queue reconciled (imported_score, count=%d)", retired)
        if self.paused() or self.tg.state != "ready":
            return 15
        if not self.refresh_task:
            self.refresh_task = asyncio.create_task(prompt_memory.refresh(self))
        now = time.monotonic()
        self.retry = {k: v for k, v in self.retry.items() if v > now}
        with source.reading(self.path) as db:
            period = budget.period(db)
            if period != self.period:
                self.period = period
                self.budget_retry.clear()
            self.budget_retry = {k: v for k, v in self.budget_retry.items() if v > now}
            jobs = source.candidates(db, "feed", self.tg.reader_state)
            requested = pilot.config(db)["requested"]
            # Explicitly defer expired paid results. Neither an expired context
            # nor an old receipt is a reason to buy the same input twice.
            paid = {
                row[0]
                for row in db.execute(
                    """SELECT id FROM calls WHERE kind='feed' AND
                   (coalesce(cost,-1)<>0 OR state NOT IN ('http_429','cancelled'))"""
                )
            }
            cached = {row[0] for row in db.execute("SELECT DISTINCT id FROM cloud_cache")}
            # Check changed originals without downloading their images again.
            recheck = {
                r[0]
                for r in db.execute("""
                SELECT DISTINCT a.id FROM cloud_attempts a JOIN calls c ON a.request=c.id
                WHERE c.state IN ('ok','refusal')""")
            }
            ready = set(
                source.valid_keys(
                    self.path,
                    db,
                    self.tg,
                    dict(
                        db.execute(
                            "SELECT id,stamp FROM cloud_topics JOIN cloud_cache USING(id,stamp)"
                        )
                    ),
                )
            )
            work = []
            for key, row in jobs.items():
                if not (row["pending"] or requested):
                    continue
                if key in self.retry or key in self.budget_retry or key in ready:
                    continue
                metadata_only = (
                    key not in cached
                    and key not in recheck
                    and bool(paid.intersection(self.meter.feed_ids(key)))
                )
                if metadata_only and row["score"] is not None:
                    continue
                work.append((key, (row["source"], row["mid"]), metadata_only))
        # Revalidate existing results before scheduling another paid call.
        work.sort(key=lambda job: (not jobs[job[0]]["expected_stamp"], job[0] not in cached))
        # Bound memory use during image decoding. No writer lock across network I/O.
        advanced = False
        for i in range(0, min(len(work), 32), 2):
            self.finish_refresh()
            if self.paused():
                break
            pair = work[i : i + 2]
            outcomes = await asyncio.gather(
                *(
                    self.process(key, address, metadata_only=metadata_only)
                    for key, address, metadata_only in pair
                ),
                return_exceptions=True,
            )
            backoff = False
            systemic = None
            for (key, _, _), result in zip(pair, outcomes, strict=True):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, TelegramError) and result.code in (401, 429):
                    systemic = result
                    continue
                if result is True:
                    continue
                if isinstance(result, source.RevisionAdvanced):
                    advanced = True
                    log.warning(
                        "Cloud queue reconciled (%s)",
                        "new_local_revision" if result.local else "new_revision",
                    )
                    continue
                if isinstance(result, Paused) and str(result) == "budget":
                    self.budget_retry[key] = time.monotonic() + 180
                    continue
                self.retry[key] = time.monotonic() + 180
                if isinstance(result, Exception):
                    reason = type(result).__name__
                    if isinstance(result, source.Unavailable):
                        reason = result.reason
                    elif isinstance(result, Paused) and str(result) in {
                        "uncertain_input",
                    }:
                        reason = str(result)
                    log.warning("Cloud job deferred (%s)", reason)
                    if (
                        (isinstance(result, Paused) and str(result) in {"rate_check", "paused"})
                        or (isinstance(result, OSError) and not isinstance(result, TimeoutError))
                        or (isinstance(result, vision.Invalid) and str(result).startswith("http_"))
                    ):
                        backoff = True
            if systemic:
                raise systemic
            if backoff:
                return 60
        if improve and not work and (not self.learning_task or self.learning_task.done()):
            self.learning_task = asyncio.create_task(self.improve())
        return 1 if advanced or len(work) > 32 else 20

    async def improve(self):
        try:
            async with self.slots:
                await asyncio.to_thread(prompt_learning.step, self)
        except (Paused, vision.Invalid, OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            log.warning("Prompt improvement deferred (%s)", type(exc).__name__)

    async def run(self):
        try:
            while not self.stopping.is_set():
                try:
                    delay = await self.wave(improve=True)
                except TelegramError as exc:
                    log.warning("Cloud queue deferred (Telegram %d)", exc.code)
                    delay = 60
                except (
                    sqlite3.Error,
                    OSError,
                    ValueError,
                    KeyError,
                    RuntimeError,
                    HTTPException,
                ) as exc:
                    log.warning("Cloud queue deferred (%s)", type(exc).__name__)
                    delay = 30
                try:
                    await asyncio.wait_for(self.stopping.wait(), delay)
                except TimeoutError:
                    pass
        finally:
            if self.refresh_task:
                self.refresh_task.cancel()
                await asyncio.gather(self.refresh_task, return_exceptions=True)
            if self.learning_task:
                await asyncio.gather(self.learning_task, return_exceptions=True)


def register(app, path, tg):
    budget.register(app, path)
    config = os.getenv("NEWS_HUB_VISION_FILE")
    cloud = Cloud(path, tg, json.loads(Path(config).read_bytes())) if config and tg else None
    app.state.cloud = cloud

    @app.post("/worker/v2/cloud/receipts")
    async def receipts(ack: Ack):
        with store.transaction(path) as db:
            if not enabled(db):
                raise HTTPException(409)
            db.executemany(
                """UPDATE calls SET sent=1 WHERE id=? AND kind='feed'
                 AND state NOT IN ('pending','cancelled')""",
                ((k,) for k in ack.ids),
            )
            return {"receipts": pending_receipts(db)}

    return cloud

"""Private UI and desktop endpoints. All Telegram lookups stay on the VPS."""

import asyncio
import json
import secrets
import time
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import pilot, store
from .reader import eligible
from .telegram import TelegramError

Mode = Literal["all", "selected", "missed", "review", "saved"]
Category = Literal["all", "politics", "economy", "tech", "other"]


class Version(BaseModel):
    version: int


class Snapshot(Version):
    known: list[str] = Field(max_length=50000)
    offset: int = Field(ge=0)


class Score(BaseModel):
    lease: str = Field(min_length=16, max_length=128)
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    category: Literal["politics", "economy", "tech", "other"]
    model: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,60}$")
    event: str = Field(pattern="^[0-9a-f]{64}$")


class Run(Version):
    run: str


class Scores(Run):
    items: list[Score] = Field(max_length=64)


class Report(Run):
    model: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,60}$")
    samples: int = Field(ge=0)
    elapsed: float = Field(ge=0, allow_inf_nan=False)
    peak: int = Field(ge=0)


class Pulse(BaseModel):
    state: Literal["idle", "running", "deferred", "failed"] = "idle"


class Timing(BaseModel):
    mode: Literal["all", "selected", "missed", "review", "telegram", "saved"]
    seconds: int = Field(ge=1, le=60)


def verify(db, item):
    if pilot.config(db)["version"] != item.version:
        raise HTTPException(409, "Оценки изменились")
    if isinstance(item, Run):
        now = int(time.time())
        if not db.execute(
            "UPDATE running SET expires=? WHERE run=? AND expires>?", (now + 600, item.run, now)
        ).rowcount:
            raise HTTPException(409, "Расчёт истёк")
        db.execute("UPDATE pilot SET heartbeat=?", (now,))


def release(db):
    db.execute("DELETE FROM running")
    db.execute("DELETE FROM workset")
    db.execute("DELETE FROM staging")


def register(app, path, tg):
    def checked():
        if not tg:
            return None
        r = tg.reader_state
        return json.dumps(
            [
                str(c)
                for c in r.active & r.checked
                if c in r.chats and r.chats[c]["channel"] and not r.chats[c].get("protected")
            ]
        )

    @app.get("/api/pilot")
    def stats():
        with store.transaction(path) as db:
            return dict(pilot.stats(db), **store.status(db))

    @app.post("/api/pilot/run")
    def run():
        with store.transaction(path) as db:
            db.execute("UPDATE pilot SET requested=1")
        return {"ok": True}

    @app.post("/api/pilot/bookmark")
    def bookmark(source: str, mid: int, save: bool):
        with store.transaction(path) as db:
            if not save:
                db.execute("DELETE FROM bookmarks WHERE source=? AND mid=?", (source, mid))
            elif not db.execute(
                """INSERT OR REPLACE INTO bookmarks
                SELECT x.source,x.mid,x.published,x.category FROM (
                  SELECT source,mid,published,category FROM audit WHERE source=? AND mid=?
                  UNION ALL SELECT source,mid,published,coalesce(category,'other') FROM posts
                  LEFT JOIN predictions USING(source,mid,revision) WHERE source=? AND mid=?
                ) x JOIN sources s ON s.id=x.source AND s.active LIMIT 1""",
                (source, mid, source, mid),
            ).rowcount:
                raise HTTPException(404)
        return {"saved": save}

    @app.post("/api/pilot/time")
    def timing(item: Timing):
        with store.transaction(path) as db:
            db.execute(
                """INSERT INTO activity VALUES(date('now'),?,?)
             ON CONFLICT(day,mode) DO UPDATE SET seconds=seconds+excluded.seconds""",
                (item.mode, item.seconds),
            )
        return {"ok": True}

    @app.post("/api/pilot/threshold")
    def threshold(value: float):
        if not 0.05 <= value <= 0.95:
            raise HTTPException(422)
        with store.transaction(path) as db:
            db.execute("UPDATE pilot SET threshold=?", (value,))
        return {"ok": True}

    @app.post("/api/pilot/split")
    def split(event: str, undo: bool = False):
        with store.transaction(path) as db:
            if undo:
                db.execute("DELETE FROM separated WHERE event=?", (event,))
            else:
                if not db.execute("SELECT 1 FROM predictions WHERE event=?", (event,)).fetchone():
                    raise HTTPException(404)
                db.execute(
                    "INSERT OR REPLACE INTO separated VALUES(?,?)", (event, int(time.time()))
                )
        return {"ok": True}

    @app.post("/worker/v2/pulse")
    def pulse(item: Pulse):
        with store.transaction(path) as db:
            now = int(time.time())
            db.execute(
                """UPDATE pilot SET heartbeat=?,state=CASE WHEN ?='idle' AND state IN
                ('ready','failed','deferred') THEN state ELSE ? END""",
                (now, item.state, item.state),
            )
            return dict(
                pilot.config(db),
                **store.status(db),
                ratings=db.execute("SELECT count(*) FROM ratings").fetchone()[0],
            )

    @app.post("/worker/v2/examples")
    async def examples(item: Snapshot):
        with store.transaction(path) as db:
            verify(db, item)
            if not tg:
                rows = db.execute("""SELECT p.*,r.label,t.media FROM ratings r JOIN posts p
                    USING(source,mid,revision) LEFT JOIN tags t USING(source,mid)""").fetchall()
                meta = {pilot.identity(r)["key"]: r for r in rows}
                return {
                    "labels": {k: r["label"] for k, r in meta.items()},
                    "texts": {k: r["body"] for k, r in meta.items()},
                    "next": None,
                    "meta": {k: pilot.identity(r) for k, r in meta.items()},
                }
        snap = await tg.reader_state.examples(set(item.known), offset=item.offset, semantic=True)
        with store.transaction(path) as db:
            verify(db, item)
        return snap

    @app.post("/worker/v2/begin")
    async def begin(item: Version):
        with store.transaction(path) as db:
            verify(db, item)
            now = int(time.time())
            if db.execute("SELECT 1 FROM running WHERE expires>?", (now,)).fetchone():
                raise HTTPException(409, "Расчёт уже идёт")
            release(db)
            run = secrets.token_hex(16)
            db.execute("INSERT INTO running VALUES(?,?)", (run, now + 600))
            valid = checked()
            db.execute(
                """INSERT INTO workset SELECT source,mid FROM jobs
                WHERE ? IS NULL OR source IN (SELECT value FROM json_each(?))""",
                (valid, valid),
            )
            # Rebuild event anchors in chronological order, reusing local vectors.
            db.execute(
                "UPDATE jobs SET pending=1,lease=NULL,expires=NULL WHERE (source,mid) IN (SELECT * FROM workset)"
            )
            return {"keys": pilot.manifest(db), "run": run}

    @app.post("/worker/v2/abort")
    def abort(item: Run):
        with store.transaction(path) as db:
            verify(db, item)
            release(db)
        return {"ok": True}

    @app.post("/worker/v2/claim")
    async def claim(item: Run):
        with store.transaction(path) as db:
            verify(db, item)
            return store.claim(db, verified=checked(), semantic=True, frozen=True)

    @app.post("/worker/v2/results")
    def complete(batch: Scores):
        with store.transaction(path) as db:
            verify(db, batch)
            return {"accepted": sum(pilot.stage(db, r, batch.version) for r in batch.items)}

    @app.post("/worker/v2/publish")
    def publish(item: Report):
        with store.transaction(path) as db:
            verify(db, item)
            if db.execute(
                "SELECT * FROM workset EXCEPT SELECT source,mid FROM staging LIMIT 1"
            ).fetchone():
                raise HTTPException(409, "Пакет неполный")
            if not pilot.publish(db, **item.model_dump(exclude={"run"})):
                raise HTTPException(409)
            release(db)
            return store.status(db)

    @app.get("/api/timeline")
    async def timeline(
        mode: Mode = "all", category: Category = "all", cursor: str = "", prefetch: bool = False
    ):
        try:
            stamp, source, mid = json.loads(cursor) if cursor else (-1, "", -1)
            if not isinstance(source, str) or len(source) > 80:
                raise ValueError()
            after = (int(stamp), source, int(mid))
            if any(abs(x) >= 2**63 for x in (after[0], after[2])):
                raise ValueError()
        except (ValueError, TypeError, OverflowError):
            raise HTTPException(422, "Некорректная позиция") from None
        with store.transaction(path) as db:
            rows, more = pilot.page(db, mode, category, after, verified=checked())
            if not tg:
                for r in rows:
                    stored = db.execute(
                        "SELECT body FROM posts WHERE source=? AND mid=?",
                        (r["source"], int(r["mid"])),
                    ).fetchone()
                    r["body"] = stored[0] if stored else ""
        slots = asyncio.Semaphore(5)

        async def resolve(row):
            if not tg:
                return dict(row, name=row["source"])
            reader = tg.reader_state
            cid = int(row["source"])
            mid = int(row["mid"])
            try:
                async with slots:
                    msg = await reader.message(cid, mid)
                    parts = await reader.parts(msg)
            except TelegramError as exc:
                if prefetch or exc.code not in (403, 404):
                    raise
                with store.transaction(path) as db:
                    db.execute(
                        "DELETE FROM posts WHERE source=? AND mid=? AND revision=? AND seen=0",
                        (str(cid), mid, row["revision"]),
                    )
                return None
            chat = reader.chats.get(cid)
            if not chat or chat.get("protected") or not all(eligible(p) for p in parts):
                return None
            if parts[-1]["id"] != mid:
                if prefetch:
                    raise HTTPException(409, "Обнови ленту")
                reader.due[cid] = 0
                return None
            if (
                mode == "review"
                and max(p.get("edit_date") or p["date"] for p in parts) != row["revision"]
            ):
                return None
            return dict(reader.bundle(parts), name=chat["name"], avatar=chat.get("avatar"))

        tasks = [asyncio.create_task(resolve(r)) for r in rows]
        try:
            messages = await asyncio.gather(*tasks)
        finally:
            # Don't leave background lookups competing with a foreground retry.
            pending = [t for t in tasks if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        output = []
        with store.transaction(path) as db:
            current = pilot.config(db)
            valid = set(json.loads(checked())) if tg else None
            for row, msg in zip(rows, messages, strict=True):
                if not msg or (valid is not None and row["source"] not in valid):
                    continue
                saved = db.execute(
                    "SELECT 1 FROM bookmarks WHERE source=? AND mid=?", (row["source"], row["mid"])
                ).fetchone()
                msg.update(savedPost=bool(saved))
                if mode == "saved":
                    if saved:
                        output.append(dict(msg, story=row["story"], category=row["category"]))
                    continue
                if mode == "review":
                    if not db.execute(
                        """SELECT 1 FROM audit a LEFT JOIN ratings USING(source,mid,revision)
                       JOIN sources s ON s.id=a.source WHERE a.source=? AND a.mid=? AND a.revision=?
                       AND s.active AND label IS NULL""",
                        (row["source"], row["mid"], row["revision"]),
                    ).fetchone():
                        continue
                    output.append(
                        {
                            **{k: v for k, v in msg.items() if k not in ("score", "model")},
                            "story": row["story"],
                            "category": row["category"],
                        }
                    )
                    continue
                live = db.execute(
                    """SELECT j.score FROM jobs j JOIN posts p USING(source,mid)
                    JOIN sources s ON s.id=p.source WHERE source=? AND mid=? AND revision=?
                    AND s.active AND NOT p.seen AND p.mid>s.read_until""",
                    (row["source"], row["mid"], row["revision"]),
                ).fetchone()
                if not live or live[0] != row["score"]:
                    continue
                msg.update(story=row["story"], category=row["category"])
                msg.update(score=row["score"], model=row["model"])
                output.append(msg)
            status = store.status(db)
            return {
                "items": output,
                "next": more,
                "threshold": current["threshold"],
                "sources": status["sources"],
                "queued": status["queued"],
            }

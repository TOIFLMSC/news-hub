"""Private UI and desktop endpoints. All Telegram lookups stay on the VPS."""

import asyncio
import json
import secrets
import sqlite3
import time
from contextlib import closing
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import (
    albums,
    cloud,
    experiment,
    feed_pilot,
    feed_state,
    handoff,
    pilot,
    prompt_memory,
    store,
)
from .channel_access import can_analyze, can_process, track_private
from .interactions import message_stamp
from .rank_guard import RankGuard
from .reader import combined, original
from .reply_series import Series, editable_series, filter_quote
from .telegram import TelegramError
from .vision_source import valid_keys, valid_rows

Mode = Literal["all", "selected", "missed", "review", "saved"]
Category = Literal["all", "pending", pilot.Topic]


class Original(BaseModel):
    source: str = Field(min_length=1, max_length=80)
    mid: int = Field(gt=0, lt=2**63)
    revision: int = Field(ge=0, lt=2**63)
    stamp: str | None = Field(default=None, max_length=64)


class Correction(Original):
    category: pilot.Topic | None
    expected: pilot.Topic | None = None
    restoreBroad: bool = False
    expectedBroad: bool | None = None


class Change(BaseModel):
    items: list[Correction] = Field(min_length=1, max_length=32)
    series: Literal["all", "selected"] | None = None
    topicSchema: Literal[1, 2] = 1


class Version(BaseModel):
    version: int


class Begin(Version):
    generation: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    # Omitted for legacy local installations. An explicit empty map admits no jobs.
    prepared: dict[str, str] = Field(default_factory=dict, max_length=4096)


def binding(stamps):
    return pilot.token(json.dumps(stamps, sort_keys=True))


class Snapshot(Version):
    ads: bool = False
    topics: bool = False
    known: list[str] = Field(max_length=50000)
    offset: int = Field(ge=0)


class Score(BaseModel):
    shadow: dict | None = Field(default=None, max_length=48)
    ad: bool | None = None
    lease: str = Field(min_length=16, max_length=128)
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    category: pilot.Topic
    model: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,60}$")
    event: str = Field(pattern="^[0-9a-f]{64}$")


class Run(Version):
    run: str


class Scores(Run):
    items: list[Score] = Field(max_length=64)


class Report(Run):
    contexts: dict[str, str] = Field(default_factory=dict, max_length=4096)
    model: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,60}$")
    samples: int = Field(ge=0)
    elapsed: float = Field(ge=0, allow_inf_nan=False)
    peak: int = Field(ge=0)


class Pulse(BaseModel):
    state: Literal["idle", "running", "deferred", "failed"] = "idle"


class Reference(BaseModel):
    source: str = Field(min_length=1, max_length=80)
    mid: int = Field(gt=0, lt=2**63)
    revision: int = Field(ge=0, lt=2**63)


class Timing(BaseModel):
    task: Literal["check","window","full","help"] | None = None
    device: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    references: list[Reference] = Field(default_factory=list, max_length=20)
    trial: str | None = Field(default=None, max_length=64)
    mode: Literal["all", "selected", "missed", "review", "telegram", "saved"]
    seconds: int = Field(ge=1, le=60)


def verify(db, item, guard):
    version = guard.version(item) if guard else item.version
    if pilot.config(db)["version"] != version:
        raise HTTPException(409, "Оценки изменились")
    if isinstance(item, Run):
        now = int(time.time())
        if not db.execute(
            "UPDATE running SET expires=? WHERE run=? AND expires>?", (now + 600, item.run, now)
        ).rowcount:
            raise HTTPException(409, "Расчёт истёк")
        db.execute("UPDATE pilot SET heartbeat=?", (now,))
    return version


def release(db):
    db.execute("DELETE FROM running")
    db.execute("DELETE FROM workset")
    db.execute("DELETE FROM staging")


def availability(db, verified):
    # Opening a post or acknowledging it should not invalidate every reader.
    run, intake, threshold, total = db.execute(
        """SELECT coalesce((SELECT max(id) FROM runs),0),
        coalesce((SELECT sum(received) FROM intake),0),threshold,
        (SELECT count(*) FROM sources WHERE active) FROM pilot"""
    ).fetchone()
    changes = db.execute("SELECT changes FROM cloud_control").fetchone()
    ids = sorted(json.loads(verified)) if verified is not None else []
    return {
        "signal": pilot.token(run, intake, threshold, total, changes[0] if changes else 0, *ids)[
            :24
        ],
        "warming": verified is not None and len(ids) < total,
        "sources": total,
    }


def recover_interrupted(path):
    # This service has a single writer process. Only discard unpublished work
    # from its previous incarnation. Keep the last published scores available.
    with store.transaction(path) as db:
        db.execute("""UPDATE calls SET state='unknown' WHERE kind='feed' AND state='pending'""")
        if db.execute("SELECT 1 FROM running").fetchone():
            db.execute("UPDATE pilot SET requested=1,state='waiting'")
            db.execute("""UPDATE jobs SET pending=1,lease=NULL,expires=NULL
                           WHERE (source,mid) IN (SELECT source,mid FROM workset)""")
            release(db)


def register(app, path, tg):
    series_store = Series()
    generation = secrets.token_hex(16)
    guard = RankGuard(tg.reader_state) if tg else None

    def rank_paused(db):
        return bool(guard and guard.paused(db))

    def warming(db):
        if not tg:
            return False
        if tg.state != "ready":
            return True
        valid = set(json.loads(checked()))
        complete = {str(cid) for cid in tg.reader_state.completed_scans}
        return any(
            s[0] not in valid or s[0] not in complete
            for s in db.execute("SELECT id FROM sources WHERE active AND NOT excluded")
        )

    def checked():
        if not tg:
            return None
        r = tg.reader_state
        return json.dumps(
            [
                str(c)
                for c in r.active & r.checked
                if can_analyze(r, c)
            ]
        )

    def feed_snapshot(db, verified):
        snapshot = availability(db, verified)
        if tg:
            reader = tg.reader_state
            sources = sorted(json.loads(verified))
            through = {
                source: str(boundary)
                for source, boundary in db.execute(
                    f"""SELECT s.id,{pilot.FEED_BOUNDARY} FROM sources s
                    WHERE s.active AND s.read_until IS NOT NULL AND s.id IN (
                        SELECT value FROM json_each(?)) ORDER BY s.id""",
                    (verified,),
                )
            }
            snapshot["access"] = {
                "epoch": reader.feed_epoch,
                "sources": sources,
                "through": through,
                "removed": sorted(
                    source + "/" + mid for source, mid in reader.feed_removed if source in sources
                ),
            }
            snapshot["signal"] = pilot.token(
                snapshot["signal"], reader.feed_epoch, len(reader.feed_removed),
                reader.feed_revision(), through,
            )[:24]
        return snapshot

    def health_report(db):
        from . import source_health

        return {
            "sourceHealth": source_health.summary(db, tg.reader_state if tg else None),
            "rankPaused": rank_paused(db),
        }

    @app.get("/api/settings/source-health")
    async def source_status():
        with store.transaction(path) as db:
            return dict(health_report(db), samples=pilot.config(db)["samples"])

    @app.get("/api/pilot")
    def stats():
        with store.transaction(path) as db:
            return dict(pilot.stats(db), **store.status(db), **health_report(db))

    @app.post("/api/pilot/run")
    def run():
        with store.transaction(path) as db:
            db.execute("UPDATE pilot SET requested=1")
        return {"ok": True}

    async def check_originals(items, retry=True):
        verified = {}
        if tg:
            # An edit can arrive after the card has been read and its job retired.
            reader = tg.reader_state
            allowed = set(json.loads(checked()))
            versions = {}
            for item in items:
                if item.source not in allowed:
                    raise HTTPException(409, "Канал недоступен или ещё синхронизируется.")
                cid = int(item.source)
                versions.setdefault(cid, reader.content_versions.get(cid, 0))
                try:
                    message = await reader.message(cid, item.mid)
                    parts = await reader.parts(message)
                except TelegramError as exc:
                    if exc.code in (401, 429):
                        raise
                    raise HTTPException(
                        409 if exc.channel_private or exc.code in (403, 404) else 503,
                        "Оригинал недоступен в Telegram.",
                    ) from None
                if (
                    not parts
                    or parts[-1]["id"] != item.mid
                    or not all(can_process(reader, p) and str(p["chat_id"]) == item.source for p in parts)
                    or item.source not in json.loads(checked())
                ):
                    raise HTTPException(409, "Проверь доступ к публикации и состав альбома.")
                revision = max(p.get("edit_date") or p["date"] for p in parts)
                stamp = message_stamp(parts)
                if revision != item.revision or item.stamp not in (None, stamp):
                    raise HTTPException(
                        409,
                        {
                            "reason": "edited",
                            "source": item.source,
                            "mid": str(item.mid),
                            "revision": revision,
                            "stamp": stamp,
                            "preview": combined(parts)[:240],
                        },
                    )
                verified[item.source, item.mid] = parts
            # An update to an earlier original may arrive while awaiting another channel.
            if any(reader.content_versions.get(c, 0) != v for c, v in versions.items()):
                if retry:
                    return await check_originals(items, retry=False)
                raise HTTPException(409, "Канал обновляется. Повтори выбор.")
        return checked(), verified

    @app.post("/api/pilot/not-ad")
    async def not_ad(item: Original):
        valid, _ = await check_originals([item])
        key = (item.source, item.mid, item.revision)
        with store.transaction(path) as db:
            if not db.execute(
                """SELECT 1 FROM posts JOIN sources ON id=source
                 WHERE (source,mid,revision)=(?,?,?) AND active
                 AND (? IS NULL OR source IN (SELECT value FROM json_each(?)))""",
                (*key, valid, valid),
            ).fetchone():
                raise HTTPException(409)
            if db.execute("DELETE FROM ad_flags WHERE source=? AND mid=?", key[:2]).rowcount:
                db.execute("INSERT OR REPLACE INTO ad_exceptions VALUES(?,?,?)", key)
                store._refresh(db)
            elif not db.execute(
                "SELECT 1 FROM ad_exceptions WHERE (source,mid,revision)=(?,?,?)", key
            ).fetchone():
                raise HTTPException(409)
        return {"ok": True}

    @app.post("/api/pilot/topic")
    async def topic(change: Change):
        if len({(item.source, item.mid) for item in change.items}) != len(change.items):
            raise HTTPException(409, "Публикация повторяется.")
        if change.series:
            if (
                not tg
                or len(change.items) < 2
                or len({item.source for item in change.items}) != 1
                or any(
                    not item.stamp or "expected" not in item.model_fields_set
                    for item in change.items
                )
            ):
                raise HTTPException(409, "Состав серии изменился. Обнови ленту.")
        elif len(change.items) > 8:
            raise HTTPException(422)
        valid, verified = await check_originals(change.items)
        changed = []
        with store.transaction(path) as db:
            previous = prompt_memory.previous(db, app.state.cloud, change)
            if change.series and not editable_series(db, verified.values()):
                raise HTTPException(409, "Состав серии изменился. Обнови ленту.")
            for item in change.items:
                key = (item.source, item.mid, item.revision)
                if tg:
                    if item.source not in json.loads(valid):
                        raise HTTPException(409, "Канал больше не доступен для разбора.")
                    state = db.execute(
                        """SELECT revision,seen,read_until FROM sources s LEFT JOIN posts p
                        ON s.id=p.source AND p.mid=? WHERE s.id=? AND active AND NOT excluded""",
                        (item.mid, item.source),
                    ).fetchone()
                    if not state or (state[0] is not None and state[0] > item.revision):
                        raise HTTPException(409, "Публикация обновляется. Повтори выбор темы.")
                    if state[0] != item.revision:
                        # Telegram may have advanced the inbox boundary and compacted the
                        # row while its card was open. Never requeue a retired original.
                        if change.series and state[0] is None and item.category is None:
                            if item.expected is not None:
                                raise HTTPException(409, "Тему серии уже изменили. Обнови ленту.")
                            continue
                        if not store.room(db, path):
                            raise HTTPException(507)
                        if change.series and state[0] is None:
                            # Missing context is feedback only. Do not enqueue or mark it read.
                            parts = verified[key[:2]]
                            db.execute(
                                "INSERT INTO posts(source,mid,revision,published,body) VALUES(?,?,?,?,'')",
                                (*key, parts[0]["date"]),
                            )
                            track_private(
                                db, parts, protected=tg.reader_state.chats[int(item.source)].get("protected", False)
                            )
                            db.execute(
                                "INSERT INTO tags VALUES(?,?,?)",
                                (*key[:2], int(parts[-1]["content"]["@type"] != "messageText")),
                            )
                            if albums.key(parts[-1]):
                                for part in parts:
                                    if not db.execute(
                                        "INSERT OR IGNORE INTO album_parts VALUES(?,?,?)",
                                        (item.source, part["id"], item.mid),
                                    ).rowcount:
                                        raise HTTPException(
                                            409, "Состав альбома изменился. Обнови ленту."
                                        )
                        else:
                            original(
                                db, verified[key[:2]],
                                protected=tg.reader_state.chats[int(item.source)].get("protected", False),
                            )
                        if state[1] or item.mid <= (state[2] or 0):
                            store.mark(db, *key[:2])
                row = db.execute(
                    """SELECT c.category,coalesce(t.category,a.category,'pending'),b.mid IS NOT NULL
                  FROM posts p JOIN sources s ON s.id=p.source
                  LEFT JOIN corrections c USING(source,mid,revision)
                  LEFT JOIN broad_topics b ON (b.source,b.mid,b.revision,b.category)=(p.source,p.mid,p.revision,c.category)
                  LEFT JOIN current_topics t USING(source,mid,revision)
                  LEFT JOIN audit a USING(source,mid,revision)
                  WHERE (p.source,p.mid,p.revision)=(?,?,?) AND s.active
                  AND (? IS NULL OR p.source IN (SELECT value FROM json_each(?)))""",
                    (*key, valid, valid),
                ).fetchone()
                if not row:
                    raise HTTPException(409, "Публикация изменилась. Обнови ленту.")
                if (
                    change.topicSchema == 1
                    and row[0] in ("politics", "military", "tech", "it")
                    and not row[2]
                ):
                    raise HTTPException(409, "Список тем изменился. Обнови вкладку.")
                if change.series and row[0] != item.expected:
                    raise HTTPException(409, "Тему серии уже изменили. Обнови ленту.")
                if item.expectedBroad is not None and bool(row[2]) != item.expectedBroad:
                    raise HTTPException(409, "Разметка уже изменилась. Обнови ленту.")
                broad = item.category in ("politics", "tech") and (
                    change.topicSchema == 1 or item.restoreBroad
                )
                if row[0] == item.category and broad == bool(row[2]):
                    continue
                db.execute("DELETE FROM broad_topics WHERE source=? AND mid=?", key[:2])
                changed.append(item)
                if item.category is None:
                    db.execute("DELETE FROM corrections WHERE source=? AND mid=?", key[:2])
                    if change.series:
                        # An empty feedback-only row would block a future scan of this revision.
                        db.execute(
                            """DELETE FROM posts WHERE (source,mid,revision)=(?,?,?)
                            AND NOT seen AND body='' AND NOT EXISTS(
                              SELECT 1 FROM jobs WHERE source=posts.source AND mid=posts.mid)
                            AND NOT EXISTS(
                              SELECT 1 FROM annotations WHERE source=posts.source AND mid=posts.mid)
                            AND NOT EXISTS(
                              SELECT 1 FROM ratings WHERE source=posts.source AND mid=posts.mid)""",
                            key,
                        )
                else:
                    db.execute(
                        """INSERT INTO corrections VALUES(?,?,?,?)
                           ON CONFLICT(source,mid) DO UPDATE SET
                           revision=excluded.revision,category=excluded.category""",
                        (*key, item.category),
                    )
                    if broad:
                        db.execute(
                            "INSERT INTO broad_topics VALUES(?,?,?,?)", (*key, item.category)
                        )
                db.execute(
                    "UPDATE bookmarks SET category=? WHERE source=? AND mid=?",
                    (item.category or row[1], *key[:2]),
                )
            if changed:
                prompt_memory.record(db, app.state.cloud, change, verified, changed, previous)
                store._refresh(db)
            if change.series:
                return pilot.series_topics(
                    db,
                    change.series,
                    valid,
                    change.items[0].source,
                    [item.mid for item in change.items],
                    legacy=change.topicSchema == 1,
                )
        return {"ok": True}

    @app.post("/api/pilot/bookmark")
    def bookmark(source: str, mid: int, save: bool):
        with store.transaction(path) as db:
            if not save:
                db.execute("DELETE FROM bookmarks WHERE source=? AND mid=?", (source, mid))
            elif not db.execute(
                """INSERT OR REPLACE INTO bookmarks
                SELECT x.source,x.mid,x.published,x.category FROM (
                  SELECT source,mid,p.published,coalesce(c.category,t.category,a.category,'pending') category FROM posts p
                  LEFT JOIN corrections c USING(source,mid,revision)
                  LEFT JOIN current_topics t USING(source,mid,revision)
                  LEFT JOIN audit a USING(source,mid,revision) WHERE source=? AND mid=?
                  UNION ALL SELECT source,mid,published,category FROM audit WHERE source=? AND mid=?
                ) x JOIN sources s ON s.id=x.source AND s.active LIMIT 1""",
                (source, mid, source, mid),
            ).rowcount:
                raise HTTPException(404)
        return {"saved": save}

    @app.post("/api/pilot/time")
    def timing(item: Timing):
        with store.transaction(path) as db:
            feed_pilot.timing(db, item)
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
            feed_pilot.threshold(db, value)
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
    async def pulse(item: Pulse):
        with store.transaction(path) as db:
            now = int(time.time())
            db.execute(
                """UPDATE pilot SET heartbeat=?,state=CASE WHEN ?='idle' AND state IN
                ('ready','failed','deferred') THEN state ELSE ? END""",
                (now, item.state, item.state),
            )
            status = dict(
                pilot.config(db),
                **store.status(db),
                ratings=db.execute("SELECT count(*) FROM ratings").fetchone()[0],
            )
            status.update(generation=generation, warming=warming(db))
            if cloud.enabled(db):
                status["cloud"] = True
                status["readyStamps"] = cloud.prepared(db, path, tg) if app.state.cloud else {}
                status["cloudReady"] = bool(status["readyStamps"]) and bool(
                    db.execute(
                        """SELECT 1 FROM jobs j JOIN cloud_topics t USING(source,mid)
                    WHERE j.pending AND t.id IN (SELECT key FROM json_each(?)) LIMIT 1""",
                        (json.dumps(status["readyStamps"]),),
                    ).fetchone()
                )
            if tg and item.state == "idle" and not status["requested"]:
                # After a restart, wait for the skipped sources to finish syncing.
                # Do not schedule a fresh GPU pass for every newly arrived post.
                skipped = {r[0] for r in db.execute("SELECT DISTINCT source FROM deferred_jobs")}
                if skipped and skipped.issubset(json.loads(checked())):
                    status["requested"] = 1
            if guard:
                guard.pulse(db, status, item.state)
            return status

    @app.post("/worker/v2/examples")
    async def examples(item: Snapshot):
        with store.transaction(path) as db:
            verify(db, item, guard)
            experiment.prepare(db)
            if not tg:
                rows = pilot.examples(db, item.topics, item.offset, item.ads)
                meta = {pilot.identity(r)["key"]: r for r in rows}
                return {
                    "labels": {k: r["label"] for k, r in meta.items()},
                    "texts": {k: r["body"] for k, r in meta.items()},
                    "next": item.offset + 256 if len(rows) == 256 else None,
                    "meta": {
                        k: pilot.identity(r)
                        | (
                            {"broadTopic" if r["broad"] else "topic": r["topic"]}
                            if item.topics and r["topic"]
                            else {}
                        )
                        | ({"notAd": True} if item.ads and r["not_ad"] else {})
                        for k, r in meta.items()
                    },
                }
            proof = guard.page(item)
        snap = await tg.reader_state.examples(
            set(item.known), offset=item.offset, semantic=True, topics=item.topics, ads=item.ads
        )
        with store.transaction(path) as db:
            verify(db, item, guard)
            guard.accept(db, item, snap, proof)
            snap["version"] = item.version
        return snap

    @app.post("/worker/v2/begin")
    async def begin(item: Begin):
        if getattr(item, "generation", None) not in (None, generation):
            raise HTTPException(409, "Версия службы изменилась")
        with store.transaction(path) as db:
            verify(db, item, guard)
            now = int(time.time())
            if db.execute("SELECT 1 FROM running WHERE expires>?", (now,)).fetchone():
                raise HTTPException(409, "Расчёт уже идёт")
            if guard:
                proof = guard.begin(db, item)
            release(db)
            run = secrets.token_hex(16)
            valid = checked()
            db.execute(
                """INSERT INTO workset SELECT source,mid FROM jobs
                WHERE (? IS NULL OR source IN (SELECT value FROM json_each(?)))
                AND (source,mid) NOT IN (SELECT source,mid FROM origin_work)""",
                (valid, valid),
            )
            # Keep old scores visible. Jobs outside the verified snapshot must not
            # silently keep an old model forever if no new messages arrive.
            if db.execute("DELETE FROM deferred_jobs").rowcount:
                # A failed retry must survive aborts and profile invalidation.
                # Only successful publication acknowledges this request.
                db.execute("UPDATE pilot SET requested=1")
            db.execute("""INSERT INTO deferred_jobs SELECT source,mid FROM jobs
                          WHERE (source,mid) NOT IN (SELECT source,mid FROM origin_work)
                          EXCEPT SELECT source,mid FROM workset""")
            prepared = item.prepared if "prepared" in item.model_fields_set else None
            if cloud.enabled(db):
                if prepared is None or item.generation != generation or not app.state.cloud:
                    raise HTTPException(409, "Worker upgrade required")
                available = cloud.prepared(db, path, tg)
                if any(available.get(k) != v for k, v in prepared.items()):
                    raise HTTPException(409, "Context changed")
            ready = None
            if prepared is not None:
                # Keep upstream waits separate from channels still syncing. Only a
                # completed first stage may reserve work for this desktop pass.
                rows = valid_rows(path, db, tg, prepared)
                ready = list(rows)
                db.execute("DELETE FROM workset")
                db.executemany("INSERT INTO workset VALUES(?,?)", rows.values())
                run += "." + binding({key: prepared[key] for key in ready})
                db.execute("UPDATE jobs SET lease=NULL,expires=NULL WHERE lease IS NOT NULL")
                db.execute("""UPDATE jobs SET pending=1
                              WHERE (SELECT requested FROM pilot)=1
                              OR (source,mid) IN (SELECT source,mid FROM workset)""")
                store.retire_imported(db)
            else:
                db.execute("UPDATE jobs SET pending=1,lease=NULL,expires=NULL")
            db.execute("INSERT INTO running VALUES(?,?)", (run, now + 600))
            db.execute("UPDATE feed_plan SET run_at=?", (now,))
            if guard:
                guard.started(run, proof)
            return {
                "generation": generation,
                "warming": warming(db),
                "prepared": ready,
                "keys": pilot.manifest(db),
                "run": run,
                "topics": True,
                "ads": True,
                "topicSchema": 2,
                "vision": 1,
            }

    @app.post("/worker/v2/abort")
    def abort(item: Run):
        with store.transaction(path) as db:
            verify(db, item, guard)
            release(db)
        return {"ok": True}

    @app.post("/worker/v2/claim")
    async def claim(item: Run):
        with store.transaction(path) as db:
            verify(db, item, guard)
            if guard:
                guard.current(db)
            batch = store.claim(db, verified=checked(), semantic=True, frozen=True)
            experiment.enrich(db, batch["items"])
            if cloud.enabled(db):
                if not app.state.cloud or "." not in item.run:
                    raise HTTPException(409)
                app.state.cloud.attach(db, batch["items"])
            return batch

    @app.post("/worker/v2/results")
    def complete(batch: Scores):
        with store.transaction(path) as db:
            version = verify(db, batch, guard)
            return {"accepted": sum(pilot.stage(db, r, version) for r in batch.items)}

    @app.post("/worker/v2/publish")
    async def publish(item: Report):
        with store.transaction(path) as db:
            version = verify(db, item, guard)
            can_cleanup = not guard or guard.publish(db, item)
            if (
                db.execute(
                    "SELECT * FROM workset EXCEPT SELECT source,mid FROM staging LIMIT 1"
                ).fetchone()
                or db.execute(
                    "SELECT source,mid FROM staging EXCEPT SELECT * FROM workset LIMIT 1"
                ).fetchone()
            ):
                raise HTTPException(409, "Пакет неполный")
            if ("." in item.run and item.run.split(".", 1)[1] != binding(item.contexts)) or (
                item.contexts and len(valid_keys(path, db, tg, item.contexts)) != len(item.contexts)
            ):
                release(db)
                return {"contextsExpired": True}
            if cloud.enabled(db):
                current = cloud.prepared(db, path, tg)
                if "." not in item.run or any(
                    current.get(k) != v for k, v in item.contexts.items()
                ):
                    raise HTTPException(409, "Source changed")
            report = item.model_dump(exclude={"run", "contexts", "version"})
            if not pilot.publish(db, version=version, **report):
                raise HTTPException(409)
            release(db)
            # A job arriving or disappearing during a rank pass also changes
            # this seal. Never acknowledge an earlier partial set as complete.
            cleanup = None
            if can_cleanup and not warming(db):
                cleanup = handoff.seal(generation, pilot.manifest(db))
            return dict(store.status(db), cleanup=cleanup)

    def authorized():
        check = feed_state.authorized.get()
        if check and not check():
            raise HTTPException(401)

    @app.get("/api/feed/report")
    async def feed_report():
        with store.transaction(path) as db:
            return feed_pilot.report(db,checked())

    @app.post("/api/feed/anchor")
    async def feed_anchor(item: feed_pilot.Anchor):
        with store.transaction(path) as db:
            if not feed_pilot.permitted(db,item.source,item.mid,checked()):
                raise HTTPException(404)
            if not db.execute("""INSERT OR REPLACE INTO feed_anchor SELECT 1,source,mid,revision
                FROM posts JOIN jobs USING(source,mid) WHERE (source,mid,revision)=(?,?,?)""",
                (item.source,item.mid,item.revision)).rowcount:
                raise HTTPException(409)
        return {"ok":True}

    async def question_original(q):
        src,mid,rev=q["source"],q["mid"],q["revision"]
        if not tg:
            with store.transaction(path) as db:
                row=db.execute("""SELECT p.body,p.published,f.stamp FROM posts p LEFT JOIN feed_facts f
                    USING(source,mid,revision) WHERE (p.source,p.mid,p.revision)=(?,?,?)""",
                    (src,mid,rev)).fetchone()
            return ({"source": src,"mid": str(mid),"revision": rev,"body": row[0],"published": row[1],
                        "name": src,"menuStamp": row[2] or pilot.token(src,mid,rev)},None) if row else (None,None)
        reader=tg.reader_state
        cid=int(src)
        if cid not in reader.checked or not can_analyze(reader,cid):
            return None,None
        try:
            m=await reader.message(cid,mid)
            parts=await reader.parts(m)
        except TelegramError as exc:
            if exc.code in (403,404) or exc.channel_private:
                return None,None
            raise
        if (not parts or parts[-1]["id"]!=mid or cid not in reader.checked or
            not can_analyze(reader,cid) or not all(p["chat_id"]==cid and can_process(reader,p) for p in parts)
            or max(p.get("edit_date") or p["date"] for p in parts)!=rev):
            return None,None
        msg=reader.bundle(parts)
        msg["name"]=reader.chats[cid]["name"]
        return msg,parts

    async def window_originals(summary, *, confirming=False):
        # No saved text or media in the experiment. Revalidate each original at
        # display time, then check the whole set again after the last await.
        slots = asyncio.Semaphore(3)
        versions = {}
        pending = []
        with store.transaction(path) as db:
            verified = checked()
            for entry in summary:
                question = db.execute(
                    """SELECT * FROM feed_questions WHERE id=? AND task='window'
                    AND cycle=(SELECT cycle FROM feed_plan) AND NOT unavailable
                    AND shown IS NOT NULL AND answer IS NOT NULL""",
                    (entry["question"],),
                ).fetchone()
                if not question:
                    if confirming:
                        feed_pilot.conflict()
                    continue
                cid = int(question["source"])
                if not feed_pilot.permitted(db,question["source"],question["mid"],verified):
                    feed_pilot.conflict()
                if tg:
                    reader = tg.reader_state
                    versions[cid] = (reader.content_versions.get(cid,0),reader.access_epoch.get(cid,0))
                pending.append((entry,question))

        async def fetch(question):
            async with slots:
                msg,_ = await question_original(question)
                return msg

        messages = await asyncio.gather(*(fetch(q) for _,q in pending))
        authorized()
        if tg and any((reader.content_versions.get(cid,0),reader.access_epoch.get(cid,0))!=v
                      for cid,v in versions.items()):
            feed_pilot.conflict()
        with store.transaction(path) as db:
            verified = checked()
            for (entry,q),msg in zip(pending,messages,strict=True):
                if (not msg or not q["stamp"] or msg["menuStamp"]!=q["stamp"]
                    or not feed_pilot.permitted(db,q["source"],q["mid"],verified)
                    or not db.execute("SELECT 1 FROM feed_questions WHERE id=? AND NOT unavailable",
                                      (q["id"],)).fetchone()):
                    if confirming:
                        feed_pilot.conflict()
                    db.execute("UPDATE feed_questions SET unavailable=1 WHERE id=?",(q["id"],))
                    continue
                if not confirming:
                    filter_quote(db,msg)
                    entry["original"]=dict(msg,question=q["id"])

    async def get_question(task):
        for _ in range(20):
            with store.transaction(path) as db:
                feed_state.enter(db,"help" if task=="help" else "review")
                q,progress=feed_pilot.take(db,task,checked())
            out={"items":[],"progress":progress,"next":None,"topicCounts":{},"warming":False}
            if not q:
                if progress.get("needsConfirmation"):
                    await window_originals(progress["summary"])
                return out
            msg,_=await question_original(q)
            authorized()
            with store.transaction(path) as db:
                if (not msg or not feed_pilot.permitted(db,q["source"],q["mid"],checked())
                        or (q["stamp"] and q["stamp"]!=msg["menuStamp"])):
                    db.execute("UPDATE feed_questions SET unavailable=1 WHERE id=?",(q["id"],))
                    continue
                filter_quote(db,msg)
                progress["blind"]=feed_pilot.presented(db,q,msg["menuStamp"])
                msg["question"]=q["id"]
                out["items"]=[msg]
                return out
        return dict(out,retry=True)

    async def submit(item,apply=False):
        with store.transaction(path) as db:
            q=db.execute("SELECT * FROM feed_questions WHERE id=?",(item.question,)).fetchone()
            if (not q or not q["shown"] or q["unavailable"] or
                not feed_pilot.permitted(db,q["source"],q["mid"],checked())):
                raise HTTPException(404)
            if not apply and item.stamp and item.stamp!=q["stamp"]:
                feed_pilot.conflict()
            if not apply and q["answer"]:
                feed_pilot.record(db,item,q)
                return {"ok":True}
        msg,parts=await question_original(q)
        authorized()
        with store.transaction(path) as db:
            q=db.execute("SELECT * FROM feed_questions WHERE id=?",(item.question,)).fetchone()
            if (not q or q["unavailable"] or
                    not feed_pilot.permitted(db,q["source"],q["mid"],checked())):
                raise HTTPException(404)
            if not msg or q["stamp"]!=msg["menuStamp"]:
                db.execute("UPDATE feed_questions SET unavailable=1 WHERE id=?",(q["id"],))
            else:
                if apply or (q["task"]=="help" and item.answer!="skip"):
                    if parts:
                        original(db,parts,protected=tg.reader_state.chats[int(q["source"])].get("protected",False))
                    else:
                        db.execute("""INSERT OR IGNORE INTO feed_facts(source,mid,revision,stamp)
                            VALUES(?,?,?,?)""",(q["source"],q["mid"],q["revision"],q["stamp"]))
                if apply:
                    if not feed_pilot.closed(db,q,int(time.time())//86400):
                        feed_pilot.conflict()
                    feed_pilot.apply_vote(db,q)
                    return feed_pilot.report(db,checked())
                feed_pilot.record(db,item,q)
                return {"ok":True}
        feed_pilot.conflict()

    @app.post("/api/feed/answer")
    async def answer(item: feed_pilot.Answer):
        return await submit(item)

    @app.post("/api/feed/control")
    async def control(item: feed_pilot.Control):
        if item.action=="apply":
            return await submit(item,True)
        if item.action=="confirm":
            with store.transaction(path) as db:
                rows=feed_pilot.window_rows(db,feed_pilot.window_day(item))
                summary=[{"question":q["id"]} for q in rows if not q["unavailable"]]
            await window_originals(summary,confirming=True)
        with store.transaction(path) as db:
            feed_pilot.control(db,item,checked())
            return feed_pilot.report(db,checked())


    @app.get("/api/timeline")
    async def timeline(
        mode: Mode = "all",
        task: Literal["check","help","full"] | None = None,
        include_read: bool = False,
        copies_of: str = "",
        trial: str | None = None,
        resume: bool = False,
        category: Category = "all",
        cursor: str = "",
        prefetch: bool = False,
        order: str = "",
        batch: int = 20,
        check: bool = False,
        omit: str = "",
        series: str = "",
    ):
        if task:
            if mode!="review" or prefetch or check:
                raise HTTPException(422)
            return await get_question(task)
        if copies_of and (mode!="selected" or len(copies_of)!=16):
            raise HTTPException(422)
        if not check and not series and not prefetch:
            with closing(sqlite3.connect(path)) as db:
                feed_state.enter(db,mode)
        if series:
            if len(series) > 32 or not tg:
                return {"replySeries": []}
            return {"replySeries": await series_store.get(tg.reader_state, series)}
        if check and not prefetch:
            try:
                with closing(sqlite3.connect(path, timeout=0.05)) as db:
                    db.execute("PRAGMA query_only=ON")
                    return feed_snapshot(db, checked())
            except sqlite3.OperationalError:
                raise HTTPException(503, "Повтори проверку") from None
        if (
            batch not in (4, 12, 20)
            or len(omit) > 5400
            or len(omit) % 16
            or any(c not in "0123456789abcdef" for c in omit)
        ):
            raise HTTPException(422, "Некорректная страница")
        known = {omit[i : i + 16] for i in range(0, len(omit), 16)}
        priority = order.split(",") if order else pilot.TOPICS
        previous = sorted(k for k in pilot.TOPICS if k not in ("military", "it"))
        if sorted(priority) == [k for k in previous if k not in ("health", "humor")]:
            priority = [*priority, "health", "humor"]
        if sorted(priority) not in (previous, sorted(pilot.TOPICS)):
            raise HTTPException(422, "Некорректный порядок тем")
        try:
            binding_key, separator, position = cursor.partition(".")
            if cursor and (not separator or len(binding_key)!=24):
                raise HTTPException(409, "Обнови ленту, чтобы продолжить.")
            pos = json.loads(position) if cursor else [-1, "", -1]
            if not isinstance(pos, list):
                raise TypeError()
            prefix = ()
            if len(pos) == 4 and mode not in ("saved", "review"):
                index = pos.pop(0)
                if not isinstance(index, int) or not 0 <= index <= len(priority):
                    raise ValueError()
                prefix = (index,)
            stamp, source, mid = pos
            if not isinstance(source, str) or len(source) > 80:
                raise ValueError()
            after = (int(stamp), source, int(mid))
            if any(abs(x) >= 2**63 for x in (after[0], after[2])):
                raise ValueError()
        except (ValueError, TypeError, OverflowError):
            raise HTTPException(422, "Некорректная позиция") from None

        def read_page(db):
            counts = None if cursor else {}
            verified = checked()
            snapshot = feed_snapshot(db, verified)
            config = pilot.config(db)
            variant=feed_pilot.trial_mode(db,trial,mode)
            # Keep an opaque cursor scoped to the authenticated window, order,
            # ranking generation and verified sources. Moving the read boundary
            # still removes inaccessible rows, without re-authorising old ones.
            owner=feed_state.scope(db)
            scope=pilot.token(generation,owner,mode,category,tuple(priority),include_read,
                copies_of,trial,config["threshold"],config["completed"],
                db.execute("SELECT max(id) FROM runs").fetchone()[0],
                tuple(sorted(json.loads(verified))) if verified else ())
            if cursor and binding_key!=pilot.token(scope,position)[:24]:
                raise HTTPException(409,"Состав ленты изменился. Обнови ленту.")
            copies=None
            if copies_of:
                copies=next((tuple(r) for r in db.execute("SELECT source,mid FROM jobs")
                        if pilot.token(*r)[:16]==copies_of),None)
                if not copies:
                    raise HTTPException(409)
            anchor=(db.execute("SELECT source,mid,revision FROM feed_anchor").fetchone()
                if resume and mode=="selected" and not cursor else None)
            rows, more = pilot.page(
                db,
                mode,
                category,
                prefix + after,
                limit=batch,
                known=known,
                verified=verified,
                order=priority,
                counts=counts,
                trial=trial,include_read=include_read,copies=copies,anchor=tuple(anchor) if anchor else None,
                fold=mode=="selected" and variant=="B",
            )
            if more:
                more=pilot.token(scope,more)[:24]+"."+more
            versions = tg.reader_state.content_versions if tg else {}
            snapshot["pageStamp"] = pilot.token(
                json.dumps(rows, sort_keys=True),
                config["version"],
                more,
                *(versions.get(int(r["source"]), 0) for r in rows if tg),
            )[:24]
            return counts, snapshot, config, rows, more

        try:
            with closing(sqlite3.connect(path, timeout=0.05)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                counts, snapshot, config, rows, more = read_page(db)
                if check:
                    return snapshot
                if not tg:
                    for r in rows:
                        stored = db.execute(
                            "SELECT body FROM posts WHERE source=? AND mid=?",
                            (r["source"], int(r["mid"])),
                        ).fetchone()
                        r["body"] = stored[0] if stored else ""
        except sqlite3.OperationalError:
            raise HTTPException(503, "Повтори загрузку") from None
        slots = asyncio.Semaphore(5)
        retry = False
        deadline = {4: 1.2, 12: 2.5}.get(batch)

        async def resolve(row):
            nonlocal retry
            if not tg:
                return dict(row, name=row["source"])
            reader = tg.reader_state
            cid = int(row["source"])
            mid = int(row["mid"])
            try:
                async with slots, asyncio.timeout(deadline):
                    if cid not in reader.checked:
                        return None
                    msg = await reader.message(cid, mid)
                    if msg.get("chat_id") != cid or msg.get("id") != mid:
                        return None
                    parts = await reader.parts(msg)
            except (TimeoutError, TelegramError) as exc:
                if isinstance(exc, TelegramError):
                    if exc.code in (401, 429):
                        raise
                    if exc.channel_private or exc.code == 403 or (
                        exc.code == 404 and cid in reader.blocked
                    ):
                        retry = True
                        snapshot["warming"] = True
                        return None
                if prefetch or getattr(exc, "code", None) != 404:
                    if deadline is None:
                        raise
                    retry = True
                    return None
                with store.transaction(path) as db:
                    db.execute(
                        "DELETE FROM posts WHERE source=? AND mid=? AND revision=? AND seen=0",
                        (str(cid), mid, row["revision"]),
                    )
                    # The original may already have been removed by another reader.
                    retry = True
                    if counts and row["category"] in counts:
                        counts[row["category"]] = max(0, counts[row["category"]] - 1)
                return None
            chat = reader.chats.get(cid)
            if (
                not chat
                or not can_analyze(reader, cid)
                or not parts
                or not all(p.get("chat_id") == cid and can_process(reader, p) for p in parts)
            ):
                return None
            if parts[-1]["id"] != mid:
                if prefetch:
                    if deadline is None:
                        raise HTTPException(409, "Обнови ленту")
                    retry = True
                    return None
                reader.due[cid] = 0
                return None
            if (
                mode == "review"
                and max(p.get("edit_date") or p["date"] for p in parts) != row["revision"]
            ):
                return None
            msg = dict(reader.bundle(parts), name=chat["name"], avatar=chat.get("avatar"))
            if (mode=="all" and not trial and not prefetch and row["baseScore"] is None
                    and msg["revision"]>row["revision"]):
                # A pending original may be edited before the next inbox scan.
                # Never attach the old score/proof to a different revision.
                with store.transaction(path) as db:
                    original(db,parts,protected=chat.get("protected",False))
                row.update(revision=msg["revision"],contentStamp=msg["menuStamp"],details=None)
            if mode in ("all", "selected"):
                selected = (
                    not row["ad"]
                    and row["score"] is not None
                    and row["score"] >= config["threshold"]
                    and row["revision"] == msg.get("revision")
                )
                series_store.offer(msg, parts, selected, legacy="military" not in priority)
            return msg

        tasks = [asyncio.create_task(resolve(r)) for r in rows]
        try:
            messages = await asyncio.gather(*tasks)
        finally:
            # Don't leave background lookups competing with a foreground retry.
            pending = [t for t in tasks if not t.done()]
            for pending_task in pending:
                pending_task.cancel()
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
                filter_quote(db, msg)
                if mode == "saved":
                    if saved:
                        if not prefetch or not tg:
                            feed_state.decorate(db,msg,mode)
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
                    f"""SELECT j.score,c.category,f.mid IS NOT NULL,p.revision FROM jobs j JOIN posts p USING(source,mid)
                    LEFT JOIN corrections c USING(source,mid,revision)
                    LEFT JOIN ad_flags f USING(source,mid)
                    JOIN sources s ON s.id=p.source WHERE source=? AND mid=? AND revision=?
                    AND s.active AND NOT p.seen AND p.mid>{pilot.FEED_BOUNDARY}""",
                    (row["source"], row["mid"], row["revision"]),
                ).fetchone()
                if (
                    not live
                    or live[0] != row["baseScore"]
                    or live[3] != row["revision"]
                    or int(msg.get("revision",row["revision"]))!=row["revision"]
                    or (tg and row["contentStamp"] and msg["menuStamp"]!=row["contentStamp"])
                    or live[1] != row["manualTopic"]
                    or live[2] != row["ad"]
                    or (mode != "all" and current["threshold"] != config["threshold"])
                ):
                    retry = True
                    continue
                if live[0] is None or live[0] < current["threshold"]:
                    msg.pop("replyRef", None)
                msg.update(
                    story=row["story"],
                    category=row["category"],
                    revision=msg.get("revision", row["revision"]),
                    feedKey=pilot.token(row["source"], row["mid"])[:16],
                    manualTopic=row["manualTopic"],
                    broadTopic=bool(row["broadTopic"]),
                    predicted=(
                        {"military": "politics", "it": "tech"}.get(
                            row["predicted"], row["predicted"]
                        )
                        if "military" not in priority
                        else row["predicted"]
                    ),
                    ad=bool(row["ad"]),
                )
                msg.update(score=row["score"], model=row["model"])
                variant=feed_pilot.trial_mode(db,trial,mode)
                earlier=db.execute(f"""SELECT count(*) FROM posts p JOIN sources s ON s.id=p.source
                    JOIN jobs j USING(source,mid) LEFT JOIN ad_flags af USING(source,mid)
                    LEFT JOIN ratings r USING(source,mid,revision)
                    LEFT JOIN private_posts priv USING(source,mid)
                    WHERE p.source=? AND p.mid<? AND p.mid>{pilot.FEED_BOUNDARY}
                    AND NOT p.seen AND af.mid IS NULL AND r.label IS NOT 'ad'
                    AND priv.suspended IS NOT 1 AND j.score>=?
                    AND NOT EXISTS(SELECT 1 FROM feed_views v WHERE
                        (v.source,v.mid,v.revision)=(p.source,p.mid,p.revision)
                        AND v.confirmed IS NOT NULL)""",(row["source"],row["mid"],current["threshold"])).fetchone()[0]
                msg.update(earlier=earlier,picked=None if row["picked"] is None else bool(row["picked"]),
                    reasons=experiment.reasons(row,current["threshold"],variant),
                    copies=max(0,row["members"]-1) if row["copyRank"]==1 and row["picked"] else 0,
                    isCopy=bool(row["copyRank"]>1 and row["picked"]),
                    snapshot=snapshot["pageStamp"],position=len(output))
                if not tg:
                    for k in ("details","fact","contentStamp","leadSource","leadMid","baseScore"):
                        msg.pop(k,None)
                if not prefetch or not tg or (
                    (window:=feed_state.windows.get(feed_state.scope(db))) and window.mode==mode
                ):
                    feed_state.decorate(db,msg,mode)
                output.append(msg)
            status = store.status(db)
            return {
                "items": output,
                "signal": snapshot["signal"],
                "access": snapshot.get("access"),
                "pageStamp": snapshot.get("pageStamp"),
                "retry": retry,
                "warming": snapshot["warming"],
                "topicCounts": counts,
                "next": more,
                "threshold": current["threshold"],
                "sources": status["sources"],
                "queued": status["queued"],
            }

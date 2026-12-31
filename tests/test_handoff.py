"""End-to-end contract across a version change, without a live Telegram account."""

import shutil
import sqlite3
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from deploy import adapter
from news_hub import handoff, pilot, store
from news_hub.api import create_app
from news_hub.recommendations import Begin, Pulse, Report, Run, Score, Scores, Snapshot


class Handoff(unittest.IsolatedAsyncioTestCase):
    def test_desktop_cache_survives_partial_sync_restart_loss_of_ack_and_rollback(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        db.execute("CREATE TABLE context(id TEXT PRIMARY KEY, data BLOB)")
        db.execute("CREATE TABLE consumed(id TEXT PRIMARY KEY)")
        first, later = pilot.token("a"), pilot.token("b")
        db.executemany("INSERT INTO context VALUES(?,?)", [(first, b"cached"), (later, b"later")])
        db.execute("INSERT INTO consumed VALUES(?)", (first,))
        epoch = "1" * 32
        state = {"generation": epoch, "warming": False}
        manifest = dict(state, keys=[first])
        published = {"cleanup": handoff.seal(epoch, [first])}
        for start, batch, finish in (
            (state, {"items": []}, {}),  # transient list cannot be used for deletion
            (state, manifest, {}),  # connection interrupted after publish
            (state, dict(manifest, keys=[]), published),
            (state, dict(manifest, warming=True), published),
            (state, manifest, {"cleanup": handoff.seal("2" * 32, [first])}),
            (state, manifest, {"cleanup": handoff.seal(epoch, [first, later])}),
            ({}, {"keys": []}, {"ready": 0}),  # older release
        ):
            self.assertFalse(handoff.reconcile(db, start, batch, finish))
            self.assertEqual(db.execute("SELECT count(*) FROM context").fetchone()[0], 2)
        self.assertTrue(handoff.reconcile(db, state, manifest, published))
        self.assertEqual(db.execute("SELECT * FROM context").fetchall(), [(first, b"cached")])
        self.assertEqual(db.execute("SELECT * FROM consumed").fetchall(), [(first,)])
        empty = dict(state, keys=[])
        self.assertTrue(handoff.reconcile(db, state, empty, {"cleanup": handoff.seal(epoch, [])}))
        self.assertFalse(db.execute("SELECT * FROM consumed").fetchall())

    def test_cycle_keeps_examples_and_vectors_until_matching_ack(self):
        from news_hub import desktop

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            previous = folder / "examples.json"
            previous.write_text('{"previous":"example"}', "utf8")
            generation = "a" * 32
            cache = Mock()
            ranking = SimpleNamespace(Cache=Mock(return_value=cache), Ranker=Mock(), Encoder=Mock())
            ack = {}
            seen = []
            begin_generation = {}

            def call(name, body):
                seen.append(name)
                if name == "begin":
                    self.assertEqual(body["generation"], generation)
                if name == "publish":
                    self.assertIn("previous", previous.read_text("utf8"))
                    cache.prune.assert_not_called()
                return {
                    "pulse": {
                        "version": 1,
                        "model": "test",
                        "generation": generation,
                        "warming": False,
                    },
                    "examples": {"labels": {}, "texts": {}, "meta": {}, "next": None},
                    "begin": {
                        "keys": [],
                        **begin_generation,
                        "run": "demo",
                        "warming": False,
                    },
                    "claim": {"items": []},
                    "publish": ack,
                    "abort": {},
                }[name]

            with patch.dict("sys.modules", {"news_hub.ranking": ranking}):
                # The desktop build may have an optional provider installed.
                options = {"external": False} if hasattr(desktop, "vision_worker") else {}
                for begin_generation in ({}, {"generation": "b" * 32}):
                    seen.clear()
                    with self.assertRaisesRegex(RuntimeError, "server restarted"):
                        desktop.cycle(call, folder, folder, "test", device="cpu", **options)
                    self.assertNotIn("claim", seen)
                    self.assertNotIn("publish", seen)
                    self.assertIn("abort", seen)
                begin_generation = {"generation": generation}
                desktop.cycle(call, folder, folder, "test", device="cpu", **options)
                cache.prune.assert_not_called()
                ack["cleanup"] = handoff.seal(generation, [])
                desktop.cycle(call, folder, folder, "test", device="cpu", **options)
                cache.prune.assert_called_once_with([])
                self.assertEqual(previous.read_text("utf8"), "{}")

    async def test_only_last_committed_page_can_authorize_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / adapter.DATABASE
            store.migrate(path)
            with store.transaction(path) as db:
                store.read_to(db, "17", 0)
                db.execute("UPDATE sources SET active=1")
                store.ingest(db, "17", 11, 11, "original", 11, kind="channel")
            tg = SimpleNamespace(
                state="ready",
                me=1,
                path=path,
                call=AsyncMock(),
                start=AsyncMock(),
                close=AsyncMock(),
            )
            app = create_app(path, "test", tg)
            api = {r.name: r.endpoint for r in app.routes if r.path.startswith("/worker/v2/")}
            reader = tg.reader_state
            reader.chats[17] = {"channel": True, "protected": False}
            reader.active.add(17)
            reader.chat = AsyncMock(
                return_value={
                    "type": {"is_channel": True},
                    "last_read_inbox_message_id": 0,
                    "last_message": {"id": 11},
                    "unread_count": 1,
                }
            )
            msg = {
                "id": 11,
                "date": 11,
                "chat_id": 17,
                "is_channel_post": True,
                "can_be_saved": True,
                "content": {"@type": "messageText", "text": {"text": "original"}},
            }

            async def check(warming):
                state = await api["pulse"](Pulse())
                self.assertEqual(state["warming"], warming)
                manifest = await api["begin"](
                    Begin(version=state["version"], prepared={}, generation=state["generation"])
                )
                ack = await api["publish"](
                    Report(
                        version=state["version"],
                        run=manifest["run"],
                        model="test",
                        samples=0,
                        elapsed=0,
                        peak=0,
                    )
                )
                self.assertEqual(handoff.can_prune(state, manifest, ack), not warming)
                if not warming:
                    self.assertIn(pilot.token("17", 11, 11), manifest["keys"])

            async def page(*args, **kwargs):
                # A first scan is only verified after a successful history page.
                self.assertEqual(17 in reader.checked, already_verified)
                await check(True)
                return [msg]

            async with app.router.lifespan_context(app):
                for _ in range(2):
                    reader.changed_content(17, 11)
                    reader.page = AsyncMock(return_value=[])
                    await reader.scan(17)
                    await check(True)

                    async def stale(removed, *args, **kwargs):
                        if removed:
                            reader.purge_deleted(17, [11])
                        else:
                            reader.changed_content(17, 11)
                        return [msg, dict(msg, id=10)]

                    for removed in (True, False):
                        reader.page = partial(stale, removed)
                        await reader.scan(17)
                        with store.transaction(path) as db:
                            self.assertNotIn(pilot.token("17", 11, 11), pilot.manifest(db))
                        await check(True)

                    already_verified = 17 in reader.checked
                    reader.page = page
                    await reader.scan(17)
                    self.assertIn(17, reader.checked)
                    await check(True)
                    reader.page = AsyncMock(return_value=[])
                    await reader.scan(17)
                    await check(False)
                    await reader.scan(17)  # Known last message already passed.
                    await check(False)

    async def test_switch_mid_claim_and_pre_admission_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            path = data / adapter.DATABASE
            store.migrate(path)
            with store.transaction(path) as db:
                store.read_to(db, "17", 0)
                db.execute("UPDATE sources SET active=1")
                for i in range(1, 4):
                    store.ingest(db, "17", i, i, "original", i, kind="channel")
                store.rate(db, "17", 1, "like")
                db.execute("INSERT INTO corrections VALUES('17',2,2,'science')")
                db.execute("INSERT INTO bookmarks VALUES('17',3,3,'tech')")
                db.execute("UPDATE jobs SET score=0.65,model='before'")
                version = pilot.config(db)["version"]

            def service(revision):
                tg = SimpleNamespace(
                    state="ready",
                    me=1,
                    path=path,
                    call=AsyncMock(),
                    start=AsyncMock(),
                    close=AsyncMock(),
                )
                app = create_app(path, revision, tg)
                api = {r.name: r.endpoint for r in app.routes if r.path.startswith("/worker/v2/")}
                r = tg.reader_state
                r.chats[17] = {"channel": True, "protected": False}
                r.active.add(17)
                return app, r, api

            app, reader, api = service("old")

            async def sync():
                state = await api["pulse"](Pulse(state="running"))
                with store.transaction(path) as db:
                    known = pilot.manifest(db)
                await api["examples"](
                    Snapshot(version=state["version"], known=known, offset=0, topics=True, ads=True)
                )
                return state

            async with app.router.lifespan_context(app):
                reader.checked.add(17)
                old = await sync()
                before = await api["begin"](Begin(version=old["version"]))
                run = Run(version=old["version"], run=before["run"])
                batch = await api["claim"](run)
                self.assertEqual(len(batch["items"]), 2)
                score = Score(
                    lease=batch["items"][0]["lease"],
                    category="it",
                    score=0.1,
                    model="interrupted",
                    event="1" * 64,
                )
                self.assertEqual(
                    api["complete"](Scores(**run.model_dump(), items=[score]))["accepted"], 1
                )
            saved = data / "saved"
            saved.mkdir()
            adapter.snapshot(data, saved)
            stage = data / "candidate"
            shutil.copytree(saved, stage)
            store.migrate(stage / adapter.DATABASE)
            adapter.apply(data, stage)
            # Both boots support the handshake. Legacy servers omit it and must retain caches.
            # Simulate rollback before admission. No replay of the staged score.
            adapter.apply(data, saved)
            for revision in ("old", "new"):
                app, reader, api = service(revision)
                async with app.router.lifespan_context(app):
                    current = await api["pulse"](Pulse())
                    self.assertNotEqual(old["generation"], current["generation"])
                    self.assertTrue(current["rankPaused"])
                    self.assertFalse(current["requested"])
                    with store.transaction(path) as db:
                        self.assertTrue(pilot.config(db)["requested"])
                    with self.assertRaises(HTTPException):
                        await api["claim"](run)
                    with store.transaction(path) as db:
                        self.assertEqual(
                            list(map(tuple, db.execute("SELECT score,model FROM jobs"))),
                            [(0.65, "before")] * 2,
                        )
                        for table in ("ratings", "corrections", "bookmarks"):
                            self.assertEqual(
                                db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1
                            )
                        for table in ("staging", "running", "workset"):
                            self.assertEqual(
                                db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
                            )
                    with self.assertRaises(HTTPException):
                        await api["begin"](Begin(version=version, generation=old["generation"]))
                    if revision == "old":
                        continue
                    # A healthy server can still have zero synced channels.
                    self.assertTrue(current["warming"])
                    with self.assertRaises(HTTPException):
                        await api["begin"](Begin(version=version, prepared={}))
                    reader.checked.add(17)
                    reader.completed_scans.add(17)
                    fresh = await sync()
                    self.assertFalse(fresh["warming"])
                    self.assertEqual(fresh["queued"], 2)
                    manifest = await api["begin"](
                        Begin(version=fresh["version"], prepared={}, generation=fresh["generation"])
                    )
                    report = Report(
                        version=fresh["version"],
                        run=manifest["run"],
                        model="test",
                        samples=1,
                        elapsed=0,
                        peak=0,
                    )
                    result = await api["publish"](report)
                    from news_hub.handoff import can_prune

                    self.assertTrue(can_prune(fresh, manifest, result))
                    self.assertFalse(can_prune(old, manifest, result))
                    self.assertFalse(can_prune(fresh, dict(manifest, keys=[]), result))
                    self.assertFalse(can_prune(fresh, manifest, {}))
                    self.assertFalse(can_prune(current, manifest, result))
                    self.assertIn(pilot.token("17", 3, 3), manifest["keys"])

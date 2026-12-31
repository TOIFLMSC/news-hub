"""The desktop protocol with synthetic Telegram originals and no model process."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException

from news_hub import pilot, store
from news_hub.api import create_app
from news_hub.recommendations import Begin, Pulse, Report, Run, Snapshot
from news_hub.telegram import TelegramError


class RankGuard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        store.migrate(self.path)
        self.start()
        with store.transaction(self.path) as db:
            for cid in (17, 18, 19):
                store.read_to(db, str(cid), 0)
                db.execute("UPDATE sources SET active=1 WHERE id=?", (str(cid),))
                self.reader.active.add(cid)
                self.reader.checked.add(cid)
                self.reader.chats[cid] = {"channel": True, "visibility": "public"}
            for cid, count in ((17, 120), (18, 8), (19, 8)):
                for mid in range(1, count + 1):
                    store.ingest(db, str(cid), mid, mid, "original", mid, kind="channel")
                    db.execute("INSERT INTO ratings VALUES(?,?,'like',?)", (str(cid), mid, mid))
            db.execute("DELETE FROM jobs")
            store.ingest(db, "17", 121, 121, "queued", 121, kind="channel")
            db.execute("UPDATE jobs SET pending=0,score=0.91,model='last'")
            db.execute("UPDATE pilot SET model='last',samples=136,completed=1")

    def start(self):
        tg = SimpleNamespace(path=self.path, state="ready", me=1, call=AsyncMock())
        self.app = create_app(self.path, "test", tg)
        self.api = {r.name: r.endpoint for r in self.app.routes if r.path.startswith("/worker/v2/")}
        self.reader = tg.reader_state
        self.reader.message = AsyncMock(side_effect=TelegramError(404))

    async def pulse(self, state="idle"):
        return await self.api["pulse"](Pulse(state=state))

    async def snapshot(self, state, known=None, offset=0):
        if known is None:
            with store.transaction(self.path) as db:
                known = pilot.manifest(db)
        return await self.api["examples"](
            Snapshot(version=state["version"], offset=offset, known=known, topics=True, ads=True)
        )

    async def begin(self, state):
        return await self.api["begin"](
            Begin(version=state["version"], generation=state["generation"], prepared={})
        )

    def restore(self, cid):
        self.reader.blocked.discard(cid)
        self.reader.checked.add(cid)
        self.reader.access_changed(cid)

    async def test_pause_preserves_publication_and_requests_refresh_without_jobs(self):
        self.reader.unavailable(18)
        self.reader.unavailable(19)
        for _ in range(7):
            state = await self.pulse()
            self.assertTrue(state["rankPaused"])
            self.assertFalse(state["requested"])
            self.assertEqual((state["model"], state["samples"]), ("last", 136))
        with self.assertRaises(HTTPException):
            await self.begin(state)
        with self.assertRaises(HTTPException):
            await self.snapshot(state)
        with store.transaction(self.path) as db:
            self.assertEqual(tuple(db.execute("SELECT score,model FROM jobs").fetchone()), (0.91, "last"))
            self.assertEqual(db.execute("SELECT count(*) FROM ratings").fetchone()[0], 136)
        self.restore(18)
        self.assertTrue((await self.pulse())["rankPaused"])
        self.restore(19)
        state = await self.pulse()
        self.assertFalse(state["rankPaused"])
        self.assertTrue(state["requested"])
        self.assertEqual(state["queued"], 0)
        state = await self.pulse("running")
        self.assertEqual(len((await self.snapshot(state))["labels"]), 136)

    async def test_access_lost_and_restored_between_requests(self):
        state = await self.pulse("running")
        await self.snapshot(state)
        self.reader.unavailable(18)
        self.restore(18)
        with self.assertRaises(HTTPException):
            await self.begin(state)
        state = await self.pulse("running")
        await self.snapshot(state)
        started = await self.begin(state)
        report = Report(
            version=state["version"], run=started["run"], samples=136, model="new", elapsed=1, peak=0
        )
        self.reader.unavailable(18)
        self.restore(18)
        with self.assertRaises(HTTPException):
            await self.api["claim"](Run(version=state["version"], run=started["run"]))
        with self.assertRaises(HTTPException):
            await self.api["publish"](report)
        self.api["abort"](Run(version=state["version"], run=started["run"]))
        self.assertEqual((await self.pulse())["model"], "last")

    async def test_multiple_pages_require_a_complete_current_snapshot(self):
        self.reader.message = AsyncMock(side_effect=lambda cid, mid: {
            "id": mid, "date": mid, "chat_id": cid, "is_channel_post": True,
            "can_be_saved": True, "content": {"@type": "messageText", "text": {"text": "original"}},
        })
        state = await self.pulse("running")
        first = await self.snapshot(state, [])
        self.assertEqual(first["next"], 16)
        with self.assertRaises(HTTPException):
            await self.begin(state)
        with self.assertRaises(HTTPException):
            await self.snapshot(state, [], offset=32)
        self.reader.unavailable(18)
        self.restore(18)
        with store.transaction(self.path) as db:
            known = pilot.manifest(db)
        with self.assertRaises(HTTPException):
            await self.snapshot(state, known, offset=16)
        state = await self.pulse("running")
        offset = count = 0
        while offset is not None:
            page = await self.snapshot(state, [], offset)
            count += len(page["texts"])
            offset = page["next"]
        self.assertEqual(count, 136)
        await self.begin(state)

    async def test_restart_and_direct_begin_cannot_bypass_snapshot(self):
        old = await self.pulse("running")
        await self.snapshot(old)
        self.start()
        self.assertTrue((await self.pulse())["rankPaused"])
        self.reader.active.update((17, 18, 19))
        self.reader.checked.update(self.reader.active)
        self.reader.chats.update({cid: {"channel": True} for cid in self.reader.active})
        with self.assertRaises(HTTPException):
            await self.snapshot(old)
        with self.assertRaises(HTTPException):
            await self.begin(await self.pulse())
        with self.assertRaises(HTTPException):
            await self.begin(await self.pulse("running"))

    async def test_missing_original_and_same_count_replacement(self):
        state = await self.pulse("running")
        with store.transaction(self.path) as db:
            known = pilot.manifest(db)
        known.remove(pilot.token("18", 1, 1))
        with self.assertRaises(HTTPException):
            await self.snapshot(state, known)
        with self.assertRaises(HTTPException):
            await self.begin(state)
        self.assertTrue((await self.pulse())["rankPaused"])
        with store.transaction(self.path) as db:
            db.execute("DELETE FROM ratings WHERE source='18' AND mid=1")
        self.assertFalse((await self.pulse())["rankPaused"])
        state = await self.pulse("running")
        await self.snapshot(state)
        with store.transaction(self.path) as db:
            db.execute("UPDATE ratings SET label='dislike' WHERE source='18' AND mid=2")
        with self.assertRaises(HTTPException):
            await self.begin(state)

    async def test_only_current_active_feedback_can_pause(self):
        self.reader.unavailable(18)
        with store.transaction(self.path) as db:
            db.execute("UPDATE ratings SET revision=0 WHERE source='18'")
        self.assertFalse((await self.pulse())["rankPaused"])
        for table, fields in (("corrections", "1,1,'it'"), ("ad_exceptions", "1,1")):
            with store.transaction(self.path) as db:
                db.execute(f"INSERT INTO {table} VALUES('18',{fields})")
            self.assertTrue((await self.pulse())["rankPaused"])
            with store.transaction(self.path) as db:
                db.execute(f"DELETE FROM {table}")
        with store.transaction(self.path) as db:
            db.execute("UPDATE ratings SET revision=mid WHERE source='18'")
            store.exclude(db, "18")
        self.assertFalse((await self.pulse())["rankPaused"])
        self.reader.chats[19]["visibility"] = "denied"
        self.reader.unavailable(19)
        self.assertFalse((await self.pulse())["rankPaused"])
        state = await self.pulse("running")
        self.assertEqual(len((await self.snapshot(state))["labels"]), 120)
        await self.begin(state)

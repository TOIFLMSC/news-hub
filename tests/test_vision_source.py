import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException

from news_hub import pilot, store
from news_hub.api import create_app
from news_hub.reader import original
from news_hub.vision_source import Pick, Scope


class Source(unittest.IsolatedAsyncioTestCase):
    async def begin(self, **params):
        from news_hub.recommendations import Begin, Pulse, Snapshot

        state = await self.endpoints["pulse"](Pulse(state="running"))
        version = state["version"]
        await self.endpoints["examples"](
            Snapshot(version=version, known=[], offset=0, topics=True, ads=True)
        )
        start = await self.endpoints["begin"](Begin(version=version, **params))
        return version, start

    async def test_feed_follows_active_channels_without_extra_configuration(self):
        from news_hub.vision_source import Checks

        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET active=0 WHERE id='102'")
        scope = Scope(scope="feed")

        async def keys():
            return {v["key"] for v in (await self.listing(scope))["items"]}

        before = await keys()
        self.assertEqual(before, {pilot.token("101", mid, mid + 100) for mid in (1, 2)})
        # An obsolete policy left on upgrade must not filter a newly added channel.
        self.path.with_name("vision-sources.json").write_text(json.dumps([pilot.token(101)]))
        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET active=1 WHERE id='102'")
        other = pilot.token("102", 2, 102)
        self.assertEqual(await keys(), before | {pilot.token("102", 1, 101), other})
        picked = Pick(scope="feed", key=other)
        payload = json.loads((await self.get(picked)).body)
        self.assertEqual(payload["text"], "sample 102/2")
        self.assertEqual(payload["parent"], "sample 102/1")
        confirmation = picked.model_copy(update={"stamp": payload["stamp"]})
        await self.get(confirmation)
        check = Checks(stamps={other: payload["stamp"]})
        self.assertEqual((await self.endpoints["validate"](check))["valid"], [other])
        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET active=0 WHERE id='102'")
        self.assertEqual((await self.endpoints["validate"](check))["valid"], [])
        with self.assertRaises(HTTPException):
            await self.get(confirmation)
        self.assertEqual(await keys(), before)

    async def test_source_checks_apply_to_both_scopes(self):
        async def absent(scope):
            rows = (await self.listing(Scope(scope=scope)))["items"]
            self.assertNotIn(pilot.token("101"), {r["author"] for r in rows})

        for scope in ("bench", "feed"):
            chat = self.r.chats[101]
            chat["channel"] = False
            await absent(scope)
            chat["channel"] = True
            chat["protected"] = True
            await absent(scope)
            chat["protected"] = False
            self.r.active.remove(101)
            await absent(scope)
            self.r.active.add(101)
            with store.transaction(self.path) as db:
                db.execute("UPDATE sources SET excluded=1 WHERE id='101'")
            await absent(scope)
            with store.transaction(self.path) as db:
                db.execute("UPDATE sources SET excluded=0 WHERE id='101'")

    async def test_begin_freezes_only_prepared_posts_and_preserves_waiting(self):
        from news_hub.recommendations import Pulse, Report, Run, Score, Scores

        item = Pick(scope="feed", key=self.feed_key)
        stamp = json.loads((await self.get(item)).body)["stamp"]
        await self.get(item.model_copy(update={"stamp": stamp}))
        ready = {item.key: stamp}
        # Same message ID, other channel still waiting, and another key with no proof.
        version, start = await self.begin(prepared=ready | {pilot.token("102", 2, 102): stamp})
        self.assertEqual(start["prepared"], [item.key])
        # Another reader of an unchanged original must not revoke this run.
        await self.get(item)
        run = Run(version=version, run=start["run"])
        with store.transaction(self.path) as db:
            store.ingest(db, "101", 3, 115, "later", 115, kind="channel")
        batch = await self.endpoints["claim"](run)
        self.assertEqual([r["key"] for r in batch["items"]], [item.key])
        row = Score(
            lease=batch["items"][0]["lease"],
            score=0.8,
            model="test",
            category="tech",
            event=item.key,
        )
        self.assertEqual(
            self.endpoints["complete"](Scores(**run.model_dump(), items=[row]))["accepted"], 1
        )
        report = Report(
            **run.model_dump(), contexts=ready, model="test", samples=0, elapsed=1, peak=0
        )
        await self.endpoints["publish"](report)
        status = await self.endpoints["pulse"](Pulse())
        self.assertEqual((status["queued"], status["ready"], status["requested"]), (4, 1, 0))
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM deferred_jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM predictions").fetchone()[0], 1)
        version, empty = await self.begin(prepared={})
        self.assertEqual(empty["prepared"], [])
        self.assertFalse((await self.endpoints["claim"](Run(version=version, run=empty["run"])))["items"])
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE pending").fetchone()[0], 4)

    async def test_aborted_lease_cannot_enter_an_unrelated_prepared_run(self):
        from news_hub.recommendations import Run, Score, Scores

        version, first = await self.begin()
        old = Run(version=version, run=first["run"])
        row = (await self.endpoints["claim"](old))["items"][0]
        self.endpoints["abort"](old)
        version, start = await self.begin(prepared={})
        late = Score(lease=row["lease"], score=1.0, model="test", category="tech", event=row["key"])
        result = self.endpoints["complete"](Scores(version=version, run=start["run"], items=[late]))
        self.assertEqual(result["accepted"], 0)

    async def test_sharing_change_invalidates_post_and_reply_without_edit_date(self):
        original = Pick(scope="feed", key=pilot.token("101", 1, 101))
        reply = Pick(scope="feed", key=self.feed_key)
        stamps = [json.loads((await self.get(it)).body)["stamp"] for it in (original, reply)]
        from news_hub.vision_source import Checks

        for item, stamp in zip((original, reply), stamps, strict=True):
            await self.get(item.model_copy(update={"stamp": stamp}))
        self.messages[101, 1]["forward_info"] = {"origin": "other"}
        for item, stamp in zip((original, reply), stamps, strict=True):
            with self.subTest(key=item.key), self.assertRaises(HTTPException):
                await self.get(item.model_copy(update={"stamp": stamp}))

        check = Checks(stamps={original.key: stamps[0], reply.key: stamps[1]})
        self.assertEqual((await self.endpoints["validate"](check))["valid"], [])

    async def test_manual_refresh_not_lost_while_waiting_for_material(self):
        from news_hub.recommendations import Begin, Report

        with self.assertRaises(ValueError):
            Begin(version=1, prepared=None)
        with store.transaction(self.path) as db:
            db.execute("UPDATE jobs SET pending=0,score=0.7")
            db.execute("UPDATE pilot SET requested=1")
        version, start = await self.begin(prepared={})
        await self.endpoints["publish"](
            Report(version=version, run=start["run"], model="t", samples=0, elapsed=0, peak=0)
        )
        entries = (await self.listing(Scope(scope="feed")))["items"]
        self.assertEqual(sum(e["pending"] for e in entries), 4)

    async def test_prepared_publish_cannot_omit_stamps(self):
        from news_hub.recommendations import Report

        item = Pick(scope="feed", key=self.feed_key)
        stamp = json.loads((await self.get(item)).body)["stamp"]
        await self.get(item.model_copy(update={"stamp": stamp}))
        version, start = await self.begin(prepared={item.key: stamp})
        with store.transaction(self.path) as db:
            db.execute("""INSERT INTO staging SELECT source,mid,revision,1,0.5,'t','it','topic'
                          FROM posts JOIN workset USING(source,mid)""")
        report = Report(version=version, run=start["run"], model="t", elapsed=2, peak=1, samples=0)
        self.assertEqual(await self.endpoints["publish"](report), {"contextsExpired": True})

    async def test_unsupported_media_stays_private_and_does_not_block_a_reply(self):
        self.messages[101, 1]["forward_info"] = {"origin": "other"}
        picked = Pick(scope="feed", key=pilot.token("101", 1, 101))
        result = json.loads((await self.get(picked)).body)
        self.assertEqual((result["text"], result["photos"], result["parent"]), ("", [], ""))
        self.assertTrue(result["localOnly"])
        await self.get(picked.model_copy(update={"stamp": result["stamp"]}))
        reply = json.loads((await self.get(Pick(scope="feed", key=self.feed_key))).body)
        self.assertEqual((reply["text"], reply["parent"]), ("sample 101/2", ""))
        self.r.chunk.assert_not_called()

    async def test_late_parent_removal_blocks_publication(self):
        from news_hub.recommendations import Report
        from news_hub.vision_source import Checks

        endpoints = self.endpoints
        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET active=0 WHERE id='102'")
        item = Pick(scope="feed", key=self.feed_key)
        fetched = json.loads((await self.get(item)).body)
        stamps = {item.key: fetched["stamp"]}
        check = Checks(stamps=stamps)
        self.assertEqual((await endpoints["validate"](check))["valid"], [])
        await self.get(item.model_copy(update={"stamp": fetched["stamp"]}))
        self.assertEqual((await endpoints["validate"](check))["valid"], [item.key])
        version, state = await self.begin()
        self.assertEqual(state["vision"], 1)
        with store.transaction(self.path) as db:
            store.mark(db, "101", 1)
            db.execute("""INSERT INTO staging SELECT source,mid,revision,1,0.5,'t','it','topic'
                          FROM posts JOIN workset USING(source,mid)""")
        report = Report(
            version=version, run=state["run"], model="t", elapsed=2, peak=1, samples=0, contexts=stamps
        )
        self.assertEqual(await endpoints["publish"](report), {"contextsExpired": True})
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM predictions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM running").fetchone()[0], 0)
        self.assertEqual((await endpoints["validate"](check))["valid"], [])

    async def test_incomplete_album_not_accepted_as_single(self):
        with store.transaction(self.path) as db:
            db.executemany("INSERT INTO album_parts VALUES('101',?,2)", [(1,), (2,)])
        with self.assertRaises(HTTPException):
            await self.get(self.pick)

    async def test_read_parent_never_reused_in_feed(self):
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO corrections VALUES('101',1,101,'it')")
            store.mark(db, "101", 1)
        picked = await self.get(Pick(scope="feed", key=self.feed_key))
        self.assertNotIn(b"sample 101/1", picked.body)

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        store.migrate(self.path)
        tg = SimpleNamespace(state="ready", me=1, path=self.path, call=AsyncMock())
        app = create_app(self.path, "test", tg)
        self.endpoints = {
            r.name: r.endpoint for r in app.routes if r.path.startswith("/worker/v2/")
        }
        self.get = next(r.endpoint for r in app.routes if r.path.endswith("vision/get"))
        self.listing = next(r.endpoint for r in app.routes if r.path.endswith("vision/list"))
        self.r = r = tg.reader_state
        self.messages = {}
        with store.transaction(self.path) as db:
            for cid in (101, 102):
                r.active.add(cid)
                r.checked.add(cid)
                r.chats[cid] = {"channel": True, "protected": False}
                store.read_to(db, str(cid), 0)
                db.execute("UPDATE sources SET active=1")
                for i in (1, 2):
                    m = {
                        "id": i,
                        "chat_id": cid,
                        "date": 100 + i,
                        "is_channel_post": True,
                        "can_be_saved": True,
                        "content": {"@type": "messageText", "text": {"text": f"sample {cid}/{i}"}},
                    }
                    if i == 2:
                        m["reply_to"] = {
                            "@type": "messageReplyToMessage",
                            "chat_id": cid,
                            "message_id": 1,
                        }
                    original(db, [m])
                    self.messages[cid, i] = m
            db.execute("INSERT INTO corrections VALUES('101',2,102,'it')")
        r.message = AsyncMock(side_effect=lambda cid, mid: self.messages[cid, mid])
        r.chunk = AsyncMock(return_value=b"test")
        self.feed_key = pilot.token("101", 2, 102)
        self.pick = Pick(scope="bench", key=pilot.token(self.feed_key, "it", False))

    async def test_private_exception_is_vps_only(self):
        self.r.chats[101].update(protected=True, visibility="private")
        self.messages[101, 2]["can_be_saved"] = False
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO cloud_control VALUES(1,'batch',1,1,0)")
        self.assertFalse((await self.listing(Scope(scope="bench")))["items"])
        with self.assertRaises(HTTPException):
            await self.get(self.pick)
        self.r.chunk.assert_not_called()

    async def test_benchmark_rechecks_parent_permissions(self):
        self.r.chats[101]["visibility"] = "private"
        self.messages[101, 1]["can_be_saved"] = False
        with self.assertRaises(HTTPException):
            await self.get(self.pick)
        self.r.chunk.assert_not_called()

    async def test_revocation_and_changed_label_before_fetch(self):
        item = (await self.listing(Scope(scope="bench")))["items"][0]
        with store.transaction(self.path) as db:
            db.execute("UPDATE corrections SET category='tech'")
        with self.assertRaises(HTTPException):
            await self.get(Pick(scope="bench", key=item["key"]))
        self.r.active.remove(101)
        self.assertEqual((await self.listing(Scope(scope="bench")))["items"], [])
        with self.assertRaises(HTTPException):
            await self.get(Pick(scope="feed", key=self.feed_key))

    async def test_scoped_and_revalidated(self):
        items = (await self.listing(Scope(scope="bench")))["items"]
        self.assertEqual([v["key"] for v in items], [self.pick.key])
        with self.assertRaises(HTTPException):
            await self.get(Pick(scope="bench", key=pilot.token("102", 2, 102)))
        post = await self.get(self.pick)
        self.assertIn(b"sample 101/1", post.body)
        self.assertNotIn(b"sample 102", post.body)
        self.assertNotIn(b"label", post.body)
        self.assertEqual(post.headers["cache-control"], "no-store")

        confirm = self.pick.model_copy(update={"stamp": json.loads(post.body)["stamp"]})
        await self.get(confirm)
        self.messages[101, 1]["content"]["text"]["text"] = "edited"
        with self.assertRaises(HTTPException):
            await self.get(confirm)
        self.r.checked.clear()
        self.assertFalse((await self.listing(Scope(scope="feed")))["items"])
        with self.assertRaises(HTTPException):
            await self.get(self.pick)

    async def test_skip_media_and_fail_closed(self):
        m = self.messages[101, 2]
        for flag in (
            {"can_be_saved": False},
            {"forward_info": {"origin": "other"}},
            {"self_destruct_type": {"x": 1}},
            {"edit_date": 103},
        ):
            prior = m.copy()
            m.update(flag)
            with self.assertRaises(HTTPException):
                await self.get(self.pick)
            m.clear()
            m.update(prior)
        m["content"] = {"@type": "messageVideo", "caption": {"text": "only caption"}}
        self.assertIn(b"only caption", (await self.get(self.pick)).body)
        self.r.chunk.assert_not_called()
        self.r.chats[101]["protected"] = True
        with self.assertRaises(HTTPException):
            await self.get(self.pick)

    async def test_read_post_and_revoked_album(self):
        m = self.messages[101, 2]
        m["content"] = {
            "@type": "messagePhoto",
            "photo": {
                "sizes": [
                    {"type": "x", "width": 800, "height": 600, "photo": {"id": 55, "size": 4}}
                ]
            },
        }
        self.assertIn(b"dGVzdA==", (await self.get(self.pick)).body)
        m["content"]["has_spoiler"] = True
        with self.assertRaises(HTTPException):
            await self.get(self.pick)
        m["content"].pop("has_spoiler")

        def read(*args):
            with store.transaction(self.path) as db:
                store.mark(db, "101", 2)
            return b"test"

        self.r.chunk.side_effect = read
        with self.assertRaises(HTTPException):
            await self.get(Pick(scope="feed", key=self.feed_key))

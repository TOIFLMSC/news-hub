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
    async def test_late_grant_or_parent_removal_blocks_publication(self):
        from news_hub.recommendations import Report, Version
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
        state = await endpoints["begin"](Version(version=1))
        self.assertEqual(state["vision"], 1)
        with store.transaction(self.path) as db:
            store.mark(db, "101", 1)
            db.execute("""INSERT INTO staging SELECT source,mid,revision,1,0.5,'t','it','topic'
                          FROM posts JOIN workset USING(source,mid)""")
        report = Report(
            version=1, run=state["run"], model="t", elapsed=2, peak=1, samples=0, contexts=stamps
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
        self.endpoints = {r.name: r.endpoint for r in app.routes}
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
        self.grants = self.path.with_name("vision-sources.json")
        self.grants.write_text(json.dumps([pilot.token(101)]))
        self.feed_key = pilot.token("101", 2, 102)
        self.pick = Pick(scope="bench", key=pilot.token(self.feed_key, "it", False))

    async def test_revocation_and_changed_label_before_fetch(self):
        item = (await self.listing(Scope(scope="bench")))["items"][0]
        with store.transaction(self.path) as db:
            db.execute("UPDATE corrections SET category='tech'")
        with self.assertRaises(HTTPException):
            await self.get(Pick(scope="bench", key=item["key"]))
        self.grants.unlink()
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

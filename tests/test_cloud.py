"""Public transport fixtures. No credentials, live channels or worker required."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
from fastapi import HTTPException

from news_hub import cloud, pilot, store
from news_hub.api import create_app
from news_hub.reader import original
from news_hub.recommendations import Begin, Pulse, Report, Run, Score, Scores
from news_hub.vision_source import Scope


class Queue(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "news.sqlite3"
        store.migrate(self.path)
        self.tg = SimpleNamespace(path=self.path, state="ready", call=AsyncMock(), me=1)
        app = create_app(self.path, "release", self.tg)
        self.api = {r.name: r.endpoint for r in app.routes if r.path.startswith("/worker/v2/")}
        self.config = {
            "key": "synthetic",
            "batch": "batch",
            "storage": Fernet.generate_key().decode(),
            "instructions": "topic",
        }
        self.runner = app.state.cloud = cloud.Cloud(self.path, self.tg, self.config)
        self.runner.transport = self.send
        self.calls = []
        self.msg = {
            "id": 1,
            "chat_id": 17,
            "date": 100,
            "is_channel_post": True,
            "can_be_saved": True,
            "content": {"@type": "messageText", "text": {"text": "article"}},
        }
        self.key = pilot.token("17", 1, 100)
        self.r = r = self.tg.reader_state
        r.checked.add(17)
        r.active.add(17)
        r.chats[17] = {"channel": True, "protected": False}
        r.message = AsyncMock(return_value=self.msg)
        with store.transaction(self.path) as db:
            store.read_to(db, "17", 0)
            db.execute("UPDATE sources SET active=1")
            original(db, [self.msg])
            db.execute("INSERT INTO cloud_control VALUES(1,'batch',1,1,0)")
            db.execute("""INSERT INTO calls(id,kind,month,model,started,frames,reserved,state,cost,sent)
                        VALUES('earlier','feed',strftime('%Y-%m','now'),'old',1,0,200,'ok',100,1)""")

    def send(self, credential, body):
        self.calls.append(body["model"])
        photos = len(body["input"][0]["content"]) > 1
        output = {
            "category": "science",
            "uncertain": False,
            "media_summary": "graph" if photos else "",
            "evidence": ["photo" if photos else "text"],
            "images": [{"index": 1, "facts": "graph", "illegible": False}] if photos else [],
        }
        return 200, {
            "model": body["model"],
            "status": "completed",
            "usage": {"input_tokens": 100, "output_tokens": 100, "total_tokens": 200},
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps(output)}],
                }
            ],
        }

    async def test_without_desktop_restart_claim_and_receipts(self):
        await self.runner.wave()
        with store.transaction(self.path) as db:
            self.assertEqual(pilot.stats(db)["categories"], {"science": 1})
            self.assertEqual(
                tuple(db.execute("SELECT pending,score FROM jobs").fetchone()), (1, None)
            )
            db.execute("INSERT INTO corrections VALUES('17',1,100,'it')")
            self.assertEqual(pilot.stats(db)["categories"], {"it": 1})
        self.r.vision_proofs.clear()
        resumed = cloud.Cloud(self.path, self.tg, self.config)
        resumed.transport = self.send
        await resumed.wave()
        self.assertEqual(self.calls, [cloud.TEXT])
        with self.assertRaises(HTTPException):
            await self.api["listing"](Scope(scope="feed"))
        state = await self.api["pulse"](Pulse())
        self.assertTrue(state["cloudReady"])
        with self.assertRaises(HTTPException):
            await self.api["begin"](Begin(version=1))
        stamps = state["readyStamps"]
        run = await self.api["begin"](
            Begin(version=1, prepared=stamps, generation=state["generation"])
        )
        claim = Run(version=1, run=run["run"])
        item = (await self.api["claim"](claim))["items"][0]
        self.assertEqual(item["context"]["category"], "science")
        self.assertNotIn("photos", item["context"])
        score = Score(
            lease=item["lease"], score=0.8, category="science", model="local", event="1" * 64
        )
        self.api["complete"](Scores(**claim.model_dump(), items=[score]))
        await self.api["publish"](
            Report(
                **claim.model_dump(), contexts=stamps, model="local", samples=1, elapsed=0, peak=0
            )
        )
        self.assertFalse((await self.api["pulse"](Pulse()))["cloudReady"])
        receipt = (await self.api["receipts"](cloud.Ack(ids=[])))["receipts"][0]
        self.assertEqual(set(receipt), {"profile", "request_id", "at", "tokens", "amount", "model"})
        self.assertEqual(receipt, (await self.api["receipts"](cloud.Ack(ids=[])))["receipts"][0])
        self.assertFalse(
            (await self.api["receipts"](cloud.Ack(ids=[receipt["request_id"]])))["receipts"]
        )

    async def test_budget_resume_without_resetting_other_retries(self):
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_budget SET cents=0")
        await self.runner.wave()
        self.assertFalse(self.calls)
        self.runner.retry["other"] = float("inf")
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_budget SET cents=4000,revision=revision+1")
        await self.runner.wave()
        self.assertEqual(self.calls, [cloud.TEXT])
        self.assertIn("other", self.runner.retry)

    async def test_zero_does_not_download_photos(self):
        self.msg["content"] = {
            "@type": "messagePhoto",
            "photo": {
                "sizes": [
                    {"type": "x", "width": 20, "height": 20, "photo": {"id": 55, "size": 300}}
                ]
            },
        }
        self.r.chunk = AsyncMock()
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_budget SET cents=0")
        for _ in range(2):
            self.runner.budget_retry.clear()
            await self.runner.wave()
        self.assertFalse(self.calls)
        self.r.chunk.assert_not_called()
        self.assertIn(self.key, self.runner.budget_retry)
        self.runner.budget_retry.clear()
        self.msg["forward_info"] = {"@type": "messageForwardInfo"}
        await self.runner.wave()
        self.assertTrue((await self.api["pulse"](Pulse()))["cloudReady"])
        self.assertFalse(self.calls)

    async def test_selected_channel_no_username_same_route(self):
        # TDLib supergroup channels with no username use the same feed route.
        self.r.chats[17].update(supergroup=True, group=False)
        self.assertNotIn("usernames", self.r.chats[17])
        self.msg["content"]["text"]["text"] = "caption"
        await self.runner.wave()
        self.assertEqual(self.calls, [cloud.TEXT])
        self.assertTrue((await self.api["pulse"](Pulse()))["cloudReady"])

    async def test_channel_photo_with_caption_and_parent_one_luna_request(self):
        from PIL import Image

        photo = io.BytesIO()
        Image.new("RGB", (20, 20)).save(photo, "JPEG")
        reply = {
            **self.msg,
            "id": 2,
            "date": 101,
            "reply_to": {"@type": "messageReplyToMessage", "chat_id": 17, "message_id": 1},
            "content": {
                "@type": "messagePhoto",
                "caption": {"text": "caption"},
                "photo": {
                    "sizes": [
                        {
                            "type": "x",
                            "width": 20,
                            "height": 20,
                            "photo": {"id": 55, "size": len(photo.getvalue())},
                        }
                    ]
                },
            },
        }
        self.r.message = AsyncMock(side_effect=lambda cid, mid: self.msg if mid == 1 else reply)
        self.r.chunk = AsyncMock(return_value=photo.getvalue())
        with store.transaction(self.path) as db:
            original(db, [reply])
            db.execute("UPDATE jobs SET pending=0 WHERE mid=1")
        captured = []

        def capture(key, body):
            captured.append(body)
            return self.send(key, body)

        self.runner.transport = capture
        await self.runner.wave()
        self.assertEqual(self.calls, [cloud.PHOTO])
        (body,) = captured
        text, image = body["input"][0]["content"]
        self.assertEqual(json.loads(text["text"]), {"text": "caption", "parent": "article"})
        self.assertEqual(image["type"], "input_image")
        self.assertEqual(body["reasoning"]["effort"], "medium")

    async def test_budget_and_activation_fence(self):
        with store.transaction(self.path) as db:
            db.execute("UPDATE cloud_control SET enabled=0")
        await self.runner.wave()
        with store.transaction(self.path) as db:
            db.execute("UPDATE cloud_control SET enabled=1")
            db.execute("UPDATE calls SET cost=NULL,state='unknown',reserved=40000000000")
        await self.runner.wave()
        self.assertFalse(self.calls)
        with store.transaction(self.path) as db:
            db.execute("DELETE FROM calls")
        self.assertTrue(self.runner.paused())

    async def test_inflight_revoke_blocks_use_and_retries_do_not_rebill(self):
        def revoke(*args):
            self.r.checked.clear()
            return self.send(*args)

        self.runner.transport = revoke
        await self.runner.wave()
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM cloud_topics").fetchone())
        self.r.checked.add(17)
        self.runner.retry.clear()
        await self.runner.wave()
        self.assertTrue((await self.api["pulse"](Pulse()))["cloudReady"])
        self.assertEqual(self.calls, [cloud.TEXT])

    async def test_transport_timeout_not_repeated(self):
        def timeout(*args):
            self.calls.append("attempt")
            raise TimeoutError

        self.runner.transport = timeout
        for _ in range(2):
            self.runner.retry.clear()
            await self.runner.wave()
        self.assertEqual(self.calls, ["attempt"])
        self.assertFalse((await self.api["pulse"](Pulse()))["cloudReady"])

    async def test_decline_allows_local_topic_only(self):
        self.runner.transport = lambda *_: (400, {"error": {"code": "content_policy_violation"}})
        await self.runner.wave()
        state = await self.api["pulse"](Pulse())
        self.assertTrue(state["cloudReady"])
        with store.transaction(self.path) as db:
            item = {"key": self.key}
            self.runner.attach(db, [item])
            self.assertEqual(item["context"]["local"], "refusal")
            self.assertIsNone(item["context"]["category"])

    async def test_local_parent_then_lost_paid_response_does_not_retry(self):
        self.msg["content"]["text"]["text"] = "password: example"
        await self.runner.wave()
        self.assertFalse(self.calls)
        self.msg["content"]["text"]["text"] = "new"
        self.r.vision_proofs.clear()

        def fail(*args):
            self.calls.append("lost")
            raise TimeoutError()

        self.runner.transport = fail
        for _ in range(2):
            self.runner.retry.clear()
            await self.runner.wave()
        self.assertEqual(self.calls, ["lost"])

    async def test_permanent_deletion_before_and_after_answer(self):
        def erase(*args):
            with store.transaction(self.path) as db:
                db.execute("DELETE FROM jobs")
            return self.send(*args)

        self.runner.transport = erase
        await self.runner.wave()
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cloud_cache").fetchone()[0], 0)
            self.assertEqual(len(cloud.pending_receipts(db)), 1)
            db.execute("INSERT INTO jobs(source,mid) VALUES('17',1)")
            db.execute("INSERT INTO cloud_cache VALUES('abc','def',1,X'00','17',1,NULL)")
            db.execute("DELETE FROM jobs")
            self.assertIsNone(db.execute("SELECT * FROM cloud_cache").fetchone())

    async def test_reading_parent_offline_revalidates_the_reply(self):
        reply = dict(
            self.msg,
            id=2,
            date=110,
            reply_to={"@type": "messageReplyToMessage", "chat_id": 17, "message_id": 1},
        )
        self.r.message = AsyncMock(side_effect=lambda cid, mid: self.msg if mid == 1 else reply)
        with store.transaction(self.path) as db:
            original(db, [reply])
        await self.runner.wave()
        self.assertEqual(len(self.calls), 2)
        with store.transaction(self.path) as db:
            store.read_to(db, "17", 1)
            self.assertIsNone(db.execute("SELECT 1 FROM cloud_cache").fetchone())
        await self.runner.wave()
        self.assertEqual(len(self.calls), 3)
        await self.runner.wave()
        self.assertEqual(len(self.calls), 3)
        self.assertTrue((await self.api["pulse"](Pulse()))["cloudReady"])

    def test_interrupted_reservation_is_reported_without_rebilling(self):
        from news_hub.recommendations import recover_interrupted

        with store.transaction(self.path) as db:
            db.execute("UPDATE calls SET state='pending',sent=0,cost=NULL")
        recover_interrupted(self.path)
        with store.transaction(self.path) as db:
            (receipt,) = cloud.pending_receipts(db)
            self.assertIsNone(receipt["amount"])
            self.assertEqual(
                tuple(db.execute("SELECT state,reserved FROM calls").fetchone()), ("unknown", 200)
            )

    def test_photo_sanitization(self):
        from PIL import Image

        from news_hub.vision import sanitize

        data = io.BytesIO()
        Image.new("RGB", (1025, 300)).save(data, "JPEG", exif=b"Exif\\0\\0")
        with Image.open(io.BytesIO(sanitize(data.getvalue()))) as output:
            self.assertEqual(output.width, 1024)
            self.assertNotIn("exif", output.info)

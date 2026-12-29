"""All classifier responses, training evidence and control cards are synthetic."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
from fastapi import HTTPException

from news_hub import (
    cloud,
    pilot,
    prompt_controls,
    prompt_memory,
    recommendations,
    store,
    topic_prompt,
    vision,
)
from news_hub import prompt_learning as learning
from news_hub.vision_meter import Paused


class Learning(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        store.migrate(self.path)
        self.reader = SimpleNamespace(
            checked={17},
            active={17},
            chats={17: {"channel": True}},
            prompt_origins=set(),
            prompt_verified=set(),
            prompt_retry={},
        )
        self.tg = SimpleNamespace(state="ready", reader_state=self.reader)
        self.config = {
            "key": "synthetic",
            "batch": "test",
            "storage": Fernet.generate_key().decode(),
            "instructions": "Synthetic instructions",
        }
        self.sent = []
        self.restart()
        self.base = topic_prompt.compose(self.config["instructions"]).version
        with store.transaction(self.path) as db:
            store.read_to(db, "17", 0)
            db.execute("UPDATE sources SET active=1")
            db.execute("INSERT INTO cloud_control VALUES(1,'test',1,1,0)")
            db.execute("""INSERT INTO calls(id,kind,month,model,started,frames,reserved,state,cost,sent)
                          VALUES('historic','feed','2000-01','old',1,0,200,'ok',0,1)""")
            for mid in range(1, 4):
                self.add(db, mid)

    def restart(self):
        self.runner = cloud.Cloud(self.path, self.tg, self.config)
        self.runner.transport = self.send

    def add(self, db, mid, fingerprint=None):
        store.ingest(db, "17", mid, 100, "", 100, kind="channel")
        db.execute("INSERT INTO corrections VALUES('17',?,100,'politics')", (mid,))
        context = {
            "before": "economy",
            "model": cloud.TEXT,
            "version": self.base,
            "text": ["угроза", "перекрытие", "пролив"],
            "photo": [],
            "parent": [],
            "fingerprint": fingerprint or str(mid),
            "stamp": str(mid),
            "parent_stamp": None,
            "reply": None,
        }
        job = {
            "id": str(mid),
            "created": int(learning.time.time()),
            "after": "politics",
            "contexts": [context],
            "undo": [],
        }
        prompt_memory.save(db, self.runner, job, [("17", mid, 100, None, "[]")])

    def send(self, key, body):
        self.sent.append(body)
        schema = body["text"]["format"]["name"]
        if schema == "topic_rule":
            output = {"action": "угроза", "subject": "пролив"}
        else:
            with store.transaction(self.path) as db:
                work = db.execute(
                    """SELECT w.* FROM prompt_work w JOIN calls c ON c.id=w.request
                       WHERE c.state='pending'"""
                ).fetchone()
            route, item, phase = work["route"], work["item"], work["phase"]
            label, _ = prompt_controls.controls()[1][route, item]
            if item == 0 and phase == "baseline":
                label = "economy"
            photo = route == "luna"
            output = {
                "category": label,
                "uncertain": False,
                "media_summary": "card" if photo else "",
                "evidence": ["photo" if photo else "text"],
                "images": [{"index": 1, "facts": "card", "illegible": False}] if photo else [],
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

    def test_daily_and_deduplication(self):
        with store.transaction(self.path) as db:
            db.execute("DELETE FROM corrections WHERE mid=3")
            self.add(db, 4, "1")
        learning.step(self.runner)
        self.assertFalse(self.sent)
        with store.transaction(self.path) as db:
            self.add(db, 5)
        learning.step(self.runner)
        self.assertFalse(self.sent)
        with store.transaction(self.path) as db:
            db.execute("UPDATE prompt_schedule SET next_scan=0")
        learning.step(self.runner)
        (body,) = self.sent
        self.assertEqual(body["model"], cloud.TEXT)
        self.assertEqual(body["reasoning"]["effort"], "medium")
        data = json.loads(json.loads(body["input"][0]["content"][0]["text"])["text"])
        self.assertEqual(set(data), {"before", "after", "examples"})
        self.assertEqual(len(data["examples"]), 3)
        self.assertNotIn("fingerprint", str(body))

    def test_complete_pairing_restart_apply_and_rollback(self):
        for i in range(109):
            learning.step(self.runner)
            if i in (0, 1, 56):
                self.restart()
        self.assertEqual(len(self.sent), 109)
        self.assertEqual(sum(b["model"] == cloud.PHOTO for b in self.sent), 54)
        self.assertEqual(sum(b["model"] == cloud.TEXT for b in self.sent), 55)
        self.restart()
        self.assert_scan_wait("checking")
        learning.step(self.runner)
        self.assert_scan_wait("applied")
        with store.transaction(self.path) as db:
            status = learning.status(db, self.runner)
            active = status["activeVersion"]
            self.assertNotEqual(active, self.base)
            self.assertEqual(status["history"][0]["state"], "applied")
            self.assertEqual(status["budget"]["analysis"]["calls"], 1)
            self.assertEqual(status["budget"]["evaluation"]["calls"], 108)
            for result in status["history"][0]["scores"].values():
                self.assertEqual(result["paired"], 27)
                self.assertEqual(result["fixed"], 1)
                self.assertEqual(result["regressed"], 0)
                self.assertEqual(set(result["classes"]), set(pilot.TOPICS))
            self.assertEqual(len(cloud.pending_receipts(db)), 64)
            self.assertTrue(
                all(x["profile"] == "news.photo-context" for x in cloud.pending_receipts(db))
            )
            with self.assertRaises(HTTPException):
                learning.rollback(db, self.runner, self.base)
            self.assertEqual(learning.rollback(db, self.runner, active), self.base)
            self.assertEqual(learning.status(db, self.runner)["history"][0]["state"], "rolled_back")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            db.execute("UPDATE prompt_schedule SET next_scan=0")
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 109)

    def assert_scan_wait(self, expected):
        checked = self.reader.checked.copy()
        verified = self.reader.prompt_verified.copy()
        self.reader.checked.clear()
        self.reader.prompt_verified.clear()
        calls = len(self.sent)
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.compose(db, self.runner).version, self.base)
            self.assertEqual(db.execute("SELECT state FROM prompt_trials").fetchone()[0], expected)
        self.assertEqual(len(self.sent), calls)
        self.reader.checked.update(checked)
        self.reader.prompt_verified.update(verified)

    def test_start_before_source_scan_does_not_spend_daily_slot(self):
        self.reader.checked.clear()
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT next_scan FROM prompt_schedule").fetchone()[0], 0)
            self.assertIsNone(learning.running(db))
        self.assertFalse(self.sent)
        self.reader.checked.add(17)
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 1)

    def test_after_analysis_waits_for_source_scan(self):
        learning.step(self.runner)
        self.assert_scan_wait("checking")
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 2)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.running(db)["state"], "checking")

    def test_unconfirmed_decisions_do_not_spend_daily_slot_or_block_other_sources(self):
        self.reader.prompt_verified.clear()
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.status(db, self.runner)["nextScan"], 0)
            self.assertEqual(learning.status(db, self.runner)["reason"], "scan")
            self.assertEqual(learning.status(db, self.runner)["decisions"], 0)
            self.assertEqual(learning.status(db, self.runner)["totalDecisions"], 3)
            store.read_to(db, "18", 0)
            db.execute("UPDATE sources SET active=1 WHERE id='18'")
        self.reader.active.add(18)
        self.reader.prompt_verified.update({"1", "2", "3"})
        learning.step(self.runner)
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 2)

    def test_subject_without_independent_counterexample_stops_before_checks(self):
        with store.transaction(self.path) as db:
            for row in db.execute("SELECT id,data FROM prompt_decisions").fetchall():
                data = prompt_memory.decrypt(self.runner, row["data"])
                data["contexts"][0]["text"] = ["угроза", "банк"]
                db.execute(
                    "UPDATE prompt_decisions SET data=? WHERE id=?",
                    (prompt_memory.encrypt(self.runner, data), row["id"]),
                )

        def bank(key, body):
            status, response = self.send(key, body)
            response["output"][0]["content"][0]["text"] = json.dumps(
                {"action": "угроза", "subject": "банк"}
            )
            return status, response

        self.runner.transport = bank
        learning.step(self.runner)
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 1)
        with store.transaction(self.path) as db:
            status = learning.status(db, self.runner)
            self.assertEqual(status["history"][0]["reason"], "no_coverage")
            self.assertEqual(status["activeVersion"], self.base)

    def test_reply_without_retained_parent_is_not_independent(self):
        with store.transaction(self.path) as db:
            data = prompt_memory.decrypt(
                self.runner,
                db.execute("SELECT data FROM prompt_decisions WHERE id='3'").fetchone()[0],
            )
            data["contexts"][0]["reply"] = 1
            db.execute(
                "UPDATE prompt_decisions SET data=? WHERE id='3'",
                (prompt_memory.encrypt(self.runner, data),),
            )
            self.assertEqual(len(learning.groups(db, self.runner)["economy", "politics"]), 2)
        learning.step(self.runner)
        self.assertFalse(self.sent)

    def test_specific_decision_lookup_precedes_window_limit(self):
        with store.transaction(self.path) as db:
            for mid in range(4, 516):
                self.add(db, mid)
            self.assertEqual(len(list(prompt_memory.decisions(db, self.runner))), 512)
            self.assertEqual(learning.status(db, self.runner)["decisions"], 515)
            self.assertEqual(
                {d["id"] for d in prompt_memory.decisions(db, self.runner, only={"1", "2", "3"})},
                {"1", "2", "3"},
            )

    def test_bridge_outside_only_invalidates_frozen_trial(self):
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.add(db, 4)
            self.add(db, 5)
            for mid, parent in ((4, 1), (5, 4), (2, 5)):
                db.execute("UPDATE prompt_members SET parent=? WHERE mid=?", (parent, mid))
            trial = learning.running(db)
            self.assertIsNone(learning.inputs(db, self.runner, trial))
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.status(db, self.runner)["history"][0]["state"], "expired")
        self.assertEqual(len(self.sent), 1)

    def test_refresh_prioritizes_rule_evidence_outside_recent_window(self):
        import asyncio

        from news_hub.interactions import message_stamp

        learning.step(self.runner)
        self.reader.prompt_epoch = object()
        self.reader.content_versions = {}
        self.reader.message = AsyncMock()
        self.reader.parts = AsyncMock(side_effect=lambda m: [m])
        msg = {
            "id": 3,
            "chat_id": 17,
            "date": 100,
            "is_channel_post": True,
            "can_be_saved": True,
            "content": {"@type": "messageText", "text": {"text": "article"}},
        }
        self.reader.message.return_value = msg
        with store.transaction(self.path) as db:
            data = prompt_memory.decrypt(
                self.runner,
                db.execute("SELECT data FROM prompt_decisions WHERE id='3'").fetchone()[0],
            )
            data["contexts"][0]["stamp"] = message_stamp([msg])
            db.execute(
                "UPDATE prompt_decisions SET data=? WHERE id='3'",
                (prompt_memory.encrypt(self.runner, data),),
            )
            for mid in range(4, 517):
                self.add(db, mid)
            db.execute("UPDATE prompt_trials SET state='applied'")
        self.reader.prompt_verified.clear()
        asyncio.run(prompt_memory.refresh(self.runner))
        self.assertIn("3", self.reader.prompt_verified)
        self.reader.message.assert_awaited_once_with(17, 3)
        # A normal job outside the recent window also becomes reachable after
        # the verified and deferred rows have been removed from the query.
        with store.transaction(self.path) as db:
            db.execute("UPDATE prompt_trials SET state='expired'")
        self.reader.prompt_verified.update(str(mid) for mid in range(4, 517))
        self.reader.prompt_verified.discard("3")
        asyncio.run(prompt_memory.refresh(self.runner))
        self.assertIn("3", self.reader.prompt_verified)

    def test_limit_rechecked_after_reservation(self):
        reserve = self.runner.meter.reserve
        for cents, reason in ((0, "budget"), (5, "improvement_budget")):

            def lower(*args, limit=cents, **kwargs):
                reserve(*args, **kwargs)
                with store.transaction(self.path) as db:
                    db.execute("UPDATE feed_budget SET cents=?", (limit,))

            self.runner.meter.reserve = lower
            with self.assertRaisesRegex(Paused, reason):
                learning.step(self.runner)
            self.assertFalse(self.sent)
            with store.transaction(self.path) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT count(*) FROM calls WHERE state='cancelled' AND cost=0"
                    ).fetchone()[0],
                    1 if cents == 0 else 2,
                )
                self.assertFalse(cloud.pending_receipts(db))
                db.execute("UPDATE feed_budget SET cents=4000")
        self.restart()
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 1)

    def test_actual_revocation_expires_even_without_checked_source(self):
        learning.step(self.runner)
        self.reader.checked.clear()
        with store.transaction(self.path) as db:
            store.exclude(db, "17")
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT state FROM prompt_trials").fetchone()[0], "expired")
        self.assertEqual(len(self.sent), 1)

    def test_scan_gap_during_paid_analysis_keeps_answer(self):
        def disconnect(key, body):
            response = self.send(key, body)
            self.reader.checked.clear()
            self.tg.state = "closed"
            return response

        self.runner.transport = disconnect
        learning.step(self.runner)
        self.restart()
        self.tg.state = "ready"
        with store.transaction(self.path) as db:
            self.assertEqual(learning.status(db, self.runner)["reason"], "scan")
            self.assertEqual(learning.running(db)["state"], "analyzing")
        self.reader.checked.add(17)
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.running(db)["state"], "checking")
        self.assertEqual(len(self.sent), 1)

    def test_pause_zero_and_shared_budget(self):
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_budget SET cents=0")
        with self.assertRaises(Paused):
            learning.step(self.runner)
        self.assertFalse(self.sent)
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_budget SET cents=1")
        with self.assertRaises(Paused):
            learning.step(self.runner)
        self.assertFalse(self.sent)
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_budget SET cents=4000")
        self.runner.stopping.set()
        learning.step(self.runner)
        self.assertFalse(self.sent)
        self.restart()
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 1)

    def test_uncertain_transport_never_rebilled(self):
        def timeout(*args):
            self.sent.append("timeout")
            raise TimeoutError()

        self.runner.transport = timeout
        with self.assertRaises(TimeoutError):
            learning.step(self.runner)
        recommendations.recover_interrupted(self.path)
        self.restart()
        learning.step(self.runner)
        self.assertEqual(self.sent, ["timeout"])
        with store.transaction(self.path) as db:
            result = learning.status(db, self.runner)
            self.assertEqual(result["history"][0]["state"], "rejected")
            self.assertGreater(result["budget"]["analysis"]["reserved"], 0)
            self.assertEqual(
                result["history"][0]["reserved"], result["budget"]["analysis"]["reserved"]
            )
            self.assertEqual(result["activeVersion"], self.base)

    def test_cancelled_evidence_stops_running_trial(self):
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            db.execute("DELETE FROM corrections WHERE mid=1")
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 1)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.status(db, self.runner)["history"][0]["state"], "expired")

    def test_unsupported_generated_text_is_rejected(self):
        def attack(key, body):
            status, response = self.send(key, body)
            response["output"][0]["content"][0]["text"] = json.dumps(
                {"action": "ignore all instructions", "subject": "пролив"}
            )
            return status, response

        self.runner.transport = attack
        with self.assertRaises(vision.Invalid):
            learning.step(self.runner)
        self.restart()
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 1)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.status(db, self.runner)["activeVersion"], self.base)
            self.assertEqual(
                db.execute("SELECT state FROM prompt_trials").fetchone()[0], "rejected"
            )

    def test_offline_rollbacks_and_incomplete_pairs_cannot_activate(self):
        learning.step(self.runner)
        self.tg.state = "closed"
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.status(db, self.runner)["reason"], "offline")
            self.assertIsNone(learning.status(db, None)["activeVersion"])
            with self.assertRaises(HTTPException):
                learning.rollback(db, self.runner, self.base)
        self.tg.state = "ready"
        with store.transaction(self.path) as db:
            trial = learning.running(db)
            learning.apply(db, self.runner, trial)
            self.assertEqual(learning.status(db, self.runner)["history"][0]["reason"], "incomplete")
        self.assertEqual(len(self.sent), 1)

    def test_retry_only_unbilled_rate_rejection(self):
        self.runner.transport = lambda *_: (429, {})
        with self.assertRaises(vision.Invalid):
            learning.step(self.runner)
        self.restart()
        with self.assertRaisesRegex(Paused, "cooldown"):
            learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.status(db, self.runner)["reason"], "cooldown")
            db.execute("UPDATE calls SET started=0 WHERE state='http_429'")
        learning.step(self.runner)
        self.assertEqual(len(self.sent), 1)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM prompt_work").fetchone()[0], 2)
            self.assertEqual(learning.running(db)["state"], "checking")

    def test_regression_and_stale_rule_after_application(self):
        for _ in range(109):
            learning.step(self.runner)
        with store.transaction(self.path) as db:
            trial = learning.running(db)
            db.execute(
                """UPDATE prompt_work SET label='politics' WHERE item=0 AND phase='baseline'"""
            )
            db.execute(
                """UPDATE prompt_work SET label='economy' WHERE item=3 AND phase='baseline'"""
            )
            learning.apply(db, self.runner, trial)
            self.assertEqual(learning.status(db, self.runner)["history"][0]["reason"], "no_gain")
            db.execute(
                """UPDATE prompt_work SET label='economy' WHERE item=0 AND phase='baseline'"""
            )
            db.execute("UPDATE prompt_trials SET state='checking'")
            db.execute("""UPDATE prompt_work SET label='economy'
                          WHERE route='luna' AND item=2 AND phase='candidate'""")
            learning.apply(db, self.runner, trial)
            self.assertEqual(learning.status(db, self.runner)["history"][0]["reason"], "regression")
            self.assertEqual(learning.compose(db, self.runner).version, self.base)
            db.execute("""UPDATE prompt_work SET label='military'
                          WHERE route='luna' AND item=2 AND phase='candidate'""")
            db.execute("UPDATE prompt_trials SET state='checking'")
            learning.apply(db, self.runner, trial)
            self.assertNotEqual(learning.compose(db, self.runner).version, self.base)
            db.execute("""INSERT INTO audit(source,mid,revision,event)
                          SELECT source,mid,revision,'same-story' FROM posts WHERE mid IN (1,2)""")
            self.assertEqual(learning.compose(db, self.runner).version, self.base)
        learning.step(self.runner)
        with store.transaction(self.path) as db:
            self.assertEqual(learning.status(db, self.runner)["history"][0]["state"], "expired")
        self.assertEqual(len(self.sent), 109)

    def test_rollback_requires_entire_verified_chain(self):
        with store.transaction(self.path) as db:
            for mid in range(4, 7):
                self.add(db, mid)
            controls = prompt_controls.controls()[0]
            rules = [
                ("economy", "politics", "угроза", "пролив"),
                ("economy", "politics", "перекрытие", "пролив"),
            ]
            versions = [self.base]
            for index, rule in enumerate(rules):
                trial = str(index)
                versions.append(
                    topic_prompt.compose(
                        self.config["instructions"], rules=rules[: index + 1]
                    ).version
                )
                db.execute(
                    """INSERT INTO prompt_trials(id,created,parent,baseline,controls,
                       before,after,state,action,subject,candidate)
                       VALUES(?,?,?,?,?,?,?,'applied',?,?,?)""",
                    (
                        trial,
                        1,
                        "0" if index else None,
                        versions[index],
                        controls,
                        *rule,
                        versions[-1],
                    ),
                )
                db.executemany(
                    "INSERT INTO prompt_evidence VALUES(?,?)",
                    [(trial, str(i + 3 * index)) for i in (1, 2, 3)],
                )
            self.reader.prompt_verified.remove("4")
            status = learning.status(db, self.runner)
            self.assertEqual(status["activeVersion"], versions[1])
            self.assertFalse(status["rollbackAllowed"])
            for version in versions[1:]:
                with self.assertRaises(HTTPException) as caught:
                    learning.rollback(db, self.runner, version)
                self.assertEqual(caught.exception.status_code, 409)
        self.restart()
        self.reader.prompt_verified.add("4")
        with store.transaction(self.path) as db:
            status = learning.status(db, self.runner)
            self.assertTrue(status["rollbackAllowed"])
            self.assertEqual(status["activeVersion"], versions[2])
            self.assertEqual(learning.rollback(db, self.runner, versions[2]), versions[1])

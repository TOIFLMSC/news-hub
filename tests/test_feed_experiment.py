"""No network, real messages, model weights or external actions."""

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from news_hub import experiment, feed_pilot, pilot, store
from news_hub.api import Decision, create_app
from news_hub.reader import original


def message(mid, text, link=None):
    entities = (
        []
        if not link
        else [{"offset": 0, "length": 1, "type": {"@type": "textEntityTypeTextUrl", "url": link}}]
    )
    return {
        "chat_id": 17,
        "id": mid,
        "date": mid,
        "is_channel_post": True,
        "can_be_saved": True,
        "content": {"@type": "messageText", "text": {"text": text, "entities": entities}},
    }


def publish(db, invert=False):
    at = int(time.time())
    db.execute("UPDATE feed_plan SET run_at=?", (at,))
    db.execute("UPDATE jobs SET pending=1")
    version = pilot.config(db)["version"]
    batch = store.claim(db, semantic=True)["items"]
    experiment.enrich(db, batch)
    for i, item in enumerate(batch):
        score = 0.8 if (i % 2 == 0) != invert else 0.2
        shadow = {
            "version": experiment.RULES,
            "profile": "c" * 64,
            "at": item["shadowAt"],
            "b": 1 - score,
            "b0": score,
            "channel": 0.5,
            "tfidf": 0.55,
            "recent": 1 - score,
            "neighbors": 0.45,
            "mode": "neighbors",
            "eligible": True,
            "likes": 4,
            "dislikes": 4,
            "facts": 8,
            "near": None,
        }
        row = SimpleNamespace(
            lease=item["lease"],
            score=score,
            event=item["key"],
            model="example",
            category="tech",
            shadow=shadow,
            ad=False,
        )
        if not pilot.stage(db, row, version):
            raise AssertionError
    if not pilot.publish(db, version, "example", 0, 1, 0):
        raise AssertionError


class FeedExperiment(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.sqlite"
        store.migrate(self.path)
        store.migrate(self.path)
        with store.transaction(self.path) as db:
            store.read_to(db, "17", 0)
            db.execute("UPDATE sources SET active=1 WHERE id='17'")
            for n in range(1, 21):
                original(db, [message(n, f"пост {n}")])
            publish(db)
        app = create_app(self.path, "synthetic")
        self.routes = {r.path: r.endpoint for r in app.routes}
        self.timeline = self.routes["/api/timeline"]
        self.report = self.routes["/api/feed/report"]
        self.answer = self.routes["/api/feed/answer"]

    async def test_blind_sample_is_stable_and_weighted_away_from_training(self):
        page = await self.timeline(mode="review", task="check")
        self.assertEqual(page["progress"]["total"], 8)
        m = page["items"][0]
        self.assertNotIn("score", m)
        self.assertNotIn("label", m)
        self.assertEqual(page, await self.timeline(mode="review", task="check"))
        yes = feed_pilot.Answer(
            question=m["question"], answer="yes", important=True, stamp=m["menuStamp"]
        )
        self.assertEqual(await self.answer(yes), await self.answer(yes))
        with self.assertRaises(HTTPException):
            await self.answer(yes.model_copy(update={"important": False}))
        with store.transaction(self.path) as db:
            groups = db.execute(
                "SELECT arm,size,taken,count(*) FROM feed_questions GROUP BY arm"
            ).fetchall()
            self.assertEqual([tuple(r) for r in groups], [(0, 10, 4, 4), (1, 10, 4, 4)])
            self.assertFalse(db.execute("SELECT 1 FROM ratings").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM feed_reads").fetchone())
            before = [tuple(r) for r in db.execute("SELECT * FROM feed_first")]
            publish(db, True)
            self.assertEqual(before, [tuple(r) for r in db.execute("SELECT * FROM feed_first")])
        self.assertFalse((await self.report())["canStart"])

    async def test_help_preserves_both_lists_and_counts_once(self):
        before = await self.timeline(mode="selected")
        m = (await self.timeline(mode="review", task="help"))["items"][0]
        vote = feed_pilot.Answer(question=m["question"], answer="yes")
        await self.answer(vote)
        await self.answer(vote)
        self.assertEqual(len(before["items"]), len((await self.timeline(mode="selected"))["items"]))
        all_rows = (await self.timeline())["items"]
        row = next(r for r in all_rows if r["mid"] == m["mid"])
        self.assertEqual(row["label"], "like")
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ratings").fetchone()[0], 1)
            self.assertFalse(db.execute("SELECT 1 FROM selected_reads").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM feed_reads").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 20)
        await self.routes["/api/decision"](
            Decision(
                mode="all",
                source="17",
                mid=row["mid"],
                revision=row["revision"],
                proof=row["proof"],
                stamp=row["menuStamp"],
                label="seen",
            )
        )
        self.assertEqual((await self.report())["votes"], {})

    async def test_old_worker_cannot_start_cycle_with_guarded_vote(self):
        m = (await self.timeline(mode="review", task="help"))["items"][0]
        await self.answer(feed_pilot.Answer(question=m["question"], answer="yes"))
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_plan SET started=unixepoch()-15*86400")
            self.assertTrue(
                db.execute("SELECT 1 FROM feed_guard WHERE details IS NOT NULL").fetchone()
            )
            feed_pilot.control(db, feed_pilot.Control(action="rollback"), None)
            feed_pilot.threshold(db, 0.6)
            feed_pilot.control(db, feed_pilot.Control(action="resume"), None)
            with patch.object(experiment, "stage", return_value=None):
                publish(db)
            self.assertIsNone(feed_pilot.plan(db)["started"])
            self.assertFalse(db.execute("SELECT 1 FROM feed_scores").fetchone())
            publish(db)
            self.assertTrue(feed_pilot.plan(db)["started"])

    async def test_edited_or_revoked_question_fails_closed(self):
        for revoke in (False, True):
            q = (await self.timeline(mode="review", task="check"))["items"][0]
            with store.transaction(self.path) as db:
                if revoke:
                    db.execute("UPDATE sources SET active=0")
                else:
                    db.execute("UPDATE posts SET revision=999 WHERE mid=?", (q["mid"],))
            with self.assertRaises(HTTPException):
                await self.answer(feed_pilot.Answer(question=q["question"], answer="yes"))
            with store.transaction(self.path) as db:
                self.assertFalse(db.execute("SELECT 1 FROM ratings").fetchone())

    async def test_selected_read_independent_and_anchor(self):
        get = self.routes["/api/feed/anchor"]
        rows = (await self.timeline(mode="selected"))["items"]
        m = rows[3]
        await get(
            feed_pilot.Anchor(
                mode="selected", source=m["source"], mid=m["mid"], revision=m["revision"]
            )
        )
        self.assertEqual(
            (await self.timeline(mode="selected", resume=True))["items"][0]["mid"], m["mid"]
        )
        await self.routes["/api/decision"](
            Decision(
                mode="selected",
                source="17",
                mid=m["mid"],
                revision=m["revision"],
                proof=m["proof"],
                stamp=m["menuStamp"],
                label="seen",
            )
        )
        self.assertEqual(len((await self.timeline(mode="selected"))["items"]), 9)
        self.assertEqual(
            len((await self.timeline(mode="selected", include_read=True))["items"]), 10
        )
        self.assertEqual(len((await self.timeline())["items"]), 20)
        self.assertEqual((await self.report())["votes"], {"neutral": 1})

    async def test_only_exact_duplicates_fold(self):
        with store.transaction(self.path) as db:
            for mid, text, url in [
                (21, "Да  7", "https://example.org/A"),
                (22, "ДА 7", "https://example.org/A"),
                (23, "Да 7", "https://example.org/a"),
                (24, "Да 8", "https://example.org/A"),
            ]:
                original(db, [message(mid, text, url)])
            db.execute("UPDATE jobs SET score=.75 WHERE mid>20")
            rows = pilot.page(db, "selected", "all", (-1, "", -1), fold=True)[0]
            self.assertEqual(len(rows), 13)
            self.assertEqual(len(pilot.page(db, "all", "all", (-1, "", -1), limit=30)[0]), 24)
        copies = await self.timeline(mode="selected", copies_of=pilot.token("17", 21)[:16])
        self.assertEqual([m["mid"] for m in copies["items"]], ["22"])

    async def test_rollback_keeps_profile_and_old_messages(self):
        await self.routes["/api/feed/control"](feed_pilot.Control(action="rollback"))
        self.assertEqual(len((await self.timeline())["items"]), 20)
        with store.transaction(self.path) as db:
            items = [{"lease": "example"}]
            experiment.enrich(db, items)
            self.assertNotIn("shadowAt", items[0])
            self.assertEqual(db.execute("SELECT count(*) FROM feed_first").fetchone()[0], 20)

    def test_bounds(self):
        rows = [
            {
                "familiar": False,
                "task": "window",
                "size": 1,
                "taken": 1,
                "b": x,
                "answer": a,
                "unavailable": False,
                "important": False,
            }
            for x, a in [(1, "yes")] * 4 + [(None, "yes"), (0, None)]
        ]
        m = feed_pilot.quality(rows, "b")
        self.assertAlmostEqual(m["low"], 4 / 6)
        self.assertAlmostEqual(m["high"], 4 / 5)

    def test_time_unknown_is_not_zero(self):
        rows = [
            {
                "arm": arm,
                "started": n * 86400,
                "sources": "a",
                "total": 12,
                "media": 1,
                "finished": 1,
                "remaining": 0,
                "invalid": False,
                "responded": True,
                "seconds": seconds,
                "support": 0,
                "catchup": 0,
                "external": 0,
            }
            for n, (arm, seconds) in enumerate([("all", 1200), ("A", 1140), ("B", 720)])
        ]
        rows[-1]["support"] = 120
        self.assertAlmostEqual(feed_pilot.summarize(rows)["total"], 0.30)
        rows[-1]["external"] = None
        m = feed_pilot.summarize(rows)
        self.assertIsNone(m["total"])
        self.assertEqual(m["reasons"], {"external": 1})
        self.assertAlmostEqual(m["reading"], 0.40)
        rows[-1]["external"] = 360
        self.assertEqual(feed_pilot.summarize(rows)["total"], 0)
        self.assertEqual(feed_pilot.summarize(rows)["seconds"]["B"]["catchup"], 0)
        for field, value, reason in (
            ("remaining", 1, "unread"),
            ("remaining", -1, "interval"),
            ("invalid", True, "cancelled"),
            ("finished", None, "unfinished"),
            ("sources", "b", "mismatch"),
            ("responded", False, "pending"),
        ):
            sample = [*rows[:2], dict(rows[-1], **{field: value})]
            self.assertEqual(feed_pilot.summarize(sample)["reasons"], {reason: 1})

    async def test_window_effort_excluded_from_regular_support(self):
        from news_hub.recommendations import Timing

        with store.transaction(self.path) as db:
            db.execute("""INSERT INTO feed_trials(id,sequence,arm,started,total)
                VALUES('trial',0,'B',unixepoch()-500,4)""")
            for task in ("window", "full"):
                feed_pilot.timing(db, Timing(task=task, mode="review", trial="trial", seconds=30))
            self.assertEqual(feed_pilot.latest(db)["support"], 0)
            feed_pilot.timing(db, Timing(task="help", mode="review", trial="trial", seconds=15))
            self.assertEqual(feed_pilot.latest(db)["support"], 15)
            self.assertEqual(feed_pilot.report(db, None)["sections"], [])
            db.execute("UPDATE feed_trials SET invalid=1")
        sections = (await self.report())["sections"]
        self.assertIn("разбор окон 30 с", str(sections))
        self.assertIn("помощь 15 с", str(sections))
        self.assertNotIn("trial", str(sections))

    async def test_trial_snapshot_and_mode(self):
        with patch.object(feed_pilot, "study", return_value={"ready": True}):
            for i, expected in enumerate(["all", "A", "B"]):
                with store.transaction(self.path) as db:
                    db.execute("UPDATE feed_plan SET trial_after=0")
                    start = int(time.time()) + 2 * i
                    db.execute("UPDATE feed_arrivals SET arrived=?", (start,))
                    feed_pilot.start_trial(db, None, start)
                    t = feed_pilot.latest(db)
                    self.assertEqual(t["arm"], expected)
                mode = "all" if expected == "all" else "selected"
                result = await self.timeline(mode=mode, trial=t["id"])
                self.assertEqual(len(result["items"]), 20 if mode == "all" else 10)
                if expected == "B":
                    self.assertEqual(result["items"][0]["mid"], "2")
                with self.assertRaises(HTTPException):
                    await self.timeline(mode="missed", trial=t["id"])
                with store.transaction(self.path) as db:
                    db.execute("UPDATE feed_trials SET invalid=1")
                    db.execute("DELETE FROM feed_cohort")

    async def test_bound_cursor_wrong_filter_and_new_generation(self):
        page = await self.timeline(mode="selected", batch=4)
        self.assertTrue(page["next"])
        nxt = await self.timeline(mode="selected", batch=4, cursor=page["next"])
        self.assertFalse({m["mid"] for m in nxt["items"]} & {m["mid"] for m in page["items"]})
        for args in (
            {"mode": "all"},
            {"mode": "selected", "category": "tech"},
            {"mode": "selected", "include_read": True},
        ):
            with self.assertRaises(HTTPException):
                await self.timeline(cursor=page["next"], **args)
        with store.transaction(self.path) as db:
            publish(db, True)
        with self.assertRaises(HTTPException):
            await self.timeline(mode="selected", cursor=page["next"])

    async def test_pinned_teaching_score_and_immutable_first(self):
        m = (await self.timeline(mode="review", task="help"))["items"][0]
        key = ("17", int(m["mid"]))

        def score(db):
            return db.execute("SELECT score FROM jobs WHERE source=? AND mid=?", key).fetchone()[0]

        with store.transaction(self.path) as db:
            before = score(db)
        await self.answer(feed_pilot.Answer(question=m["question"], answer="yes"))
        with store.transaction(self.path) as db:
            publish(db, True)
            self.assertEqual(score(db), before)
            row = pilot.examples(db, True, 0)[0]
            info = pilot.identity(row)
            self.assertEqual(info["feedbackOrigin"], "help")
            self.assertIn(info["key"], pilot.manifest(db))
            self.assertTrue(info["ratedAt"])
            store.rate(db, *key, None, preserve=True)
            self.assertFalse(experiment.retained(db, key))

    def test_window_registered_at_intake_no_prediction_required(self):
        now = int(time.time())
        day = now // 86400 - 1
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_plan SET started=?", ((day - 8) * 86400,))
            db.execute("UPDATE feed_arrivals SET arrived=?", (day * 86400 + 7 * 3600,))
            db.execute("DELETE FROM audit WHERE mid=3")
            db.execute("DELETE FROM posts WHERE mid=4")
            feed_pilot.reserve(db, day, "window", None, now)
            feed_pilot.reserve(db, day, "window", None, now)
            rows = db.execute(
                "SELECT mid FROM feed_questions WHERE task='window' ORDER BY rowid"
            ).fetchall()
            self.assertEqual([x[0] for x in rows], list(range(1, 9)))
            self.assertEqual(feed_pilot.study(db, now)["windowCount"], 0)

    def window_fixture(self, db):
        now = int(time.time())
        day = now // 86400 - 1
        db.execute("UPDATE feed_plan SET started=?", ((day - 8) * 86400,))
        db.execute("UPDATE feed_arrivals SET arrived=?", (day * 86400 + 7 * 3600,))
        db.execute("UPDATE audit SET score=.8,created=?", (day * 86400 + 8 * 3600,))
        db.execute("UPDATE feed_first SET details=json_set(details,'$.b',.9)")
        feed_pilot.reserve(db, day, "window", None, now)
        db.execute("""UPDATE feed_questions SET answer='yes',role='new',important=0,
                      shown=unixepoch(),answered=unixepoch() WHERE task='window'""")
        return feed_pilot.take(db, "check", None)[1]

    def test_card_coverage_after_exact_folding(self):
        with store.transaction(self.path) as db:
            p = self.window_fixture(db)
            db.execute("UPDATE feed_first SET fact='copy' WHERE mid IN (1,2)")
            db.execute("""UPDATE feed_questions SET role='update',
                parent=(SELECT id FROM feed_questions WHERE mid=1) WHERE mid=2""")
            feed_pilot.control(db, feed_pilot.Control(action="confirm", day=p["day"]), None)
            result = feed_pilot.study(db, int(time.time()))
            self.assertEqual(result["scored"]["hit"], 8)
            self.assertEqual(result["windows"]["hit"], 7)
            self.assertEqual(result["sameVolume"]["hit"], 7)
            self.assertEqual(result["sameVolumeA"]["hit"], 7)
            self.assertEqual(result["fullA"]["hit"], 8)
            self.assertEqual(result["missedUpdates"], 1)
            self.assertEqual(result["lossReasons"], {"copy": 1})
            self.assertEqual(result["events"]["b"], 7)
            self.assertEqual(result["events"]["total"], 7)
            db.execute("UPDATE audit SET score=.2 WHERE mid=8")
            self.assertEqual(feed_pilot.study(db, int(time.time()))["sameVolume"]["hit"], 7)

    def test_return_to_finalized_window(self):
        with store.transaction(self.path) as db:
            self.window_fixture(db)
            today = int(time.time()) // experiment.DAY
            db.execute("UPDATE feed_plan SET started=?", ((today - 8) * experiment.DAY,))
            db.execute("UPDATE feed_questions SET day=?", (today,))
            _, p = feed_pilot.take(db, "check", None)
            feed_pilot.control(db, feed_pilot.Control(action="confirm", day=p["day"]), None)
            _, p = feed_pilot.take(db, "check", None)
            self.assertFalse(p["needsConfirmation"])
            self.assertNotIn("summary", p)

    def test_blind_until_window_closed_and_skip_preserves_post_results(self):
        with store.transaction(self.path) as db:
            p = self.window_fixture(db)
            db.execute("UPDATE feed_first SET details=json_set(details,'$.b',.1)")
            report = feed_pilot.report(db, None)
            self.assertEqual(report["study"]["cards"], {"A": 0, "b": 0})
            self.assertNotIn("основных карточек", str(report["sections"]))
            skip = feed_pilot.Control(action="skip_window", day=p["day"])
            feed_pilot.control(db, skip, None)
            feed_pilot.control(db, skip, None)
            data = feed_pilot.report(db, None)["study"]
            self.assertEqual(data["cards"], {"A": 8, "b": 0})
            self.assertIsNone(data["events"])
            self.assertIsNone(data["missedUpdates"])
            self.assertFalse(data["ready"])
            self.assertFalse(feed_pilot.take(db, "check", None)[1]["window"])
            with self.assertRaises(HTTPException):
                feed_pilot.control(db, feed_pilot.Control(action="confirm", day=p["day"]), None)

    async def test_legacy_confirmation_validates_original_and_permissions(self):
        with store.transaction(self.path) as db:
            p = self.window_fixture(db)
            db.execute("UPDATE sources SET active=0")
        item = feed_pilot.Control(action="confirm", day=p["day"])
        for _ in range(2):
            with self.assertRaises(HTTPException):
                await self.routes["/api/feed/control"](item)
            with store.transaction(self.path) as db:
                self.assertFalse(db.execute("SELECT 1 FROM feed_confirmed").fetchone())
                db.execute("UPDATE sources SET active=1")
                db.execute("DELETE FROM posts WHERE mid=1")

    def test_no_running_scores_while_last_control_still_blind(self):
        with store.transaction(self.path) as db:
            feed_pilot.take(db, "check", None)
            db.execute("""UPDATE feed_questions SET answer='yes',important=0 WHERE task='check'
                AND rowid<>(SELECT max(rowid) FROM feed_questions WHERE task='check')""")
            self.assertEqual(feed_pilot.report(db, None)["study"]["random"]["A"]["reviewed"], 0)
            db.execute(
                "UPDATE feed_questions SET shown=unixepoch() WHERE task='check' AND answer IS NULL"
            )
            later = int(time.time()) + experiment.DAY
            self.assertEqual(feed_pilot.study(db, later)["random"]["A"]["reviewed"], 0)
            db.execute("UPDATE feed_questions SET answer='yes',important=0 WHERE task='check'")
            self.assertGreater(feed_pilot.report(db, None)["study"]["random"]["A"]["reviewed"], 0)

    def test_threshold_replay_is_paired_weighted_blind_and_observational(self):
        now = int(time.time())
        start = (now // experiment.DAY - 1) * experiment.DAY
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_plan SET started=?,threshold=.50", (start,))
            db.execute("UPDATE audit SET created=?,score=.5", (start + 10,))
            db.execute("""UPDATE feed_first SET details=json_set(details,'$.b',
                CASE mid WHEN 1 THEN .45 WHEN 2 THEN .499999 ELSE .55 END,
                '$.eligible',mid!=3)""")
            db.execute(
                """INSERT INTO feed_questions(id,day,task,source,mid,revision,size,taken,
                    shown,answered,answer,important,familiar,unavailable)
                SELECT lower(hex(randomblob(16))),?,'check',source,mid,revision,
                    CASE WHEN mid=1 THEN 90 ELSE 10 END,4,?,?,CASE
                    WHEN mid=2 THEN 'no' WHEN mid=5 THEN 'skip' WHEN mid=8 THEN NULL ELSE 'yes' END,
                    0,mid=6,mid=7 FROM audit WHERE mid<=8""",
                (now // experiment.DAY, start + experiment.DAY, start + experiment.DAY),
            )
            self.assertEqual(feed_pilot.report(db, None)["study"]["sensitivity"], [])
            db.execute("UPDATE feed_questions SET answer='skip' WHERE mid=8")
            report = feed_pilot.report(db, None)
            values = report["study"]["sensitivity"]
            self.assertEqual([x["threshold"] for x in values], [0.45, 0.50, 0.55])
            self.assertIn("Порог 0,50 (текущий)", str(report["sections"]))
            groups = {s["title"]: s["lines"] for s in report["sections"]}
            self.assertIn("5 из 27.5 полезных", str(groups["Пороги за неделю наблюдения"]))
            self.assertNotIn("Модели на проверочной выборке", groups)
            self.assertEqual([x["b"]["selected"] for x in values], [30, 5, 2.5])
            self.assertEqual([x["A"]["selected"] for x in values], [30, 30, 0])
            self.assertEqual(values[0]["b"]["hit"], 27.5)
            self.assertEqual(values[1]["b"]["hit"], 5)
            self.assertEqual(values[1]["count"], 4)
            self.assertEqual(values[1]["fallback"], 1)
            self.assertEqual(feed_pilot.plan(db)["threshold"], 0.5)
            self.assertFalse(report["canStart"])
            db.execute("INSERT INTO ad_audit SELECT source,mid,revision FROM audit WHERE mid=1")
            replay = feed_pilot.study(db, now)["sensitivity"]
            self.assertEqual(replay[0]["b"]["selected"], 7.5)
            self.assertEqual(replay[0]["A"]["selected"], 7.5)
            for cut, expected in ((0.05, [0.05, 0.1]), (0.95, [0.9, 0.95])):
                db.execute("UPDATE feed_plan SET threshold=?", (cut,))
                replay = feed_pilot.study(db, now)["sensitivity"]
                self.assertEqual([x["threshold"] for x in replay], expected)
                self.assertEqual([x["threshold"] for x in replay if x["current"]], [cut])
            db.execute(
                "UPDATE feed_questions SET answered=? WHERE mid=1", (start + 7 * experiment.DAY,)
            )
            db.execute("UPDATE feed_questions SET task='help' WHERE mid=2")
            db.execute(
                "UPDATE feed_questions SET day=? WHERE mid=3", (start // experiment.DAY + 7,)
            )
            db.execute("UPDATE feed_first SET details=NULL WHERE mid=4")
            sections = {s["title"]: s["lines"] for s in feed_pilot.report(db, None)["sections"]}
            self.assertNotIn("Модели на проверочной выборке", sections)
            self.assertIn("Без своевременной пары прогнозов 1", str(sections))
            self.assertEqual(feed_pilot.study(db, start + 9 * experiment.DAY)["sensitivity"], [])

    def test_no_old_unpaired_questions_in_new_blind_sample(self):
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_first SET details=NULL WHERE mid<=16")
            _, progress = feed_pilot.take(db, "check", None)
            self.assertEqual(progress["total"], 4)
            self.assertFalse(db.execute("SELECT 1 FROM feed_questions WHERE mid<=16").fetchone())

    async def test_final_window_originals_and_atomic_link_correction(self):
        with store.transaction(self.path) as db:
            p = self.window_fixture(db)
            db.execute("DELETE FROM posts WHERE mid=8")
        result = await self.timeline(mode="review", task="check")
        summary = result["progress"]["summary"]
        self.assertEqual(summary[0]["original"]["body"], "пост 1")
        self.assertIsNone(summary[-1]["original"])
        self.assertNotIn("score", summary[0]["original"])
        links = [{"question": x["question"], "role": "new"} for x in summary[:-1]]
        links[1].update(role="copy", parent=links[0]["question"])

        async def submit(rows):
            await self.routes["/api/feed/control"](
                feed_pilot.Control(action="confirm", day=p["day"], links=rows)
            )

        with self.assertRaises(HTTPException):
            await submit(
                [*links[:-1], dict(links[-1], role="copy", parent=summary[-1]["question"])]
            )
        with store.transaction(self.path) as db:
            self.assertFalse(db.execute("SELECT 1 FROM feed_confirmed").fetchone())
            self.assertFalse(
                db.execute("SELECT 1 FROM feed_questions WHERE role='copy'").fetchone()
            )
        await submit(links)
        await submit(links)
        with self.assertRaises(HTTPException):
            await submit([links[0], dict(links[1], role="new", parent=None), *links[2:]])
        with store.transaction(self.path) as db:
            self.assertEqual(
                db.execute("SELECT role FROM feed_questions WHERE mid=2").fetchone()[0], "copy"
            )
            for table in ("feed_reads", "selected_reads", "feed_views", "ratings"):
                self.assertFalse(db.execute(f"SELECT 1 FROM {table}").fetchone())

    def test_stratified_denominators(self):
        rows = [
            {
                "answer": "yes",
                "task": "check",
                "familiar": 0,
                "unavailable": 0,
                "taken": 4,
                "size": size,
                "A": int(size == 90),
                "important": 0,
            }
            for size in [90] * 4 + [10] * 4
        ]
        result = feed_pilot.quality(rows, "A")
        self.assertEqual((result["reviewed"], result["selected"]), (100, 90))
        self.assertAlmostEqual(result["recall"], 0.9)
        self.assertIsNone(feed_pilot.quality([], "A")["recall"])

    async def test_controlled_time_limit_and_no_early_promotion(self):
        with self.assertRaises(HTTPException):
            await self.routes["/api/feed/control"](feed_pilot.Control(action="start"))
        with store.transaction(self.path) as db:
            with patch.object(feed_pilot, "study", return_value={"ready": True}):
                now = int(time.time())
                db.execute("UPDATE feed_plan SET trial_after=0")
                db.execute("UPDATE feed_arrivals SET arrived=?", (now - 61,))
                feed_pilot.start_trial(db, None, now - 60)
            t = feed_pilot.latest(db)
            ref = SimpleNamespace(source="17", mid=1, revision=1)
            item = SimpleNamespace(seconds=10, trial=t["id"], mode="all", references=[ref])
            with patch.object(feed_pilot.time, "time", return_value=now):
                feed_pilot.timing(db, item)
                feed_pilot.timing(db, item)
            self.assertEqual(feed_pilot.latest(db)["seconds"], 10)
            feed_pilot.control(db, feed_pilot.Control(action="finish", trial=t["id"]), None)
            other = SimpleNamespace(source="18", mid=1, revision=1)
            with patch.object(feed_pilot.time, "time", return_value=now + 200):
                item.references = [other]
                feed_pilot.timing(db, item)
                self.assertEqual(feed_pilot.latest(db)["catchup"], 0)
                item.references = [ref]
                feed_pilot.timing(db, item)
                self.assertEqual(feed_pilot.latest(db)["catchup"], 10)
                item.references = [ref, other]
                feed_pilot.timing(db, item)
                self.assertEqual(feed_pilot.latest(db)["remaining"], -1)
            reply = feed_pilot.Control(action="followup", trial=t["id"], minutes=None)
            with self.assertRaises(HTTPException):
                feed_pilot.control(db, reply, None)
            with patch.object(feed_pilot.time, "time", return_value=now + 86400):
                feed_pilot.control(db, reply, None)
            self.assertIsNone(feed_pilot.latest(db)["external"])

    def test_only_starting_browser_can_certify_measurements(self):
        now = int(time.time())
        with store.transaction(self.path) as db:
            for n, (answer_device, incomplete, expected) in enumerate(
                [
                    ("a" * 32, False, 0),
                    ("b" * 32, False, -1),
                    (None, False, -1),
                    ("a" * 32, True, -1),
                ]
            ):
                trial = str(n)
                db.execute(
                    """INSERT INTO feed_trials
                    (id,sequence,arm,started,total,media,sources,finished,seconds,remaining,device)
                    VALUES(?,?,'B',?,1,0,'same',?,15,0,?)""",
                    (trial, n, now - 86401, now - 86000, pilot.token(trial, "a" * 32)),
                )
                self.assertEqual(feed_pilot.report(db, None)["trial"]["status"], "due")
                self.assertNotIn("device", feed_pilot.report(db, None)["trial"])
                feed_pilot.control(db, feed_pilot.Control(action="incomplete", trial=trial), None)
                self.assertEqual(feed_pilot.latest(db)["remaining"], 0)
                feed_pilot.control(
                    db,
                    feed_pilot.Control(
                        action="followup",
                        trial=trial,
                        device=answer_device,
                        minutes=0,
                        incomplete=incomplete,
                    ),
                    None,
                )
                self.assertEqual(feed_pilot.latest(db)["remaining"], expected)

    def test_unseen_boundary_losses(self):
        with store.transaction(self.path) as db:
            db.execute("UPDATE jobs SET score=0.8")
            db.execute("UPDATE jobs SET score=NULL WHERE mid=2")
            db.execute("""INSERT INTO feed_views(source,mid,revision,mode,confirmed)
                       VALUES('17',3,3,'selected',1000)""")
            store.read_to(db, "17", 3)
            store.read_to(db, "17", 3)
            self.assertEqual(
                [tuple(r) for r in db.execute("SELECT mid,score FROM feed_losses ORDER BY mid")],
                [(1, 0.8), (2, None)],
            )
            self.assertIn(
                "до расчёта 1, после отбора 1", " ".join(feed_pilot.report(db, None)["lines"])
            )

    def test_validation_to_live_trial_requires_review_and_retains_updates(self):
        now = int(time.time())
        day = now // 86400 - 14
        with store.transaction(self.path) as db:
            for n in range(21, 33):
                original(db, [message(n, f"пост {n}")])
            publish(db)
            db.execute("UPDATE feed_plan SET started=?", (day * 86400,))
            db.execute("UPDATE audit SET score=.8,threshold=.5,created=?", ((day + 7) * 86400,))
            db.execute("""UPDATE feed_first SET details=json_set(details,'$.b',
                        CASE WHEN (mid-1)%8<6 THEN .9 ELSE .2 END)""")
            for i, offset in enumerate((8, 10, 13)):
                d = day + offset
                db.execute(
                    "UPDATE feed_arrivals SET arrived=?+mid WHERE mid BETWEEN ? AND ?",
                    (d * 86400 + experiment.WINDOWS[offset] * 3600, 8 * i + 1, 8 * i + 8),
                )
                feed_pilot.reserve(db, d, "window", None, now)
                for j in range(8):
                    q, progress = feed_pilot.take(db, "check", None)
                    self.assertEqual(q["mid"], 8 * i + j + 1)
                    feed_pilot.presented(db, q, q["stamp"])
                    if not j:
                        first = q["id"]
                    feed_pilot.record(
                        db,
                        feed_pilot.Answer(
                            question=q["id"],
                            answer="yes" if j < 6 else "no",
                            important=j == 0,
                            role="update" if j == 1 else "new",
                            parent=first if j == 1 else None,
                        ),
                        q,
                    )
                q, progress = feed_pilot.take(db, "check", None)
                self.assertIsNone(q)
                self.assertTrue(progress["needsConfirmation"])
                self.assertEqual(progress["summary"][1]["parentTitle"], "Публикация №1")
                self.assertFalse(feed_pilot.study(db, now)["ready"])
                feed_pilot.control(
                    db, feed_pilot.Control(action="confirm", day=progress["day"]), None
                )
            self.assertTrue(feed_pilot.study(db, now)["ready"])
            db.execute("SAVEPOINT extra")
            db.execute("UPDATE feed_questions SET answer='no' WHERE (mid-1)%8>=4")
            for mid in (4, 12):
                db.execute(
                    "UPDATE feed_questions SET role='copy',parent=(SELECT id FROM feed_questions WHERE mid=?) WHERE mid=?",
                    (mid - 3, mid),
                )
            db.execute(
                "UPDATE feed_first SET details=json_set(details,'$.b',.1) WHERE mid IN (4,12)"
            )
            db.execute("UPDATE feed_first SET details=json_set(details,'$.b',.9) WHERE mid>24")
            db.execute(
                "UPDATE feed_arrivals SET arrived=?+mid WHERE mid>24",
                ((day + 15) * 86400 + 7 * 3600,),
            )
            later = (day + 16) * 86400
            feed_pilot.reserve(db, day + 15, "window", None, later)
            db.execute("UPDATE feed_questions SET answer='yes',important=0,role='new' WHERE mid>24")
            db.execute("INSERT INTO feed_confirmed VALUES(?,0)", (day + 15,))
            data = feed_pilot.study(db, later)
            self.assertEqual(data["completed"], 3)
            self.assertEqual(data["skippedWindows"], 1)
            self.assertEqual(data["windows"]["low"], 0.9)
            self.assertFalse(data["ready"])
            self.assertEqual(data["gate"]["low"], 10 / 12)
            self.assertEqual(data["skippedPosts"]["hit"], 8)
            db.execute("ROLLBACK TO extra")
            db.execute("RELEASE extra")
            db.execute("SAVEPOINT blind")
            yesterday = day + 12
            db.execute(
                """INSERT INTO feed_questions(id,day,task,source,mid,revision,size,taken,shown,answer,important)
                SELECT lower(hex(randomblob(16))),?,'check',source,mid,revision,2,2,?,
                CASE WHEN mid=31 THEN 'yes' END,mid=31 FROM audit WHERE mid IN (31,32)""",
                (yesterday, (yesterday + 1) * experiment.DAY - 1),
            )
            later = (yesterday + 2) * experiment.DAY
            self.assertEqual(feed_pilot.study(db, later)["checkedCount"], 0)
            self.assertFalse(feed_pilot.study(db, later)["ready"])
            db.execute("UPDATE feed_questions SET important=0 WHERE mid=31")
            self.assertTrue(feed_pilot.study(db, later)["ready"])
            db.execute("ROLLBACK TO blind")
            db.execute("RELEASE blind")
            db.execute("UPDATE feed_questions SET answer='skip' WHERE mid=8")
            self.assertTrue(feed_pilot.study(db, now)["uncertainLoss"])
            self.assertFalse(feed_pilot.study(db, now)["ready"])
            db.execute("UPDATE feed_questions SET answer='no' WHERE mid=8")
            db.execute("UPDATE audit SET score=.1 WHERE mid=2")
            db.execute("UPDATE feed_first SET details=json_set(details,'$.b',.1) WHERE mid=2")
            results = feed_pilot.study(db, now)
            self.assertGreater(results["windows"]["low"], 0.9)
            self.assertEqual(results["missedUpdates"], 1)
            self.assertFalse(results["ready"])
            db.execute("UPDATE audit SET score=.8 WHERE mid=2")
            db.execute("UPDATE feed_first SET details=json_set(details,'$.eligible',0) WHERE mid=2")
            self.assertTrue(feed_pilot.study(db, now)["ready"])
            self.assertEqual(feed_pilot.study(db, now)["fallback"], 1)
            future = (day + 15) * 86400 + 8 * 3600
            db.execute("UPDATE feed_arrivals SET arrived=? WHERE mid>24", (future - 10,))
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM feed_arrivals WHERE arrived=?", (future - 10,)
                ).fetchone()[0],
                8,
            )
            with patch.object(feed_pilot.time, "time", return_value=future):
                feed_pilot.take(db, "help", None)
            self.assertEqual(feed_pilot.study(db, future)["windowCount"], 24)
            self.assertTrue(feed_pilot.study(db, future)["ready"])
            self.assertTrue(feed_pilot.report(db, None)["canStart"])
            admitted = feed_pilot.plan(db)["trial_after"]
            db.execute("DELETE FROM feed_scores WHERE mid=27")
            with self.assertRaises(HTTPException):
                feed_pilot.start_trial(db, None, admitted)
            db.execute("UPDATE feed_arrivals SET arrived=? WHERE mid=25", (admitted + 1,))
            db.execute("UPDATE jobs SET score=.8 WHERE mid=25")
            db.execute(
                "UPDATE feed_scores SET details=json_set(details,'$.eligible',0,'$.b',.1) WHERE mid=25"
            )
            with patch.object(feed_pilot, "ARMS", ("B",)):
                feed_pilot.start_trial(db, None, admitted + 2)
            self.assertEqual(feed_pilot.latest(db)["total"], 1)
            self.assertEqual(
                tuple(db.execute("SELECT score,chosen FROM feed_cohort WHERE mid=25").fetchone()),
                (0.8, 1),
            )
            db.execute("UPDATE feed_first SET details=json_set(details,'$.eligible',0)")
            self.assertFalse(feed_pilot.study(db, now)["ready"])

    def test_new_threshold_starts_separate_cycle(self):
        with store.transaction(self.path) as db:
            db.execute("UPDATE feed_plan SET started=unixepoch()-15*86400,trial_after=1")
            store.rate(db, "17", 1, "like", preserve=True)
            experiment.prepare(db)
            self.assertEqual(
                db.execute("SELECT label FROM feed_baseline WHERE mid=1").fetchone()[0], "like"
            )
            for n, arm in enumerate(feed_pilot.ARMS):
                db.execute(
                    """INSERT INTO feed_trials
                  (id,sequence,arm,started,total,media,sources,finished,seconds,responded,remaining,external)
                  VALUES(?,?,?,unixepoch(),50,10,'same',1,?,1,0,0)""",
                    (str(n), n, arm, 50 if arm == "B" else 100),
                )
            self.assertEqual(feed_pilot.report(db, None)["timing"]["count"], 6)
            lost = feed_pilot.Control(action="incomplete", trial="2")
            feed_pilot.control(db, lost, None)
            feed_pilot.control(db, lost, None)
            self.assertEqual(feed_pilot.report(db, None)["timing"]["count"], 5)
            with self.assertRaises(HTTPException):
                feed_pilot.threshold(db, 0.6)
            feed_pilot.control(db, feed_pilot.Control(action="rollback"), None)
            store.rate(db, "17", 1, "dislike", preserve=True)
            feed_pilot.threshold(db, 0.6)
            feed_pilot.control(db, feed_pilot.Control(action="resume"), None)
            self.assertIsNone(feed_pilot.latest(db))
            self.assertIsNone(feed_pilot.plan(db)["trial_after"])
            self.assertEqual(feed_pilot.report(db, None)["timing"]["count"], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM feed_trials").fetchone()[0], 18)
            experiment.prepare(db)
            self.assertEqual(
                db.execute("SELECT label FROM feed_baseline WHERE mid=1").fetchone()[0], "dislike"
            )

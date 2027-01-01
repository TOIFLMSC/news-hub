import json
import os
import secrets
import socket
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import uvicorn

from news_hub import store, worker
from news_hub.api import create_app


class ApiTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "news.sqlite3"
        store.migrate(path)
        with store.transaction(path) as db:
            store.read_to(db, "a", 1)
            for mid in range(1, 4):
                store.ingest(db, "a", mid, mid, "тест подборки", 1, kind="channel")
        self.path = path
        self.ui, self.worker = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with patch.dict(os.environ, NEWS_HUB_UI_TOKEN=self.ui, NEWS_HUB_WORKER_TOKEN=self.worker):
            app = create_app(path, "test")
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", proxy_headers=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, server, "should_exit", True)
        for _ in range(150):
            if server.started:
                return
            time.sleep(0.02)
        self.fail("server failed to start")

    def request(self, url, token="", expected=200, payload=None, **headers):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers["Authorization"] = "Bearer " + token
            headers["Content-Type"] = "application/json"
            conn.request(
                "POST" if payload is not None else "GET", url, json.dumps(payload), headers
            )
            response = conn.getresponse()
            self.assertEqual(response.status, expected)
            return json.load(response)
        finally:
            conn.close()

    def confirm(self, mid, label="seen"):
        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET active=1 WHERE id='a'")
            store._enqueue(db, "a")
        card = next(c for c in self.request("/api/timeline", self.ui)["items"]
                    if int(c["mid"]) == mid)
        return self.request("/api/decision", self.ui, payload={
            "source": card["source"], "mid": mid, "label": label, "mode": "all",
            "revision": card["revision"], "stamp": card["menuStamp"], "proof": card["proof"],
        })

    def test_browser_grant(self):
        self.request("/api/ticket", self.worker, 401, {})
        grant = self.request("/api/ticket", self.ui, payload={})
        session = self.request("/session", payload=grant)["session"]
        self.request("/session", expected=401, payload=grant)
        self.request("/api/ticket", session, 401, {})
        self.request("/worker/claim", session, 401, {})
        self.assertEqual(self.request("/api/auth", session)["state"], "disabled")

    def test_feed_proof_is_bound_to_session_mode_and_current_vote(self):
        grant = self.request("/api/ticket", self.ui, payload={})
        session = self.request("/session", payload=grant)["session"]
        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET active=1")
            store._enqueue(db, "a")
        card = self.request("/api/timeline", session)["items"][0]
        body = {
            "source": "a", "mid": card["mid"], "revision": card["revision"],
            "proof": card["proof"], "stamp": card["menuStamp"], "mode": "all", "label": "topic",
        }
        url = "/api/decision"
        self.request(url, self.worker, 401, body)
        self.request(url, self.ui, 409, body)
        self.request(url, session, 409, dict(body, mode="selected"))
        self.request(url, session, 409, dict(body, proof=None))
        self.request(url, session, 409, dict(body, proof=None, mode=None, label="seen"))
        self.request(url, session, payload=body)
        self.request(url, session, payload=body)
        self.request("/api/feed/enter", session, payload={"mode": "review"})
        self.request(url, session, 409, dict(body, label="seen"))
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM feed_actions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT label FROM ratings").fetchone()[0], "topic")
            self.assertFalse(db.execute("SELECT 1 FROM posts WHERE seen").fetchone())

    def test_legacy_vote_replaces_teaching_metadata_without_reading(self):
        from news_hub import feed_state, pilot

        with store.transaction(self.path) as db:
            db.execute("UPDATE sources SET active=1")
            store._enqueue(db, "a")
            self.assertTrue(feed_state.teach(db, "a", 2, 1, "like", "help"))
        body = {"source": "a", "mid": 2, "label": "topic"}
        self.request("/api/decision", self.ui, payload=body)
        self.request("/api/decision", self.ui, 409, dict(body, label="seen"))
        self.request("/api/decision", self.ui, 409, dict(body, revision=7))
        with store.transaction(self.path) as db:
            row, = pilot.examples(db, True, 0)
            self.assertEqual((row["label"], row["feedback_origin"], row["seen"]),
                             ("topic", "chat", 0))
            self.assertTrue(row["vote_time"])
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 2)
            self.assertFalse(db.execute("SELECT 1 FROM feed_reads").fetchone())

    def test_categorization_rejects_worker_and_missing_module(self):
        url = "/api/settings/categorization"
        with patch.dict("sys.modules", {"news_hub.prompt_learning": None}):
            for path, body in ((url, None), (url + "/rollback", {"expectedVersion": "v2"})):
                self.request(path, self.worker, 401, body)
                self.request(path, self.ui, 403, body, Origin="https://other.example.org")
                self.request(path, self.ui, 503, body)

    def test_confirm_or_undo_a_legacy_topic(self):
        self.request("/api/decision", self.ui, payload={"source": "a", "mid": 1, "label": "like"})
        with store.transaction(self.path) as db:
            db.execute("INSERT INTO corrections VALUES ('a',3,1,'tech')")
            db.execute("INSERT INTO broad_topics SELECT * FROM corrections")
        item = {"source": "a", "mid": 3, "revision": 1, "category": "tech", "expectedBroad": True}

        def feedback():
            with store.transaction(self.path) as db:
                return db.execute("SELECT count(*) FROM broad_topics").fetchone()[0]

        self.request("/api/pilot/topic", self.ui, payload={"items": [item]})
        self.assertEqual(feedback(), 1)
        self.request("/api/pilot/topic", self.ui, payload={"topicSchema": 2, "items": [item]})
        self.assertEqual(feedback(), 0)
        self.request("/api/pilot/topic", self.ui, 409, {"items": [dict(item, expectedBroad=None)]})
        self.assertEqual(feedback(), 0)
        self.request("/api/pilot/topic", self.ui, 409, {"topicSchema": 2, "items": [item]})
        self.request(
            "/api/pilot/topic",
            self.ui,
            payload={
                "topicSchema": 2,
                "items": [dict(item, expectedBroad=False, restoreBroad=True)],
            },
        )
        self.assertEqual(feedback(), 1)

    def test_split_topics_and_older_clients(self):
        self.request("/api/decision", self.ui, payload={"source": "a", "mid": 1, "label": "like"})
        prior = "politics,economy,ai,tech,science,health,games,humor,society,other"
        for mid, category in [(2, "military"), (3, "it")]:
            data = {"items": [{"source": "a", "mid": mid, "revision": 1, "category": category}]}
            self.request("/api/pilot/topic", self.ui, payload=data)
            page = self.request("/api/timeline?category=" + category, self.ui)
            self.assertEqual([i["mid"] for i in page["items"]], [str(mid)])
        for order in (prior, prior.replace(",health", "").replace(",humor", "")):
            old = self.request("/api/timeline?order=" + order, self.ui)
            self.assertEqual(old["topicCounts"], {"politics": 1, "tech": 1})
        self.request("/api/timeline?order=" + prior + ",it", self.ui, 422)
        self.request("/api/timeline?order=" + prior + ",it,it", self.ui, 422)

    def test_topic_feedback_is_separate_atomic_and_survives_read(self):
        def send(items, code=200):
            return self.request("/api/pilot/topic", self.ui, code, {"items": items})

        self.confirm(2, "like")
        card = {"source": "a", "mid": "3", "revision": 1, "category": "ai"}
        send([dict(card, category="bad")], 422)
        send([card, dict(card, revision=8)], 409)
        self.request("/api/timeline?order=tech,tech", self.ui, 422)
        page = self.request("/api/timeline", self.ui)
        self.assertEqual(page["topicCounts"], {"pending": 1})
        self.assertEqual(page["items"][0]["revision"], 1)
        send([card])
        page = self.request("/api/timeline?category=ai", self.ui)
        self.assertEqual(page["items"][0]["manualTopic"], "ai")
        self.confirm(3)
        send([dict(card, category="games")])
        status = self.request("/api/pilot", self.ui)
        send([dict(card, category="games")])
        self.assertEqual(self.request("/api/pilot", self.ui)["version"], status["version"])
        self.assertEqual(status["ratings"], {"like": 1})
        self.assertEqual(status["corrections"], 1)
        self.assertFalse(self.request("/api/timeline", self.ui)["items"])
        snapshot = {"version": status["version"], "known": [], "offset": 0}
        samples = self.request(
            "/worker/v2/examples", self.worker, payload=dict(snapshot, topics=True)
        )
        self.assertEqual([v.get("topic") for v in samples["meta"].values()], [None, "games"])
        self.assertEqual(list(samples["labels"].values()), ["like", None])
        self.assertEqual(
            len(self.request("/worker/v2/examples", self.worker, payload=snapshot)["labels"]), 1
        )
        self.request("/api/pilot/bookmark?source=a&mid=3&save=true", self.ui, payload={})
        self.assertEqual(
            len(self.request("/api/timeline?mode=saved&category=games", self.ui)["items"]), 1
        )
        send([dict(card, category=None)])
        self.assertEqual(self.request("/api/pilot", self.ui)["corrections"], 0)
        self.request("/worker/v2/examples", self.worker, 409, snapshot)

    def test_ads_are_reversible_and_independent_of_interest(self):
        decide = "/api/decision"
        self.confirm(2)
        self.request(decide, self.ui, payload={"source": "a", "mid": 2, "label": "ad"})

        def call(method, data):
            return self.request("/worker/v2/" + method, self.worker, payload=data)

        version = call("pulse", {})["version"]
        self.assertEqual(
            list(
                call(
                    "examples",
                    {"version": version, "known": [], "offset": 0, "topics": True, "ads": True},
                )["labels"].values()
            ),
            ["ad"],
        )

        def publish(version):
            run = call("begin", {"version": version})
            self.assertTrue(run["ads"])
            current = {"version": version, "run": run["run"]}
            item = call("claim", current)["items"][0]
            result = {
                "lease": item["lease"],
                "score": 0.99,
                "model": "trial",
                "event": item["key"],
                "category": "health",
                "ad": True,
            }
            call("results", dict(current, items=[result]))
            call("publish", dict(current, model="trial", samples=1, elapsed=1, peak=0))

        publish(version)
        self.request("/api/pilot/threshold?value=0.05", self.ui, payload={})
        for path in ("/api/timeline", "/api/timeline?mode=selected"):
            page = self.request(path, self.ui)
            self.assertEqual(page["items"], [])
            self.assertEqual(page["topicCounts"], {})
        self.assertFalse(self.request("/api/feed", self.ui))
        missed = self.request("/api/timeline?mode=missed", self.ui)
        self.assertTrue(missed["items"][0]["ad"])
        self.assertEqual(missed["topicCounts"], {"health": 1})
        stats = self.request("/api/pilot", self.ui)
        self.assertEqual(stats["counts"], {"ads": 1})
        self.assertEqual(stats["runs"][0]["selected"], 0)
        self.assertEqual(stats["days"][0]["selected"], 0)
        action = "/api/pilot/not-ad"
        post = {"source": "a", "mid": "3", "revision": 1}
        self.request(action, self.ui, 409, dict(post, revision=2))
        self.request(action, self.ui, payload=post)
        self.request(action, self.ui, payload=post)
        self.assertEqual(self.request("/api/pilot", self.ui)["ratings"], {"ad": 1})
        version = call("pulse", {})["version"]
        samples = call(
            "examples", {"version": version, "known": [], "offset": 0, "topics": True, "ads": True}
        )
        self.assertFalse(
            call("examples", {"version": version, "known": [], "offset": 0, "topics": True})[
                "labels"
            ]
        )
        self.assertEqual(sum(bool(x.get("notAd")) for x in samples["meta"].values()), 1)
        publish(version)
        self.assertFalse(self.request("/api/timeline", self.ui)["items"][0]["ad"])
        self.assertEqual(len(self.request("/api/feed", self.ui)), 1)
        self.assertEqual(self.request("/api/pilot", self.ui)["days"][0]["selected"], 0)
        self.request(decide, self.ui, payload={"source": "a", "mid": 2, "label": "remove"})
        self.assertFalse(self.request("/api/pilot", self.ui)["ratings"])

    def test_semantic_worker_endpoints(self):
        self.request("/api/pilot", self.worker, 401)
        self.request("/worker/v2/pulse", self.ui, 401, {})
        self.confirm(2, "like")

        def call(method, data):
            return self.request("/worker/v2/" + method, self.worker, payload=data)

        version = call("pulse", {})["version"]
        current = {"version": version}
        self.assertEqual(len(call("examples", dict(current, offset=0, known=[]))["texts"]), 1)
        current["run"] = call("begin", current)["run"]
        self.request("/worker/v2/begin", self.worker, 409, current)
        item = call("claim", current)["items"][0]
        self.request(
            "/worker/v2/publish",
            self.worker,
            409,
            dict(current, model="test", samples=1, elapsed=1, peak=0),
        )
        self.request("/worker/v2/claim", self.worker, 409, dict(current, run="previous"))
        score = {
            "lease": item["lease"],
            "score": 0.1,
            "model": "test",
            "event": item["key"],
            "category": "tech",
        }
        self.assertEqual(call("results", dict(current, items=[score]))["accepted"], 1)
        call("publish", dict(current, model="test", samples=1, elapsed=1, peak=0))
        early = self.request("/api/timeline?mode=missed&prefetch=true", self.ui)
        self.assertEqual((early["sources"], early["queued"]), (1, 0))
        self.assertEqual(early, self.request("/api/timeline?mode=missed", self.ui))
        self.assertEqual(early["items"][0]["mid"], "3")
        self.assertNotIn("score", self.request("/api/timeline?mode=review", self.ui)["items"][0])
        self.request("/api/pilot/bookmark?source=a&mid=3&save=true", self.ui, payload={})
        self.confirm(3)
        self.assertFalse(self.request("/api/timeline", self.ui)["items"])
        for view in ["review", "saved"]:
            self.assertEqual(
                self.request("/api/timeline?mode=" + view, self.ui)["items"][0]["mid"], "3"
            )
        self.request("/api/pilot/bookmark?source=a&mid=3&save=false", self.ui, payload={})
        self.assertFalse(self.request("/api/timeline?mode=saved", self.ui)["items"])
        self.request("/api/decision", self.ui, payload={"source": "a", "mid": 2, "label": "topic"})
        self.request("/worker/v2/claim", self.worker, 409, current)
        self.assertEqual(self.request("/api/pilot", self.ui)["ratings"], {"topic": 1})

    def test_roles_and_feed(self):
        self.assertEqual(self.request("/healthz")["revision"], "test")
        self.request("/api/status", expected=401)
        self.request("/api/status", self.worker, 401)
        self.request("/worker/claim", self.ui, 401, {})
        self.request("/api/status", self.ui, 403, Origin="https://example.org")
        status = self.confirm(2, "like")
        self.assertEqual(status["queued"], 1)
        batch = worker.post(self.port, self.worker, "/worker/claim", {})
        results = list(worker.predict(batch))
        for accepted in (1, 0):
            reply = worker.post(self.port, self.worker, "/worker/results", results)
            self.assertEqual(reply["accepted"], accepted)
        self.assertEqual([p["mid"] for p in self.request("/api/feed", self.ui)], ["3"])
        self.confirm(3)
        self.assertEqual(self.request("/api/feed", self.ui), [])

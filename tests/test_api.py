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

    def test_browser_grant(self):
        self.request("/api/ticket", self.worker, 401, {})
        grant = self.request("/api/ticket", self.ui, payload={})
        session = self.request("/session", payload=grant)["session"]
        self.request("/session", expected=401, payload=grant)
        self.request("/api/ticket", session, 401, {})
        self.request("/worker/claim", session, 401, {})
        self.assertEqual(self.request("/api/auth", session)["state"], "disabled")

    def test_semantic_worker_endpoints(self):
        self.request("/api/pilot", self.worker, 401)
        self.request("/worker/v2/pulse", self.ui, 401, {})
        self.request("/api/decision", self.ui, payload={"source": "a", "mid": 2, "label": "like"})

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
        self.request("/api/decision", self.ui, payload={"source": "a", "mid": 3, "label": "seen"})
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
        decision = {"source": "a", "mid": 2, "label": "like"}
        status = self.request("/api/decision", self.ui, payload=decision)
        self.assertEqual(status["queued"], 1)
        batch = worker.post(self.port, self.worker, "/worker/claim", {})
        results = list(worker.predict(batch))
        for accepted in (1, 0):
            reply = worker.post(self.port, self.worker, "/worker/results", results)
            self.assertEqual(reply["accepted"], accepted)
        self.assertEqual([p["mid"] for p in self.request("/api/feed", self.ui)], ["3"])
        self.request("/api/decision", self.ui, payload={**decision, "mid": 3, "label": "seen"})
        self.assertEqual(self.request("/api/feed", self.ui), [])

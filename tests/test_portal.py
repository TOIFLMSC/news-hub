import asyncio
import json
import os
import secrets
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pyotp
import uvicorn
from cryptography.fernet import Fernet

from news_hub.api import create_app
from news_hub.portal import Credentials, Setup
from news_hub.protection import DAY, TRUST, Owner, required
from news_hub.reader import Reader, window_id
from news_hub.store import migrate


class AccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "news.sqlite3"
        migrate(self.path)
        self.secret = pyotp.random_base32()
        self.host = "reader.example.org"
        self.env = {
            "NEWS_HUB_PUBLIC_HOST": self.host,
            "NEWS_HUB_SEAL": Fernet.generate_key().decode(),
            "NEWS_HUB_PEPPER": Fernet.generate_key().decode(),
            "NEWS_HUB_TELEGRAM_DIR": "",
        }
        with patch.dict(os.environ, self.env):
            self.app = create_app(self.path, "demo")
        self.portal = self.app.state.portal
        self.owner = self.portal.owner
        self.data = {"login": "owner", "password": secrets.token_hex(14), "pin": "005678"}
        then = time.time() - 90
        with patch("news_hub.protection.time.time", return_value=then):
            self.codes = self.owner.enroll(
                self.secret, Setup(**self.data, code=pyotp.TOTP(self.secret).at(then))
            )

    def test_deadlines(self):
        row = {"used": 0, "verified": 0}
        self.assertEqual(required(row, 7 * DAY - 1), "pin")
        self.assertEqual(required(row, 7 * DAY), "code")
        self.assertEqual(required(row, TRUST - 1), "code")
        self.assertEqual(required(row, TRUST), "full")
        for day in range(1, 62):
            now = day * DAY
            self.assertEqual(required(row, now), "code" if day % 30 == 0 else "pin")
            row["used"] = now
            if day % 30 == 0:
                row["verified"] = now

    def test_concurrent_code_and_restart(self):
        payload = Credentials(**self.data, code=pyotp.TOTP(self.secret).now())

        def login(i):
            return self.owner.login("", payload, str(i), "demo")

        with ThreadPoolExecutor(2) as pool:
            tokens = list(pool.map(login, range(2)))
        self.assertEqual(sum(bool(t) for t in tokens), 1)
        token = next(t for t in tokens if t)
        other = Owner(self.path, self.env["NEWS_HUB_SEAL"], self.env["NEWS_HUB_PEPPER"])
        self.assertEqual(required(other.device(token), time.time()), "pin")
        self.assertNotIn(token.encode(), self.path.read_bytes())
        self.assertNotIn(self.secret.encode(), self.path.read_bytes())

    def test_recovery_and_lockout(self):
        t = int(time.time())
        payload = Credentials(**self.data, code=self.codes[0])
        token = self.owner.login("", payload, "ip", "demo")
        self.assertTrue(token)
        self.assertFalse(self.owner.login("", payload, "ip", "demo"))
        for n in range(1, 6):
            with patch("news_hub.protection.time.time", return_value=t + n * 400):
                self.assertFalse(self.owner.login(token, Credentials(pin="000000"), "ip", "demo"))
        self.assertIsNone(self.owner.device(token))

    def start(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(self.portal, lifespan="off", log_level="error"))
        th = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        th.start()
        self.addCleanup(th.join, 4)
        self.addCleanup(setattr, server, "should_exit", True)
        for _ in range(150):
            if server.started:
                return
            time.sleep(0.02)
        self.fail("start")

    def request(self, path, status=200, body=None, **headers):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=6)
        self.addCleanup(conn.close)
        h = {
            "Host": self.host,
            "Origin": "https://" + self.host,
            "X-Hub": "1",
            "Content-Type": "application/json",
        }
        conn.request(
            "GET" if body is None else "POST",
            path,
            json.dumps(body) if body is not None else None,
            h | headers,
        )
        resp = conn.getresponse()
        value = resp.read()
        self.assertEqual(resp.status, status, (path, resp.status, value[:50]))
        self.assertIn("no-store", resp.getheader("cache-control"))
        return resp, value

    def unlock(self, code):
        res, data = self.request("/access/unlock", body=dict(self.data, code=code))
        cookie = res.getheader("set-cookie")
        for part in ("__Host-hub=", "Secure", "HttpOnly", "SameSite=strict", "Path=/"):
            self.assertIn(part, cookie)
        return {"Cookie": cookie.split(";")[0], "X-Window": json.loads(data)["window"]}, json.loads(
            data
        )["view"]

    def test_clock_and_media(self):
        self.start()
        a, _view = self.unlock(self.codes[1])
        self.request("/access/sleep", body={}, **a)
        w = next(iter(self.portal.windows.values()))
        w.until -= 299
        self.request("/access/resume", body={}, **a)
        w.until -= 2
        self.request("/api/auth", **a)
        before = w.until
        self.request("/access/check", body={}, **a)
        self.assertEqual(w.until, before)
        self.request("/access/sleep", body={}, **a)
        w.until -= 300
        self.request("/access/resume", 401, {}, **a)

    def test_range_topic(self):
        tg = SimpleNamespace(path=self.path, call=AsyncMock(), state="ready")
        with patch.dict(os.environ, self.env):
            self.portal = create_app(self.path, "demo", tg).state.portal
        r = tg.reader_state
        r.chats[10] = {}
        r.message = AsyncMock(
            return_value={
                "topic_id": {"forum_topic_id": 2},
                "content": {
                    "@type": "messagePhoto",
                    "photo": {
                        "sizes": [
                            {
                                "type": "x",
                                "width": 240,
                                "height": 240,
                                "photo": {"id": 4, "size": 10},
                            }
                        ]
                    },
                },
            }
        )
        r.chunk = AsyncMock(return_value=b"abc")
        self.start()
        a, view = self.unlock(self.codes[1])
        r.views[view] = (10, 2)
        url = "/media/10/1?view=" + view
        self.assertEqual(self.request(url + "&topic=2", 206, Range="bytes=0-2", **a)[1], b"abc")
        r.views[view] = (10, 3)
        self.request(url + "&topic=2", 403, **a)
        self.request(url + "&topic=3", 403, **a)
        r.views[view] = (10, 0)
        self.request(url, 206, Range="bytes=0-2", **a)

    def test_public_surface(self):
        self.start()
        for url in ("/", "/access.js", "/reader.js", "/app.webmanifest", "/icon-180.png"):
            self.request(url)
        self.request("/api/chats", 401)
        self.request("/api/auth", 401)
        self.request("/access/unlock", 403, {}, Origin="https://other.example.org")
        self.request("/access/state", 403, Host="other.example.org")
        self.request("/api/auth", 403, Authorization="Bearer sample")
        a, view = self.unlock(self.codes[1])
        self.request("/api/auth", 401, Cookie=a["Cookie"])
        self.request("/api/auth", **a)
        self.request("/api/chats", 409, **a)
        self.request("/api/open/9", 409, {}, **a)
        for url in (
            "/api/ticket",
            "/session",
            "/worker/claim",
            "/api/auth/qr",
            "/api/auth/password",
            "/api/protection/start",
            "/api/pilot/run",
            "/api/pilot/threshold",
        ):
            self.request(url, 404, {}, **a)
        for url in ("/healthz", "/api/status", "/api/pilot", "/api/auth/image"):
            self.request(url, 404, **a)
        self.request("/api/history/2?direction=first&direction=inspect", 403, **a)
        for url in ("/media/2/1", "/media/avatar/2/abc", "/media/download/2/1"):
            self.request(url, 401, **a)
            self.request(url + "?view=" + view, 409, Cookie=a["Cookie"], Range="bytes=0-1")
        b, _ = self.unlock(self.codes[2])
        self.request("/media/2/1?view=" + view, 401, **b)
        self.request("/access/revoke?target=others", body={}, **b)
        self.request("/api/auth", 401, **a)
        self.request("/media/2/1?view=" + view, 401, **a)
        self.request("/api/auth", **b)
        self.request("/access/lock", body={}, **b)
        self.request("/api/auth", 401, **b)
        self.request("/access/unlock", body={"pin": self.data["pin"]}, Cookie=b["Cookie"])


class WindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_chat(self):
        tg = SimpleNamespace(path="", call=AsyncMock())
        r = Reader(tg)
        r.chat = AsyncMock()
        r.dialogs.topic = AsyncMock()

        async def use(k, cid, topic):
            handle = window_id.set(k)
            try:
                await r.switch(cid, topic)
                await asyncio.sleep(0)
                self.assertEqual((r.opened, r.topic), (cid, topic))
            finally:
                window_id.reset(handle)

        await asyncio.gather(use("a", 10, 2), use("b", 10, 3))
        self.assertEqual(tg.call.await_count, 1)
        await use("a", 15, 4)
        self.assertEqual(tg.call.await_count, 2)
        await r.release("b")
        tg.call.assert_awaited_with("closeChat", chat_id=10)
        self.assertEqual(r.views, {"a": (15, 4)})

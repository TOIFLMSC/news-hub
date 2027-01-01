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
from fastapi import HTTPException

from news_hub import store
from news_hub.api import create_app
from news_hub.portal import AccountStep, CodeStep, PinStep, Setup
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

    def local_code(self, code):
        client = secrets.token_hex(32)
        account = AccountStep(
            step="full", client=client, login=self.data["login"], password=self.data["password"]
        )
        step = self.owner.login("", account, "ip", "demo")
        return CodeStep(step="code", code=code, client=client, challenge=step["challenge"])

    def complete(self, step, client):
        pin = PinStep(step="pin", client=client, pin=self.data["pin"], challenge=step["challenge"])
        return self.owner.login("", pin, "ip", "demo")

    def test_concurrent_code_and_restart(self):
        payload = self.local_code(pyotp.TOTP(self.secret).now())

        def login(i):
            try:
                return self.owner.login("", payload, str(i), "demo")
            except HTTPException as exc:
                self.assertEqual(exc.status_code, 409)
                return None

        with ThreadPoolExecutor(2) as pool:
            tokens = list(pool.map(login, range(2)))
        self.assertEqual(sum(bool(t) for t in tokens), 1)
        token = self.complete(next(t for t in tokens if t), payload.client)
        other = Owner(self.path, self.env["NEWS_HUB_SEAL"], self.env["NEWS_HUB_PEPPER"])
        self.assertEqual(required(other.device(token), time.time()), "pin")
        self.assertNotIn(token.encode(), self.path.read_bytes())
        self.assertNotIn(self.secret.encode(), self.path.read_bytes())

    def test_recovery_and_lockout(self):
        t = int(time.time())
        payload = self.local_code(self.codes[0])
        token = self.complete(self.owner.login("", payload, "ip", "demo"), payload.client)
        self.assertTrue(token)
        self.assertFalse(self.owner.login("", self.local_code(self.codes[0]), "ip", "demo"))
        for n in range(1, 6):
            with patch("news_hub.protection.time.time", return_value=t + n * 400):
                self.assertFalse(
                    self.owner.login(
                        token,
                        PinStep(step="pin", client=payload.client, pin="000000"),
                        "ip",
                        "demo",
                    )
                )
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

    def advance(self, expected, **payload):
        res, body = self.request("/access/unlock", body=payload)
        self.assertIsNone(res.getheader("set-cookie"))
        data = json.loads(body)
        self.assertEqual(set(data), {"step", "challenge"})
        self.assertEqual(data["step"], expected)
        return data["challenge"]

    def password_step(self, client):
        return self.advance(
            "code",
            step="full",
            client=client,
            login=self.data["login"],
            password=self.data["password"],
        )

    def test_steps_expiry_retry_and_consumption(self):
        self.start()
        client = secrets.token_hex(32)
        first = self.password_step(client)
        step = {"step": "code", "client": client, "challenge": first, "code": self.codes[0]}
        self.request("/access/unlock", 409, step | {"client": secrets.token_hex(32)})
        self.request(
            "/access/unlock",
            409,
            {"step": "pin", "client": client, "challenge": first, "pin": self.data["pin"]},
        )
        self.request("/api/auth", 401, **{"X-Window": first})
        self.request("/access/unlock", 400, dict(self.data, code=self.codes[0]))
        second = self.advance("pin", **step)
        self.assertNotEqual(first, second)
        self.request("/access/unlock", 409, step)
        pin = {"step": "pin", "client": client, "challenge": second, "pin": self.data["pin"]}
        self.request("/access/unlock", 401, pin | {"pin": "000000"})
        with patch("news_hub.protection.time.time", return_value=time.time() + 95):
            res, data = self.request("/access/unlock", body=pin)
        self.assertIn("window", json.loads(data))
        self.assertIsNotNone(res.getheader("set-cookie"))
        self.request("/access/unlock", 409, pin)

    def test_code_checkpoint_survives_totp_expiry(self):
        self.start()
        client = secrets.token_hex(32)
        challenge = self.password_step(client)
        now = int(time.time())
        otp = pyotp.TOTP(self.secret).at(now)
        challenge = self.advance("pin", client=client, step="code", challenge=challenge, code=otp)
        with patch("news_hub.protection.time.time", return_value=now + 96):
            self.request(
                "/access/unlock",
                body={
                    "step": "pin",
                    "client": client,
                    "challenge": challenge,
                    "pin": self.data["pin"],
                },
            )

    def test_reconfirm_device_and_revoke_between_steps(self):
        self.start()
        session, _ = self.unlock(self.codes[0])
        cookie = session["Cookie"]
        client = secrets.token_hex(32)
        with self.owner.tx() as db:
            db.execute("UPDATE web_devices SET used=used-?", (7 * DAY,))
        step = {"step": "code", "client": client, "code": self.codes[1]}
        res, data = self.request("/access/unlock", body=step, Cookie=cookie)
        self.assertIsNone(res.getheader("set-cookie"))
        pin = {
            "step": "pin",
            "client": client,
            "challenge": json.loads(data)["challenge"],
            "pin": self.data["pin"],
        }
        self.request("/access/unlock", 409, pin)
        self.request("/access/unlock", 409, pin | {"challenge": "a" * 43}, Cookie=cookie)
        self.request("/access/unlock", body=pin, Cookie=cookie)
        with self.owner.tx() as db:
            db.execute("UPDATE web_devices SET verified=verified-?", (TRUST,))
        old = self.request("/access/unlock", body=step | {"code": self.codes[2]}, Cookie=cookie)
        pin["challenge"] = json.loads(old[1])["challenge"]
        self.owner.devices("", "others")
        self.request("/access/unlock", 409, pin, Cookie=cookie)

    def test_otp_race_across_independent_attempts(self):
        otp = pyotp.TOTP(self.secret).now()
        payloads = [self.local_code(otp), self.local_code(otp)]

        def verify(data):
            return self.owner.login("", data, "ip", "demo")

        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(verify, payloads))
        self.assertEqual([v["step"] for v in answers if v], ["pin"])

    def test_fifth_pin_failure_invalidates_step_immediately(self):
        self.start()
        auth, _ = self.unlock(self.codes[0])
        now = time.time()
        for i in range(5):
            with patch("news_hub.protection.time.time", return_value=now + i * 10):
                self.request(
                    "/access/unlock",
                    409 if i == 4 else 401,
                    {"step": "pin", "client": secrets.token_hex(32), "pin": "000000"},
                    Cookie=auth["Cookie"],
                )
        self.assertEqual(self.owner.devices(""), [])

    def test_expired_attempt_never_consumes_recovery(self):
        self.start()
        client = secrets.token_hex(32)
        first = self.password_step(client)
        self.owner.attempts[next(iter(self.owner.attempts))].expires = time.monotonic() - 1
        self.request(
            "/access/unlock",
            409,
            {"step": "code", "client": client, "challenge": first, "code": self.codes[3]},
        )
        self.unlock(self.codes[3])

    def test_new_pin_deadline_on_late_code(self):
        now = time.monotonic()
        step = self.local_code(self.codes[1])
        with patch("news_hub.protection.time.monotonic", return_value=now + 299):
            accepted = self.owner.login("", step, "ip", "demo")
        with patch("news_hub.protection.time.monotonic", return_value=now + 305):
            self.assertTrue(self.complete(accepted, step.client))

    def unlock(self, code):
        client = secrets.token_hex(32)
        first = self.password_step(client)
        second = self.advance("pin", step="code", client=client, challenge=first, code=code)
        res, data = self.request(
            "/access/unlock",
            body={"step": "pin", "client": client, "challenge": second, "pin": self.data["pin"]},
        )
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
        # A Windows tick may span both requests. Subtracting 300 from a float
        # deadline can round just above that tick, masking the exact boundary.
        with patch("news_hub.portal.time", wraps=time) as clock:
            clock.monotonic.return_value = now = time.monotonic()
            self.request("/access/sleep", body={}, **a)
            self.assertEqual(w.until, now + 300)
            clock.monotonic.return_value = w.until
            self.request("/access/resume", 401, {}, **a)

    def test_visible_window_does_not_renew_device_trust(self):
        self.start()
        a, view = self.unlock(self.codes[1])
        token = a["Cookie"].split("=", 1)[1]
        row = self.owner.device(token)
        with patch("news_hub.portal.time", wraps=time) as clock:
            start = clock.monotonic.return_value = time.monotonic()
            for elapsed in range(240, 13 * 3600, 240):
                clock.monotonic.return_value = start + elapsed
                res, _ = self.request("/access/visible", body={"phase": 0}, **a)
                self.assertIsNone(res.getheader("set-cookie"))
            self.request("/api/auth", **a)
            self.request("/media/2/1?view=" + view, 409, **a)
            self.assertEqual(self.owner.device(token)["used"], row["used"])
            clock.time.return_value = row["used"] + 7 * DAY
            self.request("/access/visible", 401, {"phase": 0}, **a)
            self.request("/api/auth", 401, **a)

    def test_window_background_order_and_isolation(self):
        self.start()
        a, view = self.unlock(self.codes[1])
        _, body = self.request(
            "/access/unlock",
            body={"step": "pin", "client": secrets.token_hex(32), "pin": self.data["pin"]},
            Cookie=a["Cookie"],
        )
        b = a | {"X-Window": json.loads(body)["window"]}
        with patch("news_hub.portal.time", wraps=time) as clock:
            start = clock.monotonic.return_value = time.monotonic()
            self.request("/access/sleep", body={"phase": 1}, **a)
            self.request("/api/auth", 401, **a)
            self.request("/media/2/1?view=" + view, 401, **a)
            self.request("/api/auth", **b)
            clock.monotonic.return_value = start + 299
            self.request("/access/sleep", body={"phase": 1}, **a)
            self.request("/access/visible", 409, {"phase": 0}, **a)
            self.request("/access/active", 409, {"phase": 0}, **a)
            clock.monotonic.return_value = start + 299.1
            self.request("/access/resume", body={"phase": 2}, **a)
            clock.monotonic.return_value = start + 300
            self.request("/access/resume", body={"phase": 2}, **a)
            self.request("/api/auth", **a)
            self.request("/access/sleep", 409, {"phase": 1}, **a)
            self.request("/api/auth", **a)
            self.request("/access/sleep", body={"phase": 3}, **a)
            self.request("/access/resume", 409, {"phase": 2}, **a)
            self.request("/access/visible", body={"phase": 0}, **b)
            clock.monotonic.return_value = start + 600
            self.request("/access/resume", 401, {"phase": 4}, **a)
            clock.monotonic.return_value = start + 604
            self.request("/access/resume", 401, {"phase": 4}, **a)
            self.request("/api/auth", 401, **a)
            self.request("/api/auth", 401, **b)
            self.request("/access/visible", body={"phase": 0}, **b)

    def test_reconnect_after_network_loss_and_missing_sleep(self):
        self.start()
        a, view = self.unlock(self.codes[1])
        token = a["Cookie"].split("=", 1)[1]
        row = self.owner.device(token)
        with patch("news_hub.portal.time", wraps=time) as clock:
            start = clock.monotonic.return_value = time.monotonic()
            clock.time.return_value = row["used"]
            self.request("/access/visible", body={"phase": 0}, **a)
            for elapsed, action, phase in ((301, "visible", 0), (301 + 15 + 299, "resume", 2)):
                clock.monotonic.return_value = start + elapsed
                clock.time.return_value = row["used"] + elapsed
                asyncio.run(self.portal.sweep_windows())
                self.request("/api/auth", 401, **a)
                self.request("/media/2/1?view=" + view, 401, **a)
                self.request("/access/active", 401, {"phase": 0}, **a)
                self.request("/access/devices", 401, {}, **a)
                res, _ = self.request("/access/" + action, body={"phase": phase}, **a)
                self.assertIsNone(res.getheader("set-cookie"))
                self.request("/api/auth", **a)
                self.assertEqual(self.owner.device(token)["used"], row["used"])
            self.request("/access/sleep", 409, {"phase": 1}, **a)
            clock.monotonic.return_value += 301
            self.request("/access/sleep", body={"phase": 3}, **a)
            self.request("/api/auth", 401, **a)
            self.request("/access/visible", 401, {"phase": 3}, **a)
            clock.monotonic.return_value += 300
            self.request("/access/resume", 401, {"phase": 4}, **a)
            self.request("/access/visible", 401, {"phase": 3}, **a)
            asyncio.run(self.portal.sweep_windows())
            self.assertEqual(self.portal.windows, {})

    def test_lock_after_network_loss_invalidates_recovery(self):
        self.start()
        a, _ = self.unlock(self.codes[1])
        with patch("news_hub.portal.time", wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic() + 301
            self.request("/access/lock", body={}, **a)
            self.request("/access/visible", 401, {"phase": 0}, **a)
            self.request("/access/resume", 401, {"phase": 2}, **a)

    def test_sleep_after_commit_preserves_receipts(self):
        self.start()
        a, _ = self.unlock(self.codes[1])
        with store.transaction(self.path) as db:
            store.read_to(db,"42",0)
            db.execute("UPDATE sources SET active=1 WHERE id='42'")
            for mid in (1, 2):
                store.ingest(db, "42", mid, 1, "fixture", 1, kind="channel")
        self.request("/api/decision",409,{"source":"42","mid":1,"label":"seen"},**a)
        _, payload = self.request("/api/timeline", **a)
        cards = {int(m["mid"]):m for m in json.loads(payload)["items"]}
        private = self.portal.private
        ready, release = threading.Event(), threading.Event()
        received = []

        async def delayed(scope, receive, send):
            async def wait_for_sleep(event):
                if event["type"] == "http.response.start":
                    received.append(scope["path"])
                    if len(received) == 3:
                        ready.set()
                    await asyncio.to_thread(release.wait, 5)
                await send(event)

            await private(scope, receive, wait_for_sleep)

        self.portal.private = delayed
        with ThreadPoolExecutor(3) as pool:
            writes = [
                pool.submit(self.request, "/api/decision", body={
                    "source": "42", "mid": mid, "label": label, "mode":"all",
                    "proof":cards[mid]["proof"],"stamp":cards[mid]["menuStamp"],"revision":1
                }, **a)
                for mid, label in ((1, "seen"), (2, "like"))
            ]
            writes.append(pool.submit(
                self.request, "/api/pilot/time", body={"mode": "all", "seconds": 7}, **a
            ))
            try:
                self.assertTrue(ready.wait(5))
                self.request("/access/sleep", body={"phase": 1}, **a)
                self.request("/api/pilot/time", 401, {"mode": "all", "seconds": 7}, **a)
            finally:
                release.set()
            for write in writes:
                write.result()
        self.request("/access/resume", body={"phase": 2}, **a)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT sum(seen) FROM posts").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT label FROM ratings").fetchone()[0], "like")
            self.assertEqual(db.execute("SELECT seconds FROM activity").fetchone()[0], 7)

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

    def test_video_poster_and_playback_after_switch(self):
        tg = SimpleNamespace(path=self.path, call=AsyncMock(), state="ready", me=1)
        with patch.dict(os.environ, self.env):
            self.portal = create_app(self.path, "demo", tg).state.portal
        r = tg.reader_state
        r.remember({
            "id": 10, "title": "Forum", "unread_count": 0,
            "type": {"@type": "chatTypeSupergroup", "supergroup_id": 82, "is_channel": False},
        })
        video = {
            "id": 1, "chat_id": 10, "date": 1, "topic_id": {"forum_topic_id": 2},
            "content": {"@type": "messageVideo", "video": {
                "video": {"id": 8, "size": 25},
                "thumbnail": {"format": {"@type": "thumbnailFormatJpeg"},
                              "file": {"id": 9, "size": 3}},
            }},
        }
        note = dict(video, id=2, content={
            "@type": "messageVideoNote", "video_note": {"video": {"id": 10, "size": 3}, "length": 180},
        })
        r.message = AsyncMock(side_effect=lambda cid, mid: {1: video, 2: note}[mid])
        r.chunk = AsyncMock(return_value=b"abc")
        r.dialogs.topic = AsyncMock()
        tg.call.return_value = {"messages": [note]}
        self.start()
        a, view = self.unlock(self.codes[1])
        r.views[view] = (10, 2)
        url = "/media/10/1?poster=true&view=" + view
        self.request(url + "&topic=3", 403, **a)
        self.assertEqual(self.request(url + "&topic=2", **a)[1], b"abc")
        r.chunk.assert_awaited_once_with(9, 0, 3)
        handle = window_id.set(view)
        try:
            grant = r.bundle([note])["playback"]
        finally:
            window_id.reset(handle)
        r.views[view] = (11, 0)
        self.request(url + "&topic=2", 403, **a)
        path = "/10/2?topic=2&playback=" + grant
        self.assertEqual(self.request("/media" + path + "&view=" + view, **a)[1], b"abc")
        r.chunk.assert_awaited_with(10, 0, 3)
        self.request("/media" + path + "&view=" + view + "&poster=true", 403, **a)
        self.request("/media" + path + "&view=" + view + "&preview=true", 403, **a)
        self.request("/media/download" + path + "&view=" + view, 403, **a)
        self.request("/api/playback" + path, 401)
        self.assertEqual(json.loads(self.request("/api/playback" + path, **a)[1]), {"next": None})
        group = {"@type": "supergroup", "id": 82, "is_channel": False, "is_forum": True,
                 "status": {"@type": "chatMemberStatusBanned", "banned_until_date": 0}}
        r.update({"@type": "updateSupergroup", "supergroup": group})
        r.chunk.reset_mock()
        self.request("/media" + path + "&view=" + view, 403, **a)
        self.request("/api/playback" + path, 403, **a)
        r.chunk.assert_not_awaited()
        r.views[view] = (10, 2)
        poster = url + "&topic=2"
        self.request(poster, 403, **a)
        r.update({"@type": "updateSupergroup", "supergroup": dict(
            group, status={"@type": "chatMemberStatusMember"}
        )})
        r.interactions.prepare = AsyncMock()
        tg.call.return_value = {"messages": [note, video]}
        r.views[view] = (10, 0)
        history = json.loads(self.request("/api/history/10", **a)[1])
        restored = history["messages"][-1]["playback"]
        self.request("/media" + path + "&view=" + view, 403, **a)
        self.request("/media" + path.replace(grant, restored) + "&view=" + view, **a)
        r.views[view] = (10, 2)

        def revoke(*args):
            r.unavailable(10)
            return b"abc"

        r.chunk.side_effect = revoke
        self.assertNotEqual(self.request(poster, 403, **a)[1], b"abc")
        r.chunk.reset_mock(side_effect=True)
        self.request(poster, 403, **a)
        r.chunk.assert_not_awaited()
        r.views[view] = (10, 0)
        history = json.loads(self.request("/api/history/10", **a)[1])
        fresh = history["messages"][-1]["playback"]
        self.assertNotEqual(fresh, grant)
        self.request("/media" + path + "&view=" + view, 403, **a)
        self.request("/media" + path.replace(grant, fresh) + "&view=" + view, **a)
        self.assertEqual(self.request(url, **a)[1], b"abc")
        r.chunk.reset_mock()

        async def restore(*args):
            r.unavailable(10)
            await r.history(10, 0, "first")
            return video

        r.message.side_effect = restore
        self.request(url, 403, **a)
        r.chunk.assert_not_awaited()
        self.request("/access/lock", body={}, **a)
        self.request("/media" + path + "&view=" + view, 401, **a)

    def test_source_health_is_read_only_and_requires_current_window(self):
        self.start()
        url = "/api/settings/source-health"
        self.request(url, 401)
        a, _ = self.unlock(self.codes[1])
        self.request(url, 401, Cookie=a["Cookie"])
        self.request(url, 403, Origin="https://other.example.org", **a)
        self.request(url, 404, {}, **a)
        report = json.loads(self.request(url, **a)[1])
        self.assertEqual(set(report), {"sourceHealth", "rankPaused", "samples"})
        self.assertEqual(report["sourceHealth"]["incidents"], [])
        self.assertFalse(report["rankPaused"])
        self.assertEqual(report["samples"], 0)
        self.request("/api/pilot", 404, **a)
        self.request("/access/lock", body={}, **a)
        self.request(url, 401, **a)

    def test_budget_settings_require_current_window(self):
        self.start()
        url = "/api/settings/budget"
        change = {"cents": 0, "revision": 0}
        self.request(url, 401)
        self.request(url, 401, change)
        a, _ = self.unlock(self.codes[1])
        self.request(url, 401, change, Cookie=a["Cookie"])
        self.request(url, 403, change, Origin="https://other.example.org", **a)
        self.assertEqual(json.loads(self.request(url, **a)[1])["cents"], 4000)
        for value in (True, -1, 1000000, 7.5, "900"):
            self.request(url, 422, dict(change, cents=value), **a)
        self.assertEqual(json.loads(self.request(url, 200, change, **a)[1])["remaining"], 0)
        self.request(url, 409, dict(change, cents=50), **a)
        self.assertEqual(json.loads(self.request(url, **a)[1])["revision"], 1)
        self.assertEqual(json.loads(self.request(url, **a)[1])["cents"], 0)

    def test_categorization_settings_and_versioned_rollback(self):
        url = "/api/settings/categorization"
        undo = url + "/rollback"
        change = {"expectedVersion": "v2"}
        with store.transaction(self.path) as db:
            db.execute("CREATE TABLE fixture(version TEXT)")
            db.execute("INSERT INTO fixture VALUES ('v2')")

        self.app.state.cloud = SimpleNamespace()
        snapshot = {
            "baseVersion": "v1",
            "rules": ["Тестовое правило"],
            "state": "waiting",
            "reason": "waiting",
            "nextScan": 1765101000,
            "decisions": 19,
            "totalDecisions": 27,
            "errors": [{"before": "economy", "after": "politics", "count": 4}],
            "history": [{
                "id": 1, "created": 1765001000, "before": "economy", "after": "politics",
                "baseline": "v1", "candidate": "v2", "state": "applied", "reason": "improved",
                "rule": "Тестовое правило", "controls": "test-set",
                "completed": 1765001100, "calls": 3, "spent": 0.04,
                "reserved": 0.05, "elapsed": 12.5,
                "scores": {"sol": {"paired": 12, "fixed": 2}, "luna": {"paired": 9, "fixed": 0}},
            }],
            "budget": {
                "analysis": {"spent": 0.23, "reserved": 0, "calls": 1},
                "evaluation": {"spent": 0.15, "reserved": 0.05, "calls": 2},
                "limit": 4,
            },
        }

        allowed = False

        def status(db, cloud):
            self.assertTrue(db.in_transaction)
            self.assertIs(cloud, self.app.state.cloud)
            version = db.execute("SELECT version FROM fixture").fetchone()[0]
            return dict(
                snapshot, activeVersion=version, rules=snapshot["rules"] if version == "v2" else [],
                history=[dict(snapshot["history"][0])], rollbackAllowed=allowed and version == "v2",
            )

        def active(db, cloud):
            return [{"baseline": "v1"}] if status(db, cloud)["rules"] else []

        def rollback(db, cloud, expected):
            if not allowed or status(db, cloud)["activeVersion"] != expected:
                raise HTTPException(409)
            db.execute("UPDATE fixture SET version='v1'")
            return "v1"

        module = SimpleNamespace(
            status=status, active=active, rollback=rollback, evidence=lambda db, trial: {1, 2, 3},
            prompt_controls=SimpleNamespace(controls=lambda: ("test-set", {})),
        )
        with patch("news_hub.categorization.learning", return_value=module):
            self.start()
            self.request(url, 401)
            self.request(undo, 401, change)
            a, _ = self.unlock(self.codes[1])
            self.request(url, 401, Cookie=a["Cookie"])
            self.request(undo, 401, change, Cookie=a["Cookie"])
            self.request(undo, 403, change, Origin="https://other.example.org", **a)
            self.request(undo, 403, change, **(a | {"X-Hub": "0"}))
            self.request(undo, 404, **a)
            self.request(url, 404, change, **a)
            for value in (None, True, 2, "", "v 2", "x" * 129):
                self.request(undo, 422, {"expectedVersion": value}, **a)
            self.request(undo, 422, dict(change, target="v1"), **a)
            history = [dict(snapshot["history"][0], examples=3)]
            initial = dict(
                snapshot, activeVersion="v2", rollbackVersion="v1", rollbackAllowed=True,
                history=history,
            )
            blocked = dict(initial, rollbackAllowed=False, rollbackVersion=None)
            self.assertEqual(json.loads(self.request(url, **a)[1]), blocked)
            self.request(undo, 409, change, **a)
            allowed = True
            self.assertEqual(json.loads(self.request(url, **a)[1]), initial)
            updated = dict(
                initial, activeVersion="v1", rules=[], rollbackVersion=None, rollbackAllowed=False
            )
            self.assertEqual(json.loads(self.request(undo, body=change, **a)[1]), updated)
            self.request(undo, 409, change, **a)
            self.assertEqual(json.loads(self.request(url, **a)[1]), updated)
            module.prompt_controls.controls = lambda: ("revised-set", {})
            previous = json.loads(self.request(url, **a)[1])["history"][0]
            self.assertEqual(previous["controls"], "test-set")
            self.assertIsNone(previous["scores"])
            self.request("/access/lock", body={}, **a)
            self.request(url, 401, **a)
            self.request(undo, 401, change, **a)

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
        self.request(
            "/access/unlock",
            body={"step": "pin", "client": secrets.token_hex(32), "pin": self.data["pin"]},
            Cookie=b["Cookie"],
        )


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

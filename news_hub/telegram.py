"""One native TDLib client owned by the ASGI event loop. No raw RPC over HTTP."""

import asyncio
import base64
import io
import json
import os
import time
from contextlib import suppress
from pathlib import Path

import segno

from . import store


class TelegramError(Exception):
    def __init__(self, code=503, *, channel_private=False):
        self.code = code
        self.channel_private = channel_private


def native():
    import tdjson

    tdjson.td_execute(b'{"@type":"setLogVerbosityLevel","new_verbosity_level":0}')
    return tdjson


def parameters():
    base = Path(os.environ["NEWS_HUB_TELEGRAM_DIR"])
    key = os.environ["NEWS_HUB_DB_KEY"]
    if not base.is_absolute() or len(base64.b64decode(key, validate=True)) != 32:
        raise ValueError("invalid telegram settings")
    return {
        "database_directory": str(base / "db"),
        "files_directory": str(base / "files"),
        "database_encryption_key": key,
        "use_message_database": False,
        "use_chat_info_database": False,
        "use_file_database": False,
        "use_secret_chats": False,
        "use_test_dc": False,
        "api_id": int(os.environ["TELEGRAM_API_ID"]),
        "api_hash": os.environ["TELEGRAM_API_HASH"],
        "system_language_code": "ru",
        "device_model": "Unofficial Telegram Hub",
        "system_version": "Linux",
        "application_version": "0.2",
    }


class Telegram:
    def __init__(self, path, config, lib=None):
        self.path = path
        self.config = config
        self.lib = lib
        self.state = "starting"
        self.connection = "connecting"
        self.version = None
        self.commit = None
        self.qr = None
        self.generation = 0
        self.changed = 0
        self.me = None
        self.closed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.pending = {}
        self.counter = 0
        self.tasks = set()
        self.reader = None
        self.stopping = False
        self.asked = 0

    def background(self, work):
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def send(self, method, **fields):
        self.counter += 1
        data = {"@type": method, "@extra": self.counter, **fields}
        self.lib.td_send(self.client, json.dumps(data).encode())
        return self.counter

    async def call(self, method, *, timeout=20, **fields):
        if self.stopping or self.closed.is_set():
            raise TelegramError()
        key = self.send(method, **fields)
        fut = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            item = await asyncio.wait_for(fut, timeout)
            if item["@type"] == "error":
                code = item["code"]
                channel_private = code in (400, 403) and item.get("message") in (
                    "CHANNEL_PRIVATE",
                    "CHANNEL_PUBLIC_GROUP_NA",
                    "Chat not found",
                    "Can't access the chat",
                )
                raise TelegramError(code, channel_private=channel_private)
            return item
        except TimeoutError:
            raise TelegramError(504) from None
        finally:
            self.pending.pop(key, None)

    async def start(self):
        self.lib = self.lib or native()
        self.client = self.lib.td_create_client_id()
        self.reader = asyncio.create_task(self.receive())
        self.send("getOption", name="version")
        self.send("getOption", name="commit_hash")
        self.send(
            "setOption",
            name="store_all_files_in_files_directory",
            value={"@type": "optionValueBoolean", "value": True},
        )

    async def close(self):
        self.stopping = True
        if self.reader and not self.reader.done():
            self.send("close")
            with suppress(TimeoutError):
                await asyncio.wait_for(self.closed.wait(), 15)
        for task in [*self.tasks, self.reader]:
            if task:
                task.cancel()
        await asyncio.gather(*self.tasks, self.reader, return_exceptions=True)

    async def receive(self):
        try:
            while not self.closed.is_set():
                raw = await asyncio.to_thread(self.lib.td_receive, 0.25)
                if not raw:
                    continue
                event = json.loads(raw)
                if event.get("@client_id", self.client) != self.client:
                    continue
                future = self.pending.get(event.get("@extra"))
                if future and not future.done():
                    future.set_result(event)
                elif event.get("@type") == "updateAuthorizationState":
                    self.authorization(event["authorization_state"])
                elif event.get("@type") == "updateConnectionState":
                    self.connection = event["state"]["@type"].removeprefix("connectionState")
                    if self.reader_state and self.connection != "Ready":
                        self.reader_state.reset_prompt_proofs()
                elif event.get("@type") == "updateOption":
                    if event["name"] in ("version", "commit_hash"):
                        setattr(
                            self,
                            "version" if event["name"] == "version" else "commit",
                            event["value"].get("value"),
                        )
                elif event.get("@extra") in (1, 2) and event["@type"] == "optionValueString":
                    setattr(self, "version" if event["@extra"] == 1 else "commit", event["value"])
                elif self.reader_state and event.get("@type", "").startswith("update"):
                    self.reader_state.update(event)
        finally:
            self.state = "closed"
            self.qr = None
            self.closed.set()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(TelegramError())

    def authorization(self, auth):
        kind = auth["@type"].removeprefix("authorizationState")
        self.qr = None
        self.generation += 1
        self.changed = time.monotonic()
        if kind == "WaitTdlibParameters":
            self.background(self.initialize(self.generation, True))
        elif kind == "WaitPhoneNumber":
            self.state = "available"
        elif kind == "WaitOtherDeviceConfirmation":
            self.state = "qr"
            buf = io.BytesIO()
            segno.make_qr(auth["link"], error="m").save(buf, kind="png", scale=8, border=4)
            self.qr = buf.getvalue()
        elif kind == "WaitPassword":
            self.state = "password"
        elif kind == "Ready":
            self.state = "connecting"
            self.background(self.initialize(self.generation, False))
        elif kind == "Closed":
            self.closed.set()
        elif kind in ("Closing", "LoggingOut"):
            self.state = "closing"
            self.me = None
            if self.reader_state:
                self.reader_state.clear()
        else:
            self.state = "unsupported"

    async def initialize(self, generation, setup):
        try:
            if setup:
                await self.call("setTdlibParameters", **self.config, timeout=45)
                return
            user = await self.call("getMe")
            if generation != self.generation:
                return
            with store.transaction(self.path) as db:
                if not store.bind_owner(db, str(user["id"])):
                    self.state = "mismatch"
                    return
            self.me = user["id"]
            self.state = "ready"
            if self.reader_state:
                self.reader_state.start()
        except (TelegramError, OSError, KeyError):
            if generation == self.generation:
                self.state = "error"

    async def login(self, password=None):
        async with self.lock:
            if password is None and self.state == "available":
                if time.monotonic() - self.asked < 5 and self.asked:
                    raise TelegramError(429)
                self.asked = time.monotonic()
                await self.call("requestQrCodeAuthentication", other_user_ids=[])
            elif password is not None and self.state == "password":
                await self.call("checkAuthenticationPassword", password=password)
            else:
                raise TelegramError(409)

    def status(self):
        return {
            "state": self.state,
            "generation": self.generation,
            "connection": self.connection,
            "version": self.version,
            "commit": self.commit,
        }

    reader_state = None

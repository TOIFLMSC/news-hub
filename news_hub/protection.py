"""Single-owner authentication. No session or key material in browser storage."""

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from cryptography.fernet import Fernet
from fastapi import HTTPException

DAY = 86400
TRUST = 30 * DAY
LOCK = 300
STEP_TTL = 300
MAX_ATTEMPTS = 64
COOKIE = "__Host-hub"
HASH = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def required(device, now):
    if not device or now - device["used"] >= TRUST:
        return "full"
    if now - device["used"] >= 7 * DAY or now - device["verified"] >= TRUST:
        return "code"
    return "pin"


def matches(encoded, value):
    try:
        return HASH.verify(encoded, value)
    except VerificationError:
        return False


def counter(secret, code, now):
    if re.fullmatch("[0-9]{6}", code):
        try:
            return pyotp.TOTP(secret).verify_and_get_timecode(code, for_time=now, valid_window=1)
        except pyotp.exceptions.OTPVerificationError:
            pass
    return -1


@dataclass
class Attempt:
    step: str
    binding: str
    expires: float
    failures: int = 0


class Owner:
    def __init__(self, path, key, pepper):
        self.path = path
        self.attempts = {}
        self.seal = Fernet(key)
        self.pepper = base64.urlsafe_b64decode(pepper)
        if len(self.pepper) != 32 or key == pepper:
            raise ValueError("distinct keys required")
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS web_owner (
                    id INTEGER PRIMARY KEY CHECK(id=1), login TEXT, password TEXT,
                    pin TEXT, secret BLOB, last_counter INTEGER);
                CREATE TABLE IF NOT EXISTS web_codes (code TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS web_devices (
                    id TEXT PRIMARY KEY, token TEXT UNIQUE, name TEXT, used INTEGER,
                    verified INTEGER, failures INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS web_limits (
                    bucket TEXT PRIMARY KEY, failures INTEGER, after INTEGER);
            """)

    @contextmanager
    def tx(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def pin(self, value):
        return hmac.digest(self.pepper, value.encode(), "sha256")

    def device(self, token):
        if not token:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT * FROM web_devices WHERE token=?", (digest(token),)
            ).fetchone()

    def configured(self):
        with closing(sqlite3.connect(self.path)) as db:
            return bool(db.execute("SELECT 1 FROM web_owner").fetchone())

    def trusted_devices(self):
        now = time.time()
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return {
                row["id"]
                for row in db.execute("SELECT id,used,verified FROM web_devices")
                if required(row, now) == "pin"
            }

    def factor(self, db, owner, code, now):
        if len(code) == 24:
            return bool(db.execute("DELETE FROM web_codes WHERE code=?", (digest(code),)).rowcount)
        count = counter(self.seal.decrypt(owner["secret"]).decode(), code, now)
        return bool(
            db.execute(
                "UPDATE web_owner SET last_counter=? WHERE last_counter<?", (count, count)
            ).rowcount
        )

    def enroll(self, secret, data):
        # Only reachable over the private, ticket-authenticated listener.
        now = int(time.time())
        login, password, pin = data.login.strip(), data.password, data.pin
        count = counter(secret, data.code, now)
        if not login or len(password) < 14 or not re.fullmatch("[0-9]{6}", pin) or count < 0:
            raise HTTPException(400)
        codes = [secrets.token_hex(12) for _ in range(8)]
        with self.tx() as db:
            old = db.execute("SELECT * FROM web_owner").fetchone()
            if old and not (
                matches(old["password"], data.old_password)
                and matches(old["pin"], self.pin(data.old_pin))
                and self.factor(db, old, data.old_code, now)
            ):
                raise HTTPException(403)
            db.execute("DELETE FROM web_devices")
            db.execute("DELETE FROM web_codes")
            db.execute("DELETE FROM web_limits")
            db.execute(
                "INSERT OR REPLACE INTO web_owner VALUES (1,?,?,?,?,?)",
                (
                    login,
                    HASH.hash(password),
                    HASH.hash(self.pin(pin)),
                    self.seal.encrypt(secret.encode()),
                    count,
                ),
            )
            db.executemany("INSERT INTO web_codes VALUES (?)", [(digest(c),) for c in codes])
            self.attempts.clear()
        return codes

    def _attempt(self, data, token, mode, owner):
        # Called under the same transaction as factor consumption. A page nonce
        # and a rotating continuation are separate from the final window token.
        now = time.monotonic()
        self.attempts = {k: a for k, a in self.attempts.items() if a.expires > now}
        binding = digest("|".join((data.client, digest(token), mode, digest(owner["password"]))))
        key = digest(getattr(data, "challenge", ""))
        pending = self.attempts.get(key)
        if getattr(data, "challenge", ""):
            if not pending or pending.binding != binding or pending.step != data.step:
                raise HTTPException(409)
            return key, pending
        if data.step != mode:
            raise HTTPException(409)
        return key, Attempt(mode, binding, now + STEP_TTL)

    def login(self, token, data, address, name):
        # Serialize the counter check, recovery consumption and attempt budget.
        with self.tx() as db:
            now = int(time.time())
            db.execute("DELETE FROM web_devices WHERE used<=?", (now - TRUST,))
            row = db.execute("SELECT * FROM web_devices WHERE token=?", (digest(token),)).fetchone()
            mode = required(row, now)
            owner = db.execute("SELECT * FROM web_owner").fetchone()
            if not owner:
                raise HTTPException(401)
            key, attempt = self._attempt(data, token, mode, owner)
            buckets = ["account", "ip:" + digest(address)]
            if row:
                buckets.append("device:" + row["id"])
            for bucket in buckets:
                limit = db.execute("SELECT * FROM web_limits WHERE bucket=?", (bucket,)).fetchone()
                if limit and limit["after"] > now:
                    raise HTTPException(429)
            if data.step == "full":
                good = matches(owner["password"], data.password) and secrets.compare_digest(
                    owner["login"].encode(), data.login.strip().encode()
                )
            elif data.step == "code":
                good = self.factor(db, owner, data.code, now)
            else:
                good = matches(owner["pin"], self.pin(data.pin))
            if not good:
                attempt.failures += 1
                if attempt.failures >= 5:
                    self.attempts.pop(key, None)
                db.execute("DELETE FROM web_limits WHERE after<?", (now - 3600,))
                for bucket in buckets:
                    db.execute(
                        """INSERT INTO web_limits VALUES (?,1,?)
                        ON CONFLICT(bucket) DO UPDATE SET failures=failures+1,
                        after=?+min(300,1<<min(failures,9))""",
                        (bucket, now + 1, now),
                    )
                if row:
                    db.execute(
                        "UPDATE web_devices SET failures=failures+1 WHERE id=?", (row["id"],)
                    )
                    db.execute("DELETE FROM web_devices WHERE failures>=5")
                if attempt.failures >= 5 or (row and row["failures"] >= 4):
                    # Sentinel instead of raising inside the transaction: the
                    # failed-attempt budget and revocation must commit.
                    return False
                return None
            self.attempts.pop(key, None)
            if data.step != "pin":
                while len(self.attempts) >= MAX_ATTEMPTS:
                    self.attempts.pop(next(iter(self.attempts)))
                challenge = secrets.token_urlsafe(32)
                attempt.step = "code" if data.step == "full" else "pin"
                attempt.expires = time.monotonic() + STEP_TTL
                self.attempts[digest(challenge)] = attempt
                return {"step": attempt.step, "challenge": challenge}
            db.executemany("DELETE FROM web_limits WHERE bucket=?", [(b,) for b in buckets])
            if not row:
                token = secrets.token_urlsafe(32)
                db.execute(
                    "INSERT INTO web_devices VALUES (?,?,?,?,?,0)",
                    (secrets.token_hex(12), digest(token), name, now, now),
                )
            else:
                db.execute(
                    "UPDATE web_devices SET used=?,verified=?,failures=0 WHERE id=?",
                    (now, now if mode == "code" else row["verified"], row["id"]),
                )
        return token

    def devices(self, current, revoke=""):
        with self.tx() as db:
            if revoke == "others":
                db.execute("DELETE FROM web_devices WHERE id<>?", (current,))
            elif revoke:
                db.execute("DELETE FROM web_devices WHERE id=?", (revoke,))
            return [
                dict(r, current=r["id"] == current)
                for r in db.execute(
                    "SELECT id,name,used FROM web_devices WHERE used>? ORDER BY used DESC",
                    (int(time.time()) - TRUST,),
                )
            ]

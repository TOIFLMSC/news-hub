"""Crash-safe attempt and spending ledger. No tokens for authentication or message bodies."""

import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from . import vision

SCHEMA = """CREATE TABLE IF NOT EXISTS calls(
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, month TEXT NOT NULL, model TEXT NOT NULL,
                started INTEGER NOT NULL, frames INTEGER NOT NULL, reserved INTEGER NOT NULL,
                state TEXT DEFAULT 'pending', actual TEXT, elapsed REAL,
                inp INTEGER,cached INTEGER,out INTEGER,reasoning INTEGER,cost INTEGER,
                sent INTEGER DEFAULT 0);"""
DOLLAR = 10**9
# The billing namespace is stable across instruction changes.
FEED_VERSION = "topics12.2"
PHOTO, TEXT = "gpt-6-luna", "gpt-6.2-sol"
LIMITS = {"probe": DOLLAR, "bench": 10 * DOLLAR, "feed": 40 * DOLLAR}


def improvement_cap(cap):
    return min(4 * DOLLAR, cap // 10)


class Paused(RuntimeError):
    pass


class PaidInput(Paused):
    """The same effective input already has a terminal receipt."""

    def __init__(self, stamp):
        super().__init__("paid_input")
        self.stamp = stamp


def input_digest(body):
    # Hash only the actual redacted text, sanitized images and model. Instructions,
    # Telegram metadata and download state cannot independently authorize a charge.
    payload = json.dumps([body["model"], body["input"]], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def uncertain_input(db, key):
    return db.execute(
        """SELECT 1 FROM cloud_attempts a LEFT JOIN calls c ON c.id=a.request
           WHERE a.id=? AND (c.kind IS NOT 'feed' OR c.cost IS NULL OR c.cost<0
           OR (c.state IN ('cancelled','http_429') AND c.cost!=0)
           OR c.state IS NULL OR c.state NOT IN ('ok','refusal','cancelled','http_429'))
           LIMIT 1""", (key,),
    ).fetchone() is not None


def paid_inputs(db, key):
    """Reject ambiguous history before deciding whether a result is reusable."""
    if uncertain_input(db, key):
        raise Paused("uncertain_input")
    previous = db.execute(
        """SELECT a.stamp,c.state,c.cost,i.digest FROM cloud_attempts a
           JOIN calls c ON c.id=a.request LEFT JOIN cloud_inputs i ON i.request=a.request
           WHERE a.id=? LIMIT 9""", (key,),
    ).fetchall()
    billed = []
    for stamp, state, cost, known in previous:
        if state in ("cancelled", "http_429") and cost == 0:
            continue
        billed.append((known, stamp))
    return billed, len(previous)


def check_input(db, key, digest):
    billed, count = paid_inputs(db, key)
    if count > 8:
        raise Paused("input_limit")
    if any(not known for known, _ in billed):
        raise Paused("legacy_input")
    for known, stamp in billed:
        if known == digest:
            raise PaidInput(stamp)
    if len(billed) >= 2 or count >= 8:
        raise Paused("input_limit")


class Meter:
    instructions = None
    feed_limit = None

    def __init__(self, path, paused=lambda: False, *, create=True):
        self.path = Path(path).resolve()
        self.paused = paused
        if not create:
            # A running worker must never replace a missing, truncated or invalid ledger.
            with self.db() as db:
                db.execute("SELECT id,kind,month,reserved,cost FROM calls LIMIT 0")
            return
        with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as db:
            db.execute(SCHEMA)

    def db(self):
        return closing(
            sqlite3.connect(
                self.path.as_uri() + "?mode=rw", uri=True, timeout=5, isolation_level=None
            )
        )

    def check_limit(self, db, kind, month, extra, work):
        if db.execute("SELECT 1 FROM calls WHERE cost>reserved").fetchone():
            raise Paused("rate_check")
        cap = self.feed_limit(db) if kind == "feed" and self.feed_limit else LIMITS[kind]
        totals = dict(
            db.execute(
                """SELECT kind,sum(coalesce(cost,reserved)) FROM calls
                   WHERE kind!='feed' OR month=? GROUP BY kind""",
                (month,),
            )
        )
        used = totals.get(kind, 0)
        if kind == "bench":
            used += totals.get("probe", 0)
        if used + extra > cap or (
            kind == "probe" and used + totals.get("bench", 0) + extra > LIMITS["bench"]
        ):
            raise Paused("budget")
        if work:
            spent = db.execute(
                """SELECT coalesce(sum(coalesce(cost,reserved)),0)
                   FROM prompt_work JOIN calls ON id=request WHERE month=?""",
                (month,),
            ).fetchone()[0]
            if spent + extra > improvement_cap(cap):
                raise Paused("improvement_budget")

    def confirm_reservation(self, identifier, kind, work):
        # Re-read the current limit after the last permission check. The
        # committed reservation already participates in both sums.
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            month = datetime.now(UTC).strftime("%Y-%m")
            if not db.execute(
                """SELECT 1 FROM calls WHERE id=? AND month=? AND kind=?
                   AND state='pending' AND cost IS NULL""",
                (identifier, month, kind),
            ).fetchone():
                raise Paused("budget")
            self.check_limit(db, kind, month, 0, work)
            db.commit()

    def reserve(self, kind, identifier, body, identity=None, *, prompt=None, work=None):
        if self.paused() or kind not in LIMITS:
            raise Paused("paused")
        model = body["model"]
        frames = len(body["input"][0]["content"]) - 1
        # UTF-8 byte bound on user text and schema, extra framing margin and a
        # conservative allowance per 1024px still. Reasoning counts in output.
        upper = 8192 + len(body["input"][0]["content"][0]["text"].encode()) + 8192 * frames
        upper += len(body.get("instructions", "").encode())
        pi, _, po = vision.PRICES[model]
        reserved = upper * pi + body["max_output_tokens"] * po
        digest = input_digest(body) if identity else None
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM calls WHERE id=?", (identifier,)).fetchone():
                raise Paused("duplicate")
            month = datetime.now(UTC).strftime("%Y-%m")
            if work and (kind != "feed" or identity or not prompt):
                raise ValueError("invalid improvement route")
            if identity:
                check_input(db, identity[0], digest)
            self.check_limit(db, kind, month, reserved, work)
            db.execute(
                """INSERT INTO calls(id,kind,month,model,started,frames,reserved)
                       VALUES(?,?,?,?,?,?,?)""",
                (identifier, kind, month, model, int(time.time()), frames, reserved),
            )
            if identity:
                db.execute("INSERT INTO cloud_attempts VALUES(?,?,?)", (identifier, *identity))
                db.execute("INSERT INTO cloud_inputs VALUES(?,?)", (identifier, digest))
            if prompt:
                db.execute(
                    "INSERT INTO prompt_calls VALUES(?,?,?)",
                    (identifier, prompt.version, len(prompt.decisions)),
                )
            if work:
                db.execute(
                    """INSERT INTO prompt_work(request,trial,phase,route,item)
                       VALUES(?,?,?,?,?)""",
                    (identifier, *work),
                )
            db.commit()

    @staticmethod
    def identifier(kind, tag, model):
        return hashlib.sha256(json.dumps([kind, tag, model]).encode()).hexdigest()

    def attempted(self, kind, tag, model):
        with self.db() as db:
            return (
                db.execute(
                    "SELECT 1 FROM calls WHERE id=?", (self.identifier(kind, tag, model),)
                ).fetchone()
                is not None
            )

    @staticmethod
    def tags(base):
        return [base, *([*base, "retry", n] for n in range(1, 4))]

    @classmethod
    def feed_ids(cls, key):
        return tuple(
            cls.identifier("feed", tag, model)
            for tag in cls.tags([FEED_VERSION, key])
            for model in (PHOTO, TEXT)
        )

    @classmethod
    def history(cls, db, base, models):
        """Require a contiguous, unambiguous chain across both model routes."""
        tags = cls.tags(base)
        requests = {
            cls.identifier("feed", tag, model): (index, model)
            for index, tag in enumerate(tags)
            for model in models
        }
        rows = {}
        for request, kind, model, state, cost, started in db.execute(
            """SELECT id,kind,model,state,cost,started FROM calls
               WHERE id IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(requests)),),
        ):
            index, expected = requests[request]
            if kind != "feed" or model != expected or index in rows:
                return None
            rows[index] = (state, cost, started, request)
        if set(rows) != set(range(len(rows))):
            return None
        return [rows[index] for index in range(len(rows))]

    @staticmethod
    def unbilled(row):
        return row[0] in {"http_429", "cancelled"} and row[1] == 0

    @classmethod
    def confirmed_request(cls, db, key, *, allow_refusal=False):
        """Find the terminal request after a complete chain of free attempts."""
        rows = cls.history(db, [FEED_VERSION, key], (PHOTO, TEXT))
        terminal = {"ok", "refusal"} if allow_refusal else {"ok"}
        if (
            rows
            and all(cls.unbilled(row) for row in rows[:-1])
            and rows[-1][0] in terminal
            and rows[-1][1] is not None
        ):
            return rows[-1][3]
        return None

    def next_tag(self, base, models):
        """Retry only confirmed, unbilled rate rejections or pre-transmission cancellation."""
        with self.db() as db:
            rows = self.history(db, base, models)
        if rows is None or not all(self.unbilled(row) for row in rows):
            return None
        for attempt, row in enumerate(rows):
            if row[0] == "http_429" and time.time() - row[2] < 60 * (2**attempt):
                raise Paused("cooldown")
        tags = self.tags(base)
        return tags[len(rows)] if len(rows) < len(tags) else None

    def analyze(
        self,
        kind,
        tag,
        model,
        post,
        key,
        transport=vision.request,
        valid=lambda: True,
        *,
        stage=None,
        identity=None,
        prompt=None,
        work=None,
    ):
        if stage is not None and kind != "feed":
            raise ValueError("only the feed may stage results")
        rule = work and work.phase == "analysis"
        body = vision.rule_payload(model, post) if rule else vision.payload(model, post)
        if prompt:
            body["instructions"] = prompt.instructions
        elif self.instructions:
            body["instructions"] = self.instructions
        identifier = self.identifier(kind, tag, model)
        if not valid():
            raise Paused("revoked")
        self.reserve(kind, identifier, body, identity, prompt=prompt, work=work)
        started = time.perf_counter()
        state = "unknown"
        actual = None
        usage = (None,) * 5
        result = None
        try:
            try:
                if self.paused() or not valid():
                    raise Paused("cancelled")
                self.confirm_reservation(identifier, kind, work)
            except Paused:
                state = "cancelled"
                usage = (0,) * 5
                raise
            status, answer = transport(key, body)
            if status != 200:
                state = f"http_{status}"
                if status in (400, 401, 403, 404, 422, 429):
                    usage = (0,) * 5
                if status in (400, 422) and isinstance(answer, dict):
                    code = (answer.get("error") or {}).get("code")
                    if code in {
                        "content_policy_violation",
                        "content_filter",
                        "invalid_image",
                        "invalid_image_format",
                        "image_parse_error",
                        "image_content_policy_violation",
                    }:
                        raise vision.Invalid("refusal")
                raise vision.Invalid(state)
            usage = vision.billed(model, answer)
            actual = answer["model"]
            result = vision.parse_rule(answer) if rule else vision.parse(answer, post)
            # A feed answer must reach disk before any more network I/O.
            # Its source stamp is checked again before it may be used.
            if stage is None and not valid():
                raise vision.Invalid("stale")
            state = "ok"
        except vision.Invalid as e:
            if re.fullmatch("[a-z_0-9]{1,32}", str(e)):
                state = str(e)
            raise
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            state = "malformed"
            raise vision.Invalid(state) from None
        finally:
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """UPDATE calls SET state=?,actual=?,elapsed=?,inp=?,cached=?,out=?,
                    reasoning=?,cost=? WHERE id=?""",
                    (state, actual, time.perf_counter() - started, *usage, identifier),
                )
                if stage is not None and state in {"ok", "refusal"}:
                    stage(db, result, "" if state == "ok" else "refusal")
                db.commit()
        return identifier, result

    def flush(self, send):
        """Redelivery is for the same receipt, never for the content."""
        with self.db() as db:
            for row in db.execute("""SELECT id,kind,coalesce(actual,model),started,inp+out,cost
                FROM calls WHERE sent=0 AND state NOT IN ('pending','cancelled')""").fetchall():
                rid, kind, model, started, tokens, cost = row
                receipt = {
                    "profile": "news.photo-context" if kind == "feed" else "news.openai-benchmark",
                    "model": model,
                    "request_id": rid,
                    "at": started,
                    "tokens": tokens,
                    "amount": cost / DOLLAR if cost is not None else None,
                }
                if send(receipt):
                    db.execute("UPDATE calls SET sent=1 WHERE id=?", (rid,))

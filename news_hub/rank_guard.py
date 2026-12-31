"""Bind a desktop pass to the training data and Telegram access it actually read."""

import secrets
import time
from dataclasses import dataclass, field

from fastapi import HTTPException

from . import pilot
from .channel_access import can_analyze


def changed():
    return HTTPException(409, "Обучающая выборка изменилась. Повтори синхронизацию.")


def profile(db, reader):
    """Use the same revision, suspension and repost rules as the desktop snapshot."""
    expected = {}
    waiting = set()
    cleanup_pending = False
    denied = reader.denied_sources | set(reader.dialogs.banned.values())
    offset = 0
    while True:
        rows = pilot.examples(db, True, offset, True)
        for row in rows:
            cid = int(row["source"])
            if cid in denied or cid in reader.left:
                continue
            chat = reader.chats.get(cid, {})
            permitted = (
                cid not in reader.pending_checks and can_analyze(reader, cid)
                and (not row["private"] or chat.get("visibility") == "private")
            )
            if row["excluded"]:
                if not permitted:
                    # The desktop owns the only copy of a manually excluded
                    # example. Missing chat metadata is not proof of revocation.
                    if chat.get("visibility") != "denied":
                        cleanup_pending = True
                    continue
            elif (
                cid not in reader.active or cid not in reader.checked
                or not permitted
            ):
                waiting.add(cid)
                continue
            key = pilot.identity(row)["key"]
            if row["context_stamp"]:
                key = pilot.token(key, row["context_stamp"])
            expected[key] = (
                cid, reader.access_epoch.get(cid, 0), row["label"], row["topic"],
                row["broad"], row["not_ad"], row["media"], row["private"], row["excluded"],
            )
        if len(rows) < 256:
            return expected, waiting, cleanup_pending
        offset += len(rows)


@dataclass
class Snapshot:
    version: int
    expected: dict
    ticket: int = field(default_factory=lambda: secrets.randbits(62) + (1 << 62))
    offset: int | None = 0
    seen: set = field(default_factory=set)
    samples: int = 0


class RankGuard:
    """The worker sends only a version between pages. Use a fresh one per pass.

    The service has one writer. A restart discards these tickets together with
    unpublished work. The persistent feedback version remains independent.
    """

    def __init__(self, reader):
        self.reader = reader
        self.snapshot = None
        self.running = None
        self.retry = False
        self.missing = set()
        self.retry_at = 0

    def delayed(self, expected):
        return time.monotonic() < self.retry_at and bool(self.missing & expected.keys())

    def paused(self, db):
        expected, waiting, _ = profile(db, self.reader)
        return bool(waiting) or self.delayed(expected)

    def pulse(self, db, status, state):
        expected, waiting, _ = profile(db, self.reader)
        paused = bool(waiting) or self.delayed(expected)
        status["rankPaused"] = paused
        # Remember a skipped pass even when the affected channels have no jobs.
        if self.retry or waiting & self.reader.transient_sources:
            db.execute("UPDATE pilot SET requested=1 WHERE NOT requested")
            status["requested"] = 1
            self.retry = False
        if paused:
            status["requested"] = 0
            status["cloudReady"] = False
            if state == "idle" and not status.get("cloud"):
                # The interval worker also wakes up on a non-empty queue.
                status["queued"] = 0
        if state == "running":
            self.snapshot = None if paused else Snapshot(status["version"], expected)
            if self.snapshot:
                status["version"] = self.snapshot.ticket

    def version(self, item):
        if hasattr(item, "run"):
            if not self.running or self.running[0] != item.run:
                raise changed()
            snapshot = self.running[1]
        else:
            snapshot = self.snapshot
        if snapshot:
            if item.version != snapshot.ticket:
                raise changed()
            return snapshot.version
        return item.version

    def page(self, item):
        snap = self.snapshot
        if (
            not snap or snap.ticket != item.version or snap.offset != item.offset
            or not item.topics or not item.ads
        ):
            raise changed()
        return snap

    def accept(self, db, item, reply, snap):
        if self.page(item) is not snap:
            raise changed()
        self.check(db, snap)
        if not all(reply[name].keys() <= snap.expected.keys() for name in ("labels", "meta", "texts")):
            raise changed()
        keys = reply["labels"].keys() & reply["meta"].keys()
        available = keys & (set(item.known) | reply["texts"].keys())
        snap.samples += sum(bool(reply["labels"][key]) for key in available - snap.seen)
        snap.seen.update(available)
        if reply["next"] is not None:
            snap.offset = reply["next"]
            return
        missing = {key for key in snap.expected.keys() - snap.seen if not snap.expected[key][-1]}
        if missing:
            self.retry = True
            self.retry_at = time.monotonic() + 60
            self.missing = missing
            raise changed()
        snap.offset = None

    def check(self, db, snap):
        expected, waiting, cleanup_pending = profile(db, self.reader)
        if waiting or expected != snap.expected:
            self.retry = True
            raise changed()
        return not cleanup_pending

    def begin(self, db, item):
        snap = self.snapshot
        if snap and item.version == snap.ticket:
            if snap.offset is not None:
                raise changed()
            self.check(db, snap)
            return snap
        # Legacy direct runs without a snapshot can only rank an empty profile.
        expected, waiting, _ = profile(db, self.reader)
        if expected or waiting or snap:
            raise changed()
        return Snapshot(item.version, expected, ticket=item.version)

    def started(self, run, snap):
        self.running = (run, snap)
        self.snapshot = None

    def current(self, db):
        return self.check(db, self.running[1])

    def publish(self, db, item):
        can_cleanup = self.current(db)
        snap = self.running[1]
        if snap.ticket != snap.version and item.samples != snap.samples:
            self.retry = True
            raise changed()
        return can_cleanup

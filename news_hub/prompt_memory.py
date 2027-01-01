"""VPS-only correction jobs. Only bounded, encrypted features survive reading."""

import asyncio
import json
import secrets
import time

from cryptography.fernet import InvalidToken
from fastapi import HTTPException

from . import albums, pilot, store, topic_prompt, vision_input, vision_source
from .channel_access import can_analyze
from .interactions import message_stamp
from .reader import combined
from .reply_series import permitted
from .telegram import TelegramError

ORIGIN_TTL = 48 * 3600
DECISION_TTL = 30 * 86400


def expire(db):
    now = int(time.time())
    db.execute("DELETE FROM prompt_origins WHERE created<=?", (now - ORIGIN_TTL,))
    db.execute("DELETE FROM prompt_decisions WHERE created<=?", (now - DECISION_TTL,))


def encrypt(cloud, data):
    return cloud.cipher.encrypt(json.dumps(data, ensure_ascii=False).encode())


def decrypt(cloud, blob):
    try:
        return json.loads(cloud.cipher.decrypt(blob))
    except (InvalidToken, ValueError):
        return None


def preserve_origin(db, cloud, address, key, stamp):
    """Older releases consumed the snapshot on first publication."""
    row = db.execute(
        """SELECT o.data,o.parts,o.parent,t.category,a.actual,v.version,c.data AS cache,
                  b.mid IS NOT NULL AS broad
           FROM cloud_topics t JOIN posts p USING(source,mid,revision)
           JOIN prompt_origins o USING(source,mid,revision)
           JOIN cloud_cache c USING(id,stamp,source,mid)
           JOIN cloud_attempts x USING(id,stamp) JOIN calls a ON a.id=x.request
           JOIN prompt_calls v ON v.request=a.id
           LEFT JOIN broad_topics b USING(source,mid,revision)
           WHERE t.source=? AND t.mid=? AND t.id=? AND t.stamp=?
           AND o.parent IS c.parent AND o.created=c.created AND c.created>?
           AND a.state='ok' AND a.cost IS NOT NULL AND a.kind='feed'
           AND NOT EXISTS(SELECT 1 FROM prompt_pending WHERE id=t.id AND stamp=t.stamp)""",
        (*address, key, stamp, time.time() - ORIGIN_TTL),
    ).fetchone()
    if not row:
        return
    origin = decrypt(cloud, row["data"])
    if not origin or (
        origin.get("model") != row["actual"] or origin.get("version") != row["version"]
        or origin.get("before") != row["category"] or not row["category"]
        or json.dumps(origin.get("parts")) != row["parts"]
    ):
        return
    cache = cloud.unpack(key, stamp, row["cache"])
    if cache["category"] != row["category"]:
        return
    original = pilot.token(
        key, origin.get("stamp"), origin.get("parent_stamp") or message_stamp([]),
        origin.get("reply"), "", bool(row["broad"]),
    )
    if original != stamp:
        # The child was shared alone. Only the parent's verified fingerprint
        # and membership may survive, never its text or derived features.
        _, _, _, _, reply, parent = cloud.tg.reader_state.vision_proofs[key]
        if (
            not parent or parent["mid"] != row["parent"] or reply != origin.get("reply")
            or not origin.get("parent_stamp") or origin.get("parent") != []
            or cache.get("parent") != ""
            or pilot.token(original, "restricted", True, False) != stamp
        ):
            return
    db.execute("INSERT INTO prompt_pending VALUES(?,?,?)", (key, stamp, row["data"]))


def publish(db, cloud, address, key, stamp, data, *, receipt_stamp=None):
    """Retain provenance only for the result actually published to this original."""
    db.execute("DELETE FROM prompt_origins WHERE source=? AND mid=?", address)
    # A later validation may return to this stamp. The encrypted snapshot is
    # tied to the cache row and removed by prompt_cache_retired at the same TTL.
    pending = db.execute(
        "SELECT data FROM prompt_pending WHERE id=? AND stamp=?", (key, stamp)
    ).fetchone()
    if not pending or not data["category"]:
        return
    origin = decrypt(cloud, pending[0])
    if not origin:
        return
    row = db.execute(
        """SELECT p.revision,c.parent,c.created,a.actual,v.version
           FROM posts p JOIN cloud_cache c USING(source,mid)
           JOIN cloud_attempts t ON t.id=c.id AND t.stamp=? JOIN calls a ON a.id=t.request
           JOIN prompt_calls v ON v.request=a.id
           WHERE c.id=? AND c.stamp=? AND a.state='ok'""",
        (receipt_stamp or stamp, key, stamp),
    ).fetchone()
    if row:
        revision, parent, created, model, version = row
        origin.update(before=data["category"], model=model, version=version)
        db.execute(
            "INSERT INTO prompt_origins VALUES(?,?,?,?,?,?,?)",
            (
                *address,
                revision,
                parent,
                created,
                encrypt(cloud, origin),
                json.dumps(origin["parts"]),
            ),
        )
        cloud.tg.reader_state.prompt_origins.add(
            (*address, origin["stamp"], origin["parent_stamp"])
        )


def snapshot(db, cloud, item, parts):
    """Use the verified original at edit time, including after body compaction."""
    key = (item.source, item.mid, item.revision)
    if not permitted(db, parts, editing=True):
        return None
    try:
        if not vision_source.check_parts(
            cloud.tg.reader_state, parts,
            {
                "source": item.source,
                "mid": item.mid,
                "revision": item.revision,
                "album": [p["id"] for p in parts] if albums.key(parts[-1]) else [],
            },
        ):
            return None
        text = vision_input.redact(combined(parts))
    except (HTTPException, vision_input.Invalid):
        return None
    stamp = message_stamp(parts)
    original = db.execute(
        """SELECT parent,data FROM prompt_origins WHERE (source,mid,revision)=(?,?,?)
           AND created>?""",
        (*key, time.time() - ORIGIN_TTL),
    ).fetchone()
    context = {
        "stamp": stamp,
        "reply": albums.parent(parts),
        "parent_stamp": None,
        "fingerprint": None,
        "text": topic_prompt.features(text),
        "parent": [],
        "photo": [],
        "before": None,
        "model": None,
        "version": None,
    }
    parent = None
    dependencies = [part["id"] for part in parts]
    if original:
        origin = decrypt(cloud, original["data"])
        if not origin or origin["stamp"] != stamp or origin["reply"] != albums.parent(parts):
            return None
        parent = original["parent"]
        dependencies = origin["parts"]
        context.update(
            {
                field: origin[field]
                for field in (
                    "before",
                    "model",
                    "version",
                    "parent",
                    "photo",
                    "parent_stamp",
                    "fingerprint",
                )
            }
        )
    else:
        # A local prediction or an older deployment can lack a cloud receipt.
        # Never attribute such a label to the current prompt.
        local = db.execute(
            """SELECT coalesce(c.category,t.category,a.category) category,
               CASE WHEN c.category IS NULL THEN coalesce(j.model,a.model) END model
               FROM posts p LEFT JOIN jobs j USING(source,mid)
               LEFT JOIN cloud_topics c USING(source,mid,revision)
               LEFT JOIN predictions t USING(source,mid,revision)
               LEFT JOIN audit a USING(source,mid,revision)
               WHERE (p.source,p.mid,p.revision)=(?,?,?)""",
            key,
        ).fetchone()
        if local:
            context.update(before=local["category"], model=local["model"])
    return (*key, parent, json.dumps(dependencies)), context


def previous(db, cloud, change):
    if not cloud or not change.series or change.topicSchema != 2:
        return []
    ids = {
        row[0]
        for item in change.items
        for row in db.execute(
            "SELECT decision FROM prompt_members WHERE source=? AND mid=?", (item.source, item.mid)
        )
    }
    snapshots = []
    for job in decisions(db, cloud, only=ids, unverified=True):
        members = db.execute(
            "SELECT source,mid,revision,parent,parts FROM prompt_members WHERE decision=? ORDER BY rowid",
            (job["id"],),
        ).fetchall()
        snapshots.append(
            {
                "id": job["id"],
                "created": job["created"],
                "after": job["after"],
                "contexts": job["contexts"],
                "members": [list(row) for row in members],
                "undo": job.get("undo", []),
            }
        )
    return snapshots


def save(db, cloud, job, members, *, restored=False):
    decision = job["id"]
    data = encrypt(cloud, {field: job[field] for field in ("after", "contexts", "undo")})
    db.execute(
        "INSERT INTO prompt_decisions VALUES(?,?,?,?,?)",
        (decision, members[0][0], job["created"], data, job["after"]),
    )
    db.executemany(
        "INSERT INTO prompt_members VALUES(?,?,?,?,?,?)",
        ((*member[:4], decision, member[4]) for member in members),
    )
    # Parent-dependent decisions require an independent check after a connectivity gap.
    reader = cloud.tg.reader_state
    reader.prompt_verified.discard(decision)
    reader.prompt_retry.pop(decision, None)
    if not restored and all(
        not c["parent_stamp"] or (*m[:2], c["stamp"], c["parent_stamp"]) in reader.prompt_origins
        for m, c in zip(members, job["contexts"], strict=True)
    ):
        reader.prompt_verified.add(decision)


def restore(db, cloud, original, change, verified):
    items = {(i.source, i.mid): i for i in change.items}
    for prior in original["undo"]:
        if prior["created"] <= time.time() - DECISION_TTL:
            continue
        for member, context in zip(prior["members"], prior["contexts"], strict=True):
            key = tuple(member[:2])
            item = items.get(key)
            if not item or item.restoreBroad or item.category != prior["after"]:
                break
            parts = verified[key]
            if (
                item.revision != member[2]
                or message_stamp(parts) != context["stamp"]
                or albums.parent(parts) != context["reply"]
                or not permitted(db, parts, editing=True)
            ):
                break
        else:
            save(db, cloud, prior, prior["members"], restored=True)


def record(db, cloud, change, verified, changed, previous):
    if not cloud or change.topicSchema != 2:
        return
    groups = [change.items] if change.series else [[item] for item in changed]
    if change.series and len(previous) == 1 and previous[0]["undo"]:
        original = previous[0]
        if (
            any(item.category is None or item.restoreBroad for item in change.items)
            or len({item.category for item in change.items}) > 1
        ):
            restore(db, cloud, original, change, verified)
            return
    for group in groups:
        target = group[0].category
        if not target or any(item.category != target or item.restoreBroad for item in group):
            continue
        members, contexts = [], []
        for item in group:
            result = snapshot(db, cloud, item, verified[item.source, item.mid])
            if not result:
                break
            member, context = result
            members.append(member)
            contexts.append(context)
        else:
            if change.series:
                # Some members already had the selected label. Merge their
                # earlier decisions even though their corrections were untouched.
                db.executemany(
                    """DELETE FROM prompt_decisions WHERE id IN
                       (SELECT decision FROM prompt_members WHERE source=? AND mid=?)""",
                    (m[:2] for m in members),
                )
            undo = [{**prior, "undo": []} for prior in previous]
            save(
                db,
                cloud,
                {
                    "id": secrets.token_hex(16),
                    "created": int(time.time()),
                    "after": target,
                    "contexts": contexts,
                    "undo": undo,
                },
                members,
            )


def decisions(db, cloud, *, exclude=(), only=None, unverified=False, limit=512, priority=False):
    """Filter before the window limit. The graph needs all live decisions as links."""
    if (
        not cloud
        or cloud.tg.state != "ready"
        or getattr(cloud.tg, "connection", "Ready") != "Ready"
    ):
        return
    ids = None if only is None else json.dumps(list(only))
    rows = db.execute(
        """SELECT d.id,d.source,d.created,d.data,d.category FROM prompt_decisions d
           JOIN sources s ON s.id=d.source WHERE s.active AND NOT s.excluded
           AND (? IS NULL OR d.id IN (SELECT value FROM json_each(?)))
           AND d.id NOT IN (SELECT value FROM json_each(?))
           AND d.created>? AND NOT EXISTS (
             SELECT 1 FROM prompt_members m
             LEFT JOIN posts p USING(source,mid,revision)
             LEFT JOIN corrections c USING(source,mid,revision)
             LEFT JOIN broad_topics b USING(source,mid,revision)
             LEFT JOIN ratings r USING(source,mid,revision)
             LEFT JOIN ad_flags f USING(source,mid)
             WHERE m.decision=d.id AND (p.mid IS NULL OR c.category IS NOT d.category OR b.mid IS NOT NULL
                    OR r.label='ad' OR f.mid IS NOT NULL))
           ORDER BY (? AND EXISTS (
             SELECT 1 FROM prompt_evidence e JOIN prompt_trials t ON t.id=e.trial
             WHERE e.decision=d.id AND t.state IN ('applied','analyzing','checking')
           )) DESC,d.created DESC,d.rowid DESC LIMIT ?""",
        (ids, ids, json.dumps(list(exclude)), time.time() - DECISION_TTL, priority, limit),
    )
    for row in rows:
        reader = cloud.tg.reader_state
        if not unverified and row["id"] not in reader.prompt_verified:
            continue
        if not vision_source.allowed(row, reader):
            continue
        data = decrypt(cloud, row["data"])
        if data and data["after"] == row["category"]:
            yield dict(id=row["id"], created=row["created"], **data)


async def refresh(cloud):
    """Revalidate one retained decision after an offline gap without holding up the feed."""
    reader = cloud.tg.reader_state
    epoch = reader.prompt_epoch
    now = time.monotonic()
    reader.prompt_retry = {k: v for k, v in reader.prompt_retry.items() if v > now}
    with vision_source.reading(cloud.path) as db:
        skip = reader.prompt_verified | reader.prompt_retry.keys()
        job = next(decisions(db, cloud, unverified=True, exclude=skip, priority=True), None)
        if not job:
            return
        members = db.execute(
            "SELECT * FROM prompt_members WHERE decision=? ORDER BY rowid", (job["id"],)
        ).fetchall()
        versions = {
            int(m["source"]): reader.content_versions.get(int(m["source"]), 0) for m in members
        }

    def current():
        return reader.prompt_epoch is epoch and all(
            can_analyze(reader, cid)
            and reader.content_versions.get(cid, 0) == version
            for cid, version in versions.items()
        )

    try:
        async with asyncio.timeout(6):
            for member, context in zip(members, job["contexts"], strict=True):
                cid = int(member["source"])
                for mid, expected in (
                    (member["mid"], context["stamp"]),
                    (member["parent"], context["parent_stamp"]),
                ):
                    if not expected:
                        continue
                    parts = await reader.parts(await reader.message(cid, mid))
                    if not parts or parts[-1]["id"] != mid or message_stamp(parts) != expected:
                        raise HTTPException(409)
                    if any(p["chat_id"] != cid for p in parts):
                        raise HTTPException(409)
                    if not vision_source.check_parts(
                        reader, parts,
                        {
                            "source": member["source"],
                            "mid": mid,
                            "revision": max(p.get("edit_date") or p["date"] for p in parts),
                            "album": [p["id"] for p in parts] if albums.key(parts[-1]) else [],
                        },
                    ):
                        raise HTTPException(409)
                    if mid == member["mid"] and albums.parent(parts) != context["reply"]:
                        raise HTTPException(409)
    except (HTTPException, TelegramError, TimeoutError) as exc:
        if isinstance(exc, TelegramError) and exc.code in (401, 429):
            raise
        # A late 404 cannot prove deletion after a concurrent loss of access.
        missing = isinstance(exc, TelegramError) and exc.code == 404
        if (isinstance(exc, HTTPException) or missing) and current():
            with store.transaction(cloud.path) as db:
                db.execute("DELETE FROM prompt_decisions WHERE id=?", (job["id"],))
        elif reader.prompt_epoch is epoch:
            reader.prompt_retry[job["id"]] = time.monotonic() + 180
        return
    if current():
        reader.prompt_verified.add(job["id"])


def similar(db, cloud, post, address, parent=None):
    """Match an action and a subject, never just a common word or a channel."""
    query = set(topic_prompt.features(post.text))
    query.update(topic_prompt.features(post.parent))
    if not (query & topic_prompt.ACTIONS.keys() and query & topic_prompt.SUBJECTS.keys()):
        return []
    excluded = {
        r[0]
        for r in db.execute(
            """SELECT decision FROM prompt_members
               WHERE source=? AND (mid IN (?,?) OR parent=?)""",
            (*address, parent, address[1]),
        )
    }
    scored = []
    for decision in decisions(db, cloud, exclude=excluded):
        best = None
        for context in decision["contexts"]:
            before = context["before"]
            if not context["version"] or not before or before == decision["after"]:
                continue
            terms = set(context["text"] + context["parent"] + context["photo"])
            shared = query & terms
            if not (shared & topic_prompt.ACTIONS.keys() and shared & topic_prompt.SUBJECTS.keys()):
                continue
            # Keep market moves and operations out of political examples even
            # when they share the same location and background event.
            if (query ^ terms) & {"цена", "операция", "угроза"}:
                continue
            score = len(shared) / len(query | terms)
            if score >= 0.4 and (best is None or score > best[0]):
                best = (score, (decision["id"], before, decision["after"], shared))
        if best:
            scored.append(best)
    scored.sort(key=lambda entry: entry[0], reverse=True)
    selected, seen = [], set()
    for _, example in scored:
        _, before, after, terms = example
        signature = before, after, topic_prompt.example_words(terms)
        if signature not in seen:
            selected.append(example)
            seen.add(signature)
        if len(selected) == 5:
            break
    return selected

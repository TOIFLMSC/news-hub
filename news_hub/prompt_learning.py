"""Daily analysis and paired validation on the VPS, using the shared feed ledger."""

import json
import sqlite3
import time
from collections import Counter, defaultdict
from typing import NamedTuple

from fastapi import HTTPException

from . import budget, pilot, prompt_controls, prompt_memory, store, topic_prompt, vision
from .channel_access import can_analyze
from .vision_meter import DOLLAR, Paused, improvement_cap

DAY = 86400
MINIMUM = 3
MAX_RULES = 5
MAX_EXAMPLES = 12
MODELS = {"sol": "gpt-6.2-sol", "luna": "gpt-6-luna"}


class Work(NamedTuple):
    trial: str
    phase: str
    route: str
    item: int


def evidence(db, trial):
    return {
        row[0] for row in db.execute("SELECT decision FROM prompt_evidence WHERE trial=?", (trial,))
    }


def rule(row):
    return row["before"], row["after"], row["action"], row["subject"]


def pending(db, cloud, only=None):
    """Distinguish unconfirmed retained decisions from revoked or deleted ones."""
    reader = cloud.tg.reader_state
    waiting = set()
    ids = None if only is None else json.dumps(list(only))
    for key, source in db.execute(
        """SELECT d.id,d.source FROM prompt_decisions d JOIN sources s ON s.id=d.source
           WHERE s.active AND NOT s.excluded AND d.created>?
           AND (? IS NULL OR d.id IN (SELECT value FROM json_each(?)))""",
        (time.time() - prompt_memory.DECISION_TTL, ids, ids),
    ):
        cid = int(source)
        chat = reader.chats.get(cid)
        if chat and not chat.get("channel"):
            continue
        if not can_analyze(reader, cid) or cid not in reader.checked or key not in reader.prompt_verified:
            waiting.add(key)
    return waiting


def awaiting_scan(db, cloud):
    """Only evidence referenced by an active or running trial can delay its progress."""
    required = {
        r[0]
        for r in db.execute(
            """SELECT e.decision FROM prompt_evidence e JOIN prompt_trials t ON t.id=e.trial
               WHERE t.state IN ('applied','analyzing','checking')"""
        )
    }
    return bool(required and pending(db, cloud, required))


def active(db, cloud, *, reconcile=False):
    """Only the valid prefix can affect a new feed call, even before the next scan."""
    if not cloud or cloud.tg.state != "ready":
        return []
    rows = db.execute("SELECT * FROM prompt_trials WHERE state='applied' ORDER BY rowid").fetchall()
    if not rows:
        return []
    valid = []
    for row in rows:
        parent = valid[-1]["id"] if valid else None
        baseline = topic_prompt.compose(cloud.instructions, rules=[rule(r) for r in valid])
        if (
            row["parent"] != parent
            or row["baseline"] != baseline.version
            or not inputs(db, cloud, row, unverified=reconcile)
            or row["controls"] != prompt_controls.controls()[0]
        ):
            if reconcile:
                finish(db, row, "expired", "stale")
            continue
        valid.append(row)
    return valid


def compose(db, cloud, examples=()):
    return topic_prompt.compose(
        cloud.instructions, examples, rules=[rule(row) for row in active(db, cloud)]
    )


def finish(db, row, state, reason):
    db.execute(
        "UPDATE prompt_trials SET state=?,reason=?,completed=? WHERE id=?",
        (state, reason, int(time.time()), row["id"]),
    )
    db.execute("UPDATE prompt_schedule SET reason=? WHERE id=1", (reason,))


def rollback_allowed(db, rows):
    if not rows:
        return False
    saved = [
        row["id"]
        for row in db.execute("SELECT id FROM prompt_trials WHERE state='applied' ORDER BY rowid")
    ]
    return saved == [row["id"] for row in rows]


def rollback(db, cloud, expected_version):
    rows = active(db, cloud)
    if not rollback_allowed(db, rows) or rows[-1]["candidate"] != expected_version:
        raise HTTPException(409, "Prompt version changed")
    finish(db, rows[-1], "rolled_back", "owner")
    if trial := running(db):
        finish(db, trial, "expired", "baseline_changed")
    return compose(db, cloud).version


def components(db, decisions):
    """Join every link first, including replies that will not contribute a vote."""
    parents = {d["id"]: d["id"] for d in decisions}
    owners = {}
    members = defaultdict(list)
    for member in db.execute(
        """SELECT m.decision,m.source,m.mid,m.parent,a.event FROM prompt_members m
           LEFT JOIN audit a USING(source,mid,revision) ORDER BY m.rowid"""
    ):
        if member["decision"] in parents:
            members[member["decision"]].append(member)

    def root(key):
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    for decision in decisions:
        key = decision["id"]
        for member, context in zip(members[key], decision["contexts"], strict=True):
            links = {
                (member["source"], mid)
                for mid in (member["mid"], member["parent"], context["reply"])
                if mid
            }
            if member["event"]:
                links.add(("event", member["event"]))
            if context["fingerprint"]:
                links.add(("content", context["fingerprint"]))
            for link in links:
                other = owners.setdefault(link, key)
                parents[root(key)] = root(other)
    return {key: root(key) for key in parents}


def groups(db, cloud, *, only=None, unverified=False):
    """Count at most one vote per connected story and topic pair."""
    decisions = list(prompt_memory.decisions(db, cloud, unverified=True, limit=-1))
    if not decisions:
        return {}
    roots = components(db, decisions)
    seen = defaultdict(set)
    collected = defaultdict(dict)
    for decision in decisions:
        key = decision["id"]
        if only is not None and key not in only:
            continue
        if not unverified and key not in cloud.tg.reader_state.prompt_verified:
            continue
        for context in decision["contexts"]:
            before, after = context["before"], decision["after"]
            if (
                not context["version"]
                or not context["fingerprint"]
                or not before
                or before == after
            ):
                continue
            pair = before, after
            terms = set(context["text"] + context["parent"] + context["photo"])
            if not (terms & topic_prompt.ACTIONS.keys() and terms & topic_prompt.SUBJECTS.keys()):
                continue
            if roots[key] in seen[pair]:
                continue
            collected[pair][key] = [t for t in topic_prompt.VOCABULARY if t in terms]
            seen[pair].add(roots[key])
    return collected


def schedule(db, cloud, rules):
    now = int(time.time())
    if db.execute("SELECT next_scan FROM prompt_schedule").fetchone()[0] > now:
        return None
    if len(rules) >= MAX_RULES:
        db.execute(
            "UPDATE prompt_schedule SET next_scan=?,reason='rule_limit' WHERE id=1", (now + DAY,)
        )
        return None
    used = {row[0] for row in db.execute("SELECT decision FROM prompt_evidence")}
    for pair, group in sorted(groups(db, cloud).items(), key=lambda g: -len(g[1])):
        ids = [key for key in group if key not in used][:MAX_EXAMPLES]
        if len(ids) < MINIMUM:
            continue
        db.execute(
            "UPDATE prompt_schedule SET next_scan=?,reason='waiting' WHERE id=1", (now + DAY,)
        )
        baseline = compose(db, cloud).version
        controls = prompt_controls.controls()[0]
        trial = pilot.token(baseline, controls, *pair, *sorted(ids))
        db.execute(
            """INSERT INTO prompt_trials(id,created,parent,baseline,controls,before,after,state)
               VALUES(?,?,?,?,?,?,?,'analyzing')""",
            (trial, now, rules[-1]["id"] if rules else None, baseline, controls, *pair),
        )
        db.executemany("INSERT INTO prompt_evidence VALUES(?,?)", ((trial, key) for key in ids))
        return db.execute("SELECT * FROM prompt_trials WHERE id=?", (trial,)).fetchone()
    if not pending(db, cloud) - used:
        db.execute(
            "UPDATE prompt_schedule SET next_scan=?,reason='waiting' WHERE id=1", (now + DAY,)
        )
    return None


def inputs(db, cloud, row, *, unverified=False):
    keys = evidence(db, row["id"])
    group = groups(db, cloud, only=keys, unverified=unverified).get(
        (row["before"], row["after"]), {}
    )
    if not keys <= group.keys() or len(keys) < MINIMUM:
        return None
    return [group[key] for key in sorted(keys)]


def current(db, cloud, row):
    if (
        row["controls"] != prompt_controls.controls()[0]
        or row["baseline"] != compose(db, cloud).version
    ):
        return False
    return bool(inputs(db, cloud, row))


def propose(db, cloud, row, answer):
    action, subject = answer["action"], answer["subject"]
    samples = inputs(db, cloud, row)
    if not samples or sum(action in terms and subject in terms for terms in samples) < MINIMUM:
        finish(db, row, "rejected", "unsupported")
        return
    previous = [rule(r) for r in active(db, cloud)]
    proposal = (row["before"], row["after"], action, subject)
    if not prompt_controls.boundary(proposal):
        return finish(db, row, "rejected", "no_coverage")
    if proposal in previous:
        finish(db, row, "rejected", "duplicate")
        return
    try:
        new = topic_prompt.compose(cloud.instructions, rules=[*previous, proposal])
    except ValueError:
        return finish(db, row, "rejected", "length")
    db.execute(
        """UPDATE prompt_trials SET state='checking',reason=NULL,action=?,subject=?,candidate=?
           WHERE id=? AND state='analyzing'""",
        (action, subject, new.version, row["id"]),
    )


def results(db, trial):
    return {
        (r["route"], r["item"], r["phase"]): r
        for r in db.execute(
            """SELECT w.*,c.state,c.actual,p.version FROM prompt_work w
               JOIN calls c ON c.id=w.request JOIN prompt_calls p ON p.request=c.id
               WHERE w.trial=? AND w.phase!='analysis' AND c.state='ok'""",
            (trial,),
        )
    }


def scores(db, row):
    pairs = prompt_controls.controls()[1]
    target, counter = prompt_controls.boundary(rule(row)) or (None, None)
    done = results(db, row["id"])
    refused = {
        tuple(r)
        for r in db.execute(
            """SELECT route,item FROM prompt_work JOIN calls ON id=request
               WHERE trial=? AND state='refusal'""",
            (row["id"],),
        )
    }
    scores = {}
    for route in MODELS:
        stats = Counter()
        classes = defaultdict(Counter)
        for (name, item), (label, _) in pairs.items():
            if name != route:
                continue
            stats["total"] += 1
            if (route, item) in refused:
                stats["refused"] += 1
                continue
            old, new = (done.get((route, item, side)) for side in ("baseline", "candidate"))
            if not old or not new:
                stats["missing"] += 1
                continue
            if old["uncertain"] or new["uncertain"]:
                stats["uncertain"] += 1
                continue
            if (
                old["actual"] != new["actual"]
                or old["version"] != row["baseline"]
                or new["version"] != row["candidate"]
            ):
                stats["mismatch"] += 1
                continue
            outcome = {
                (True, True): "correct",
                (True, False): "regressed",
                (False, True): "fixed",
                (False, False): "wrong",
            }[old["label"] == label, new["label"] == label]
            stats[outcome] += 1
            stats["paired"] += 1
            classes[label][outcome] += 1
            if item == target and outcome == "fixed" and old["label"] == row["before"]:
                stats["targetFixed"] += 1
            if item == target and new["label"] == label:
                stats["targetCorrect"] += 1
            if item == counter and new["label"] == label:
                stats["counterCorrect"] += 1
        scores[route] = {
            **{
                k: stats[k]
                for k in (
                    "total",
                    "missing",
                    "refused",
                    "uncertain",
                    "mismatch",
                    "paired",
                    "fixed",
                    "regressed",
                    "correct",
                    "wrong",
                    "targetFixed",
                    "targetCorrect",
                    "counterCorrect",
                )
            },
            "classes": {label: dict(counts) for label, counts in classes.items()},
        }
    return scores


def spending(db):
    result = {
        "limit": improvement_cap(budget.limit(db)) / DOLLAR,
        "analysis": {"spent": 0, "reserved": 0, "calls": 0},
        "evaluation": {"spent": 0, "reserved": 0, "calls": 0},
    }
    for phase, count, spent, held in db.execute(
        """SELECT CASE WHEN phase='analysis' THEN 'analysis' ELSE 'evaluation' END,
           count(*),coalesce(sum(cost),0),coalesce(sum(CASE WHEN cost IS NULL THEN reserved END),0)
           FROM prompt_work JOIN calls ON id=request WHERE month=? AND state!='cancelled'
           GROUP BY 1""",
        (budget.period(db)[0],),
    ):
        result[phase] = {"spent": spent / DOLLAR, "reserved": held / DOLLAR, "calls": count}
    return result


def status(db, cloud):
    """Owner settings read model. Never return original text, source IDs or model output."""
    rules = active(db, cloud)
    timer = db.execute("SELECT next_scan,reason FROM prompt_schedule").fetchone()
    work = running(db)
    history = []
    for row in db.execute("SELECT * FROM prompt_trials ORDER BY rowid DESC LIMIT 30"):
        calls = db.execute(
            """SELECT coalesce(sum(cost),0),coalesce(sum(elapsed),0),count(*),
                      coalesce(sum(CASE WHEN cost IS NULL THEN reserved END),0)
               FROM prompt_work JOIN calls ON id=request WHERE trial=? AND state!='cancelled'""",
            (row["id"],),
        ).fetchone()
        history.append(
            {
                **{
                    k: row[k]
                    for k in (
                        "id",
                        "created",
                        "completed",
                        "before",
                        "after",
                        "state",
                        "reason",
                        "baseline",
                        "candidate",
                        "controls",
                    )
                },
                "rule": topic_prompt.render_rule(rule(row)) if row["candidate"] else None,
                "scores": scores(db, row) if row["candidate"] else {},
                "spent": calls[0] / DOLLAR,
                "elapsed": calls[1],
                "calls": calls[2],
                "reserved": calls[3] / DOLLAR,
            }
        )
    errors = groups(db, cloud)
    reason = work["reason"] if work else timer["reason"]
    if (
        not cloud
        or cloud.tg.state != "ready"
        or getattr(cloud.tg, "connection", "Ready") != "Ready"
    ):
        reason = "offline"
    elif cloud.paused():
        reason = "paused"
    elif not budget.status(db)["remaining"]:
        reason = "budget"
    elif awaiting_scan(db, cloud) or (not work and pending(db, cloud)):
        reason = "scan"
    return {
        "activeVersion": compose(db, cloud).version if cloud else None,
        "baseVersion": topic_prompt.compose(cloud.instructions).version if cloud else None,
        "rules": [topic_prompt.render_rule(rule(r)) for r in rules],
        "rollbackAllowed": rollback_allowed(db, rules),
        "nextScan": timer["next_scan"],
        "state": "offline" if reason == "offline" else work["state"] if work else "waiting",
        "reason": reason,
        "decisions": len(list(prompt_memory.decisions(db, cloud, limit=-1))),
        "totalDecisions": db.execute(
            "SELECT count(*) FROM prompt_decisions WHERE created>?",
            (time.time() - prompt_memory.DECISION_TTL,),
        ).fetchone()[0],
        "errors": [
            {"before": before, "after": after, "count": len(group)}
            for (before, after), group in sorted(errors.items(), key=lambda g: -len(g[1]))
        ],
        "history": history,
        "budget": spending(db),
    }


def apply(db, cloud, row):
    if awaiting_scan(db, cloud):
        return
    if not current(db, cloud, row):
        return finish(db, row, "expired", "stale")
    costs = spending(db)
    usage = sum(costs[k]["spent"] + costs[k]["reserved"] for k in ("analysis", "evaluation"))
    if cloud.paused() or not budget.status(db)["remaining"] or usage > costs["limit"]:
        raise Paused("budget")
    stats = scores(db, row)
    if any(x["paired"] != x["total"] for x in stats.values()):
        return finish(db, row, "rejected", "incomplete")
    if any(x["regressed"] for x in stats.values()):
        return finish(db, row, "rejected", "regression")
    if any(not x["targetCorrect"] or not x["counterCorrect"] for x in stats.values()):
        return finish(db, row, "rejected", "boundary")
    if not any(x["targetFixed"] for x in stats.values()):
        return finish(db, row, "rejected", "no_gain")
    finish(db, row, "applied", "improved")


def next_work(db, cloud, row):
    trial = row["id"]
    if row["state"] == "analyzing":
        data = {"before": row["before"], "after": row["after"], "examples": inputs(db, cloud, row)}
        post = vision.Post(json.dumps(data, ensure_ascii=False))
        return Work(trial, "analysis", "sol", -1), post, topic_prompt.analysis_prompt()
    baseline = compose(db, cloud)
    rules = [rule(r) for r in active(db, cloud)]
    candidate = topic_prompt.compose(cloud.instructions, rules=[*rules, rule(row)])
    done = results(db, trial)
    for (route, item), (_, post) in prompt_controls.controls()[1].items():
        for phase, prompt in (("baseline", baseline), ("candidate", candidate)):
            if (route, item, phase) not in done:
                return Work(trial, phase, route, item), post, prompt
    return None


def running(db):
    return db.execute(
        "SELECT * FROM prompt_trials WHERE state IN ('analyzing','checking')"
    ).fetchone()


def step(cloud):
    """One paid operation at most. Every response and its receipt commit together."""
    if (
        cloud.paused()
        or cloud.tg.state != "ready"
        or getattr(cloud.tg, "connection", "Ready") != "Ready"
    ):
        return
    with store.transaction(cloud.path) as db:
        if awaiting_scan(db, cloud):
            return
        rules = active(db, cloud, reconcile=True)
        row = running(db)
        row = row or schedule(db, cloud, rules)
        if not row:
            return
        if not current(db, cloud, row):
            return finish(db, row, "expired", "stale")
        if row["state"] == "analyzing" and row["action"]:
            return propose(db, cloud, row, {"action": row["action"], "subject": row["subject"]})
        job = next_work(db, cloud, row)
        if not job:
            try:
                return apply(db, cloud, row)
            except Paused as exc:
                db.execute("UPDATE prompt_trials SET reason=? WHERE id=?", (str(exc), row["id"]))
                return
    work, post, prompt = job
    model = MODELS[work.route]
    try:
        tag = cloud.meter.next_tag(["prompt-learning1", *work], (model,))
    except Paused as exc:
        record_pause(cloud, row, exc)
        raise
    if not tag:
        with store.transaction(cloud.path) as db:
            live = running(db)
            if live and live["id"] == row["id"]:
                finish(db, row, "rejected", "unconfirmed")
        return

    def valid():
        with store.transaction(cloud.path) as db:
            live = running(db)
            return (
                not cloud.paused()
                and live
                and live["id"] == row["id"]
                and live["state"] == row["state"]
                and not awaiting_scan(db, cloud)
                and current(db, cloud, live)
            )

    def stage(db, result, reason):
        db.row_factory = sqlite3.Row
        live = running(db)
        if not live or live["id"] != row["id"]:
            return
        if reason:
            return finish(db, row, "rejected", "refusal")
        db.execute("UPDATE prompt_trials SET reason=NULL WHERE id=?", (row["id"],))
        if work.phase == "analysis":
            # Keep the validated, closed-vocabulary answer if access changes
            # while the paid analysis is in flight. Recheck before proposing.
            if (
                cloud.tg.state != "ready"
                or getattr(cloud.tg, "connection", "Ready") != "Ready"
                or awaiting_scan(db, cloud)
            ):
                db.execute(
                    "UPDATE prompt_trials SET action=?,subject=? WHERE id=?",
                    (result["action"], result["subject"], row["id"]),
                )
            elif current(db, cloud, row):
                propose(db, cloud, row, result)
            else:
                finish(db, row, "expired", "stale")
        else:
            request = cloud.meter.identifier("feed", tag, model)
            db.execute(
                "UPDATE prompt_work SET label=?,uncertain=? WHERE request=?",
                (
                    result["category"],
                    result["uncertain"]
                    or (work.route == "luna" and "photo" not in result["evidence"]),
                    request,
                ),
            )

    try:
        cloud.meter.analyze(
            "feed",
            tag,
            model,
            post,
            cloud.provider,
            transport=cloud.transport,
            valid=valid,
            stage=stage,
            prompt=prompt,
            work=work,
        )
    except Paused as exc:
        record_pause(cloud, row, exc)
        raise


def record_pause(cloud, row, exc):
    with store.transaction(cloud.path) as db:
        db.execute(
            "UPDATE prompt_trials SET reason=? WHERE id=? AND state IN ('analyzing','checking')",
            (str(exc), row["id"]),
        )

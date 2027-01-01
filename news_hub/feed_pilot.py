"""Blind sampling, explicit teaching and matched reading sessions for one account."""

import itertools
import json
import secrets
import statistics
import time
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import experiment, feed_evidence, feed_state, pilot
from .experiment import DAY, WINDOWS
from .feed_evidence import pct

RAND = secrets.SystemRandom()
ARMS = tuple(itertools.chain.from_iterable(itertools.permutations(("all", "A", "B"))))


class Answer(BaseModel):
    question: str = Field(pattern="^[a-f0-9]{32}$")
    answer: Literal["yes", "no", "skip"]
    reason: Literal["topic", "style", "repeat", "ad"] | None = None
    important: bool = False
    role: Literal["new", "copy", "update"] | None = None
    parent: str | None = Field(default=None, max_length=32)
    stamp: str | None = Field(default=None, max_length=64)


class EventLink(BaseModel):
    question: str = Field(pattern="^[a-f0-9]{32}$")
    role: Literal["new", "copy", "update"]
    parent: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")


class Control(BaseModel):
    links: list[EventLink] | None = Field(default=None, max_length=8)
    action: Literal[
        "start",
        "finish",
        "followup",
        "apply",
        "cancel",
        "rollback",
        "resume",
        "confirm",
        "skip_window",
        "incomplete",
    ]
    incomplete: bool = False
    device: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    day: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    question: str | None = Field(default=None, max_length=32)
    minutes: int | None = Field(default=None, ge=0, le=1440)
    trial: str | None = Field(default=None, max_length=32)


class Anchor(BaseModel):
    mode: Literal["selected"]
    source: str = Field(min_length=1, max_length=80)
    mid: int = Field(gt=0, lt=2**63)
    revision: int = Field(ge=0, lt=2**63)


def conflict():
    raise HTTPException(409, "Карточка или состояние изменились. Обнови ленту.")


def permitted(db, source, mid, verified):
    return (verified is None or source in json.loads(verified)) and db.execute(
        """
        SELECT 1 FROM sources s WHERE s.id=? AND s.active AND NOT s.excluded
        AND NOT EXISTS(SELECT 1 FROM left_channels WHERE id=s.id)
        AND NOT EXISTS(SELECT 1 FROM private_posts x
          WHERE x.source=s.id AND x.mid=? AND x.suspended)""",
        (source, mid),
    ).fetchone()


def plan(db):
    return db.execute("SELECT * FROM feed_plan").fetchone()


def phase(db, day):
    start = plan(db)["started"]
    return day - start // DAY if start else -1


def threshold(db, value):
    age = phase(db, int(time.time()) // DAY)
    if 7 <= age and value != plan(db)["threshold"]:
        if age < 60 and not plan(db)["disabled"]:
            raise HTTPException(
                409, "Порог зафиксирован. Приостанови сравнение, чтобы начать новый цикл."
            )
        pilot.invalidate(db)
        db.execute("""UPDATE feed_plan SET started=NULL,run_at=NULL,frozen=0,
                   cycle=cycle+1,opened=unixepoch(),trial_after=NULL""")
        db.execute("DELETE FROM feed_baseline")
        db.execute("DELETE FROM feed_scores")
        db.execute("UPDATE feed_guard SET details=NULL")
        db.execute("UPDATE feed_trials SET invalid=1 WHERE responded IS NULL")
    db.execute("UPDATE feed_plan SET threshold=?", (value,))


def reserve(db, day, task, verified, now):
    if (
        task == "window"
        and phase(db, day) > 13
        and (plan(db)["trial_after"] is not None or study(db, now)["ready"])
    ):
        return
    if db.execute("SELECT 1 FROM feed_questions WHERE day=? AND task=?", (day, task)).fetchone():
        return
    if task == "window":
        start = day * DAY + WINDOWS[phase(db, day)] * 3600
        rows = db.execute(
            """SELECT a.source,a.mid,a.revision,x.event,0 arm,coalesce(a.stamp,f.stamp) stamp
          FROM feed_arrivals a LEFT JOIN audit x USING(source,mid,revision)
          LEFT JOIN feed_first f USING(source,mid,revision)
          WHERE arrived>=? AND arrived<? ORDER BY arrived,a.rowid LIMIT 8""",
            (start, (day + 1) * DAY),
        ).fetchall()
        if len(rows) < 8 and now < (day + 1) * DAY:
            return
        selected = [(r, 1, 1) for r in rows]
    else:
        # A blind control is drawn only once per UTC day. Help never consumes a reserved case.
        rows = db.execute(
            """SELECT a.source,a.mid,a.revision,coalesce(x.fact,a.event) event,
            (score>=threshold AND ad.mid IS NULL) arm, x.stamp,
            abs(score-threshold) gap, json_extract(x.details,'$.eligible')=1
            AND (json_extract(x.details,'$.b')>=threshold)!=(score>=threshold) differs,
            (SELECT count(*) FROM ratings r WHERE r.source=a.source) support,
            a.published,a.created
          FROM audit a JOIN sources s ON s.id=a.source
          LEFT JOIN ad_audit ad USING(source,mid,revision)
          LEFT JOIN feed_first x USING(source,mid,revision)
          LEFT JOIN ratings r USING(source,mid,revision)
          WHERE s.active AND NOT s.excluded AND r.label IS NULL
          AND (? IS NULL OR a.source IN (SELECT value FROM json_each(?)))
          AND NOT EXISTS(SELECT 1 FROM feed_questions q
            WHERE (a.source,a.mid,a.revision)=(q.source,q.mid,q.revision))
          AND NOT EXISTS(SELECT 1 FROM feed_cohort c
            WHERE (a.source,a.mid,a.revision)=(c.source,c.mid,c.revision))
          AND NOT EXISTS(SELECT 1 FROM private_posts p WHERE (p.source,p.mid)=(a.source,a.mid) AND p.suspended)
          AND (?!='check' OR (x.details IS NOT NULL AND x.created>=(SELECT opened FROM feed_plan)))
          AND (?='full' OR (a.created>=? AND a.created<? AND EXISTS(
             SELECT 1 FROM jobs j JOIN posts p USING(source,mid)
             WHERE (j.source,j.mid,p.revision)=(a.source,a.mid,a.revision) AND NOT p.seen)
             AND NOT EXISTS (SELECT 1 FROM feed_views v
                WHERE (a.source,a.mid,a.revision)=(v.source,v.mid,v.revision))))
          ORDER BY a.created,a.source,a.mid""",
            (verified, verified, task, task, (day - 1) * DAY, (day + 1) * DAY),
        ).fetchall()
        selected = []
        # A full window is reserved before *any* optional question, including
        # when only a prefix has arrived or the owner skipped an earlier day.
        excluded = set()
        start = plan(db)["started"]
        if start:
            for offset, hour in WINDOWS.items():
                d = start // DAY + offset
                if d <= day:
                    excluded.update(
                        tuple(r)
                        for r in db.execute(
                            """SELECT source,mid,revision
                     FROM feed_arrivals WHERE arrived>=? AND arrived<? ORDER BY arrived,rowid LIMIT 8""",
                            (d * DAY + hour * 3600, (d + 1) * DAY),
                        )
                    )
        rows = [r for r in rows if tuple(r[:3]) not in excluded]
        if task == "check":
            for arm in (0, 1):
                group = [r for r in rows if r["arm"] == arm]
                n = len(group)
                k = min(4, n)
                selected.extend((r, n, k) for r in RAND.sample(group, k))
            RAND.shuffle(selected)
        elif task == "help":
            used = {
                r[0] for r in db.execute("SELECT event FROM feed_questions WHERE day=?", (day,))
            }
            for r in sorted(
                rows, key=lambda r: (not r["differs"], r["gap"], r["support"], -r["published"])
            ):
                if r["event"] in used:
                    continue
                selected.append((r, 1, 1))
                used.add(r["event"])
                if len(selected) == 2:
                    break
        else:
            selected = [(r, 1, 1) for r in rows]
    for r, n, k in selected:
        db.execute(
            """INSERT OR IGNORE INTO feed_questions
          (id,day,task,source,mid,revision,event,arm,size,taken,stamp,cycle)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,(SELECT cycle FROM feed_plan))""",
            (
                secrets.token_hex(16),
                day,
                task,
                r["source"],
                r["mid"],
                r["revision"],
                r["event"],
                r["arm"],
                n,
                k,
                r["stamp"],
            ),
        )


def take(db, task, verified):
    now = int(time.time())
    day = now // DAY
    # Do not let an earlier visit to help/full consume a scheduled control.
    if task in ("help", "full"):
        if phase(db, day) in WINDOWS:
            reserve(db, day, "window", verified, now)
        else:
            reserve(db, day, "check", verified, now)
    # Keep prior incomplete whole windows accessible, including a day with fewer than 8.
    if task == "check":
        for offset in WINDOWS:
            started = plan(db)["started"]
            if not started:
                break
            d = started // DAY + offset
            if d > day:
                break
            if offset > 13 and (plan(db)["trial_after"] is not None or study(db, now)["ready"]):
                break
            reserve(db, d, "window", verified, now)
            if (
                d == day
                or db.execute(
                    """SELECT 1 FROM feed_questions WHERE day=? AND task='window'
                 AND NOT EXISTS(SELECT 1 FROM feed_confirmed WHERE day=feed_questions.day)""",
                    (d,),
                ).fetchone()
            ):
                day, task = d, "window"
                break
    if task != "window":
        reserve(db, day, task, verified, now)
    rows = db.execute(
        """SELECT * FROM feed_questions WHERE (day=? OR task='full') AND task=? ORDER BY rowid""",
        (day, task),
    ).fetchall()
    progress = {
        "day": datetime.fromtimestamp(day * DAY, UTC).date().isoformat(),
        "total": len(rows),
        "done": 0,
        "window": task == "window",
        "blind": True,
        "prior": [],
    }
    candidate = None
    for i, q in enumerate(rows):
        valid = permitted(db, q["source"], q["mid"], verified)
        if not valid:
            db.execute("UPDATE feed_questions SET unavailable=1 WHERE id=?", (q["id"],))
        if q["answer"] or q["unavailable"] or not valid:
            progress["done"] += 1
            if task == "window" and q["answer"] in ("yes", "no") and valid and not q["unavailable"]:
                progress["prior"].append({"question": q["id"], "title": f"Публикация №{i + 1}"})
        elif not candidate:
            candidate = dict(q)
    if task == "window" and rows and not candidate:
        final = db.execute("SELECT confirmed FROM feed_confirmed WHERE day=?", (day,)).fetchone()
        progress["needsConfirmation"] = final is None
        if final is not None:
            progress["skipped"] = not final[0]
            return None, progress
        titles = {r["question"]: r["title"] for r in progress["prior"]}
        progress["summary"] = [
            {
                "title": titles.get(q["id"], f"Публикация №{i + 1}"),
                "question": q["id"],
                "parent": q["parent"] if q["parent"] in titles else None,
                "original": None,
                "answer": q["answer"],
                "role": q["role"],
                "parentTitle": titles.get(q["parent"]),
            }
            for i, q in enumerate(rows)
        ]
    return candidate, progress


def presented(db, q, stamp):
    key = q["source"], q["mid"], q["revision"]
    familiar = db.execute(
        """SELECT 1 FROM feed_views WHERE (source,mid,revision)=(?,?,?)
        UNION ALL SELECT 1 FROM ratings WHERE (source,mid,revision)=(?,?,?)""",
        (*key, *key),
    ).fetchone()
    if not db.execute(
        """UPDATE feed_questions SET shown=coalesce(shown,unixepoch()),stamp=?,
        familiar=max(familiar,?) WHERE id=? AND answer IS NULL AND NOT unavailable AND
        (stamp IS NULL OR stamp=?)""",
        (stamp, int(bool(familiar)), q["id"], stamp),
    ).rowcount:
        conflict()
    return not familiar


def training_label(q):
    return "like" if q["answer"] == "yes" else q["reason"] or "dislike"


def apply_vote(db, q):
    key = q["source"], q["mid"], q["revision"]
    if q["reason"] == "ad":
        # A review answer is never an instruction to hide the original.
        db.execute("UPDATE feed_questions SET applied=unixepoch() WHERE id=?", (q["id"],))
        return
    if db.execute("SELECT 1 FROM ratings WHERE (source,mid,revision)=(?,?,?)", key).fetchone():
        conflict()
    if not feed_state.teach(
        db, *key, training_label(q), "help" if q["task"] == "help" else "review", stamp=q["stamp"]
    ):
        conflict()
    experiment.preserve(db, key)
    db.execute("UPDATE feed_questions SET applied=unixepoch() WHERE id=?", (q["id"],))


def closed(db, q, day):
    age = phase(db, q["day"])
    end = q["day"] + 1 if age < 0 or age >= 14 else q["day"] + (7 if age < 7 else 14) - age
    return day >= end and q["task"] != "help" and q["answer"] in ("yes", "no") and not q["applied"]


def record(db, item, q):
    if q["answer"]:
        if (q["answer"], q["reason"], q["important"], q["role"], q["parent"]) != (
            item.answer,
            item.reason,
            int(item.important),
            item.role,
            item.parent,
        ):
            conflict()
        return
    if (item.important and item.answer != "yes") or (item.reason and item.answer != "no"):
        conflict()
    if bool(item.role) != (q["task"] == "window" and item.answer != "skip"):
        conflict()
    if bool(item.parent) != (item.role in ("copy", "update")):
        conflict()
    if (
        item.role in ("copy", "update")
        and not db.execute(
            """SELECT 1 FROM feed_questions WHERE id=? AND day=? AND task='window'
            AND answer IN ('yes','no') AND NOT unavailable
            AND rowid < (SELECT rowid FROM feed_questions WHERE id=?)""",
            (item.parent, q["day"], q["id"]),
        ).fetchone()
    ):
        conflict()
    db.execute(
        """UPDATE feed_questions SET answer=?,reason=?,important=?,answered=unixepoch(),
        role=?,parent=?, familiar=max(familiar,EXISTS(SELECT 1 FROM feed_views v WHERE
          (v.source,v.mid,v.revision)=(feed_questions.source,feed_questions.mid,feed_questions.revision)))
        WHERE id=?""",
        (item.answer, item.reason, item.important, item.role, item.parent, item.question),
    )
    if q["task"] == "help" and item.answer != "skip":
        apply_vote(db, dict(q, answer=item.answer, reason=item.reason))


def trial_mode(db, trial, mode):
    if not trial:
        return "A"
    t = db.execute(
        """SELECT arm FROM feed_trials WHERE id=? AND finished IS NULL
        AND NOT invalid AND started>unixepoch()-86400""",
        (trial,),
    ).fetchone()
    if not t or mode != ("all" if t[0] == "all" else "selected"):
        conflict()
    return t[0]


def timing(db, item):
    if item.mode == "review":
        task = getattr(item, "task", None) or "unknown"
        db.execute(
            """INSERT INTO feed_effort SELECT cycle,unixepoch()/86400,?,?
            FROM feed_plan WHERE id=1 ON CONFLICT(cycle,day,task)
            DO UPDATE SET seconds=seconds+excluded.seconds""",
            (task, item.seconds),
        )
        if task in ("window", "full"):
            return
    if not item.trial:
        return
    row = db.execute("SELECT * FROM feed_trials WHERE id=?", (item.trial,)).fetchone()
    now = int(time.time())
    if not row or now >= row["started"] + DAY or row["invalid"]:
        return
    target = "all" if row["arm"] == "all" else "selected"
    kind = (
        "support"
        if item.mode == "review"
        else "seconds"
        if item.mode == target and not row["finished"]
        else "catchup"
        if item.mode in ("all", "selected", "missed")
        else None
    )
    if kind:
        if kind != "support":
            matches = [
                bool(
                    db.execute(
                        """SELECT 1 FROM feed_cohort
                    WHERE trial=? AND (source,mid,revision)=(?,?,?) AND (? OR chosen)""",
                        (item.trial, ref.source, ref.mid, ref.revision, kind == "catchup"),
                    ).fetchone()
                )
                for ref in item.references
            ]
            if not any(matches):
                return
            if not all(matches):
                # Attribution of a mixed interval is unknown. Keep reading, exclude the cost.
                db.execute("UPDATE feed_trials SET remaining=-1 WHERE id=?", (item.trial,))
                return
        if (
            row["device"]
            and pilot.token(item.trial, getattr(item, "device", None)) != row["device"]
        ):
            db.execute("UPDATE feed_trials SET remaining=-1 WHERE id=?", (item.trial,))
            return
        first = max(row["started"], now - item.seconds)
        n = db.executemany(
            "INSERT OR IGNORE INTO feed_clock VALUES(?,?,?)",
            [(item.trial, t, kind) for t in range(first, now)],
        ).rowcount
        db.execute(f"UPDATE feed_trials SET {kind}={kind}+? WHERE id=?", (n, item.trial))


def summarize(rows):
    full = []
    reading = []
    reasons = Counter()
    costs = []
    for i in range(0, len(rows), 3):
        chunk = rows[i : i + 3]
        if len(chunk) < 3:
            break
        # Dates may differ. Compare wall clock times on a circle across UTC midnight.
        same_time = all(
            min((a["started"] - b["started"]) % DAY, (b["started"] - a["started"]) % DAY) <= 3600
            for a, b in itertools.combinations(chunk, 2)
        )
        comparable = same_time and len({x["sources"] for x in chunk}) == 1
        for metric, delta in (("total", 0.20), ("media", 0.15)):
            values = [x[metric] for x in chunk]
            if metric == "media":
                values = [x["media"] / max(1, x["total"]) for x in chunk]
            comparable &= max(values) - min(values) <= delta * (
                statistics.mean(values) if metric == "total" else 1
            )
        by = {r["arm"]: r for r in chunk}
        # One primary reason per excluded triple, so denominators reconcile.
        if any(r["invalid"] for r in chunk):
            reasons["cancelled"] += 1
            continue
        if not comparable or set(by) != {"all", "A", "B"}:
            reasons["mismatch"] += 1
            continue
        if any(not r["finished"] for r in chunk):
            reasons["unfinished"] += 1
            continue
        if any(r["remaining"] == -1 or not r["seconds"] for r in chunk):
            reasons["interval"] += 1
            continue
        if any(r["remaining"] != 0 for r in chunk):
            reasons["unread"] += 1
            continue
        reading.append(1 - by["B"]["seconds"] / by["all"]["seconds"])
        if any(r["external"] is None or not r["responded"] for r in chunk):
            reasons["pending" if any(not r["responded"] for r in chunk) else "external"] += 1
            continue
        costs.append(by)
        cost = {
            k: v["seconds"] + v["catchup"] + v["support"] + v["external"] for k, v in by.items()
        }
        full.append((1 - cost["B"] / cost["all"], 1 - cost["B"] / cost["A"]))
    return {
        "count": len(full),
        "excluded": sum(reasons.values()),
        "reasons": dict(reasons),
        "partial": len(rows) % 3,
        "seconds": {
            k: {
                m: sum(group[k][m] for group in costs)
                for m in ("seconds", "support", "catchup", "external")
            }
            for k in ("all", "A", "B")
        },
        "reading": statistics.median(reading) if reading else None,
        "total": statistics.median(x[0] for x in full) if full else None,
        "vsA": statistics.median(x[1] for x in full) if full else None,
    }


def ratio(n, d):
    return n / d if d else None


def quality(rows, variant):
    total = useful = kept = hit = unknown = missed = uncertain = important = 0
    for r in rows:
        if r["familiar"] and r["task"] != "window":
            continue
        weight = r["size"] / r["taken"]
        selected = r[variant]
        if selected is None:
            if r["task"] != "window":
                continue
            selected = False
        if r["answer"] not in ("yes", "no") or r["unavailable"] or r["familiar"]:
            if selected:
                uncertain += weight
            else:
                unknown += weight
            continue
        yes = r["answer"] == "yes"
        total += weight
        useful += weight * yes
        kept += weight * selected
        hit += weight * yes * selected
        if yes and not selected:
            missed += weight
            important += int(r["important"])
    return {
        "precision": ratio(hit, kept),
        "recall": ratio(hit, useful),
        "low": ratio(hit, useful + unknown),
        "high": ratio(hit + uncertain, useful + uncertain),
        "lost": important,
        "missed": missed,
        "hit": hit,
        "useful": useful,
        "selected": kept,
        "reviewed": total,
        "unknown": uncertain + unknown,
    }


def sensitivity(rows, start, end, threshold):
    """Replay the same resolved first-week controls, without changing the feed."""
    if not start or threshold is None:
        return []
    sample = [
        r
        for r in rows
        if r["task"] == "check"
        and start // DAY <= r["day"] < end // DAY
        and r["answer"] in ("yes", "no")
        and not r["unavailable"]
        and not r["familiar"]
        and r["created"]
        and r["shown"]
        and r["answered"]
        and start <= r["created"] < r["shown"] <= r["answered"] < end
        and r["A"] is not None
        and r["b"] is not None
    ]
    if not sample:
        return []
    # Move the cut, never round a score or change the original sampling weights.
    cuts = {float(Decimal(str(threshold)) + Decimal(i) / 100) for i in (-5, 0, 5)}
    output = []
    for cut in sorted(t for t in cuts if 0.05 <= t <= 0.95):
        trial = [
            dict(
                r,
                A=int(not r["ad"] and r["score"] >= cut),
                b=int(not r["ad"] and r["effective"] >= cut),
            )
            for r in sample
        ]
        output.append(
            {
                "threshold": cut,
                "current": cut == threshold,
                "count": len(sample),
                "fallback": sum(not r["eligible"] for r in sample),
                "A": quality(trial, "A"),
                "b": quality(trial, "b"),
            }
        )
    return output


def study(db, now):
    start = plan(db)["started"]
    after = (start // DAY + 7) * DAY if start else now + 1
    rows = []
    pending = False
    for r in db.execute(
        """SELECT q.*,a.score,a.threshold,a.created,a.published,f.details,f.fact,
        ad.mid IS NOT NULL ad,f.stamp decision_stamp,
        l.mid IS NOT NULL lost,c.confirmed checked
        FROM feed_questions q LEFT JOIN audit a USING(source,mid,revision)
        LEFT JOIN feed_first f USING(source,mid,revision)
        LEFT JOIN feed_losses l USING(source,mid,revision)
        LEFT JOIN feed_confirmed c USING(day)
        LEFT JOIN ad_audit ad USING(source,mid,revision)
        WHERE q.task IN ('check','window') AND q.day>=? AND q.cycle=(SELECT cycle FROM feed_plan)
        ORDER BY q.day,q.rowid""",
        (now // DAY - 60,),
    ):
        # No aggregate, including counts, may reveal the model's decision
        # before the user has finished independent labelling.
        if r["task"] == "window" and r["checked"] is None:
            pending = True
            continue
        d = dict(r)
        if r["stamp"] and r["decision_stamp"] and r["stamp"] != r["decision_stamp"]:
            d["unavailable"] = 1
        details = json.loads(r["details"] or "{}")
        d["eligible"] = bool(details.get("eligible"))
        if details and not d["eligible"]:
            details = {"b": r["score"]}
        d["effective"] = details.get("b")
        d["A"] = None if r["score"] is None else int(not r["ad"] and r["score"] >= r["threshold"])
        for variant in ("b", "b0", "recent", "tfidf", "channel", "neighbors", "a0"):
            d[variant] = (
                int(not r["ad"] and details[variant] >= r["threshold"])
                if variant in details and (not r["shown"] or r["created"] < r["shown"])
                else None
            )
        if r["shown"] and r["created"] and r["created"] >= r["shown"]:
            d["A"] = None
        for k in ("A", "b"):
            d[k + "_served"] = int(bool(d[k]) and not r["lost"])
        rows.append(d)
    # Keep the safety veto independent from the display filter, including
    # known losses in an unfinished draw left open across midnight.
    important_loss = any(
        r["task"] == "check"
        and r["day"] >= after // DAY
        and r["A"]
        and r["b"] == 0
        and r["created"] >= after
        and r["answer"] == "yes"
        and r["important"]
        for r in rows
    )
    # The draw has fixed quotas per arm. Publishing even aggregate results
    # for a prefix could disclose which arm the final question belongs to.
    blind = {
        r["day"]
        for r in rows
        if r["task"] == "check"
        and not r["answer"]
        and not r["unavailable"]
        and (r["day"] >= now // DAY or r["shown"] is not None)
    }
    rows = [r for r in rows if r["task"] != "check" or r["day"] not in blind]
    random = [r for r in rows if r["task"] == "check" and r["b"] is not None]
    confirmed = [r for r in random if r["day"] >= after // DAY and r["created"] >= after]
    full = [r for r in rows if r["task"] == "window" and r["day"] >= after // DAY]
    # Compare each baseline to A on exactly the rows where both were scored.
    comparisons = {k: quality(confirmed, k) for k in ("A", "b")}
    for v in ("b0", "recent", "channel", "tfidf", "neighbors", "a0"):
        paired = [x for x in confirmed if x[v] is not None]
        comparisons[v] = quality(paired, v)
        comparisons[v]["reference"] = quality(paired, "A")
    # Reconstruct a trial on the window's own snapshot. Keep raw threshold
    # decisions separate from the list a reader would get after folding.
    facts = set()
    losses = Counter()
    for r in sorted(full, key=lambda x: (x["day"], x["published"] or 0, x["source"], x["mid"])):
        fact = (r["day"], r["fact"])
        folded = bool(r["b"] and r["fact"] and fact in facts)
        if r["b"] and r["fact"]:
            facts.add(fact)
        r["card"] = int(bool(r["b"]) and not folded)
        r["b_served"] = int(r["card"] and not r["lost"])
        if (
            r["answer"] == "yes"
            and not r["familiar"]
            and not r["unavailable"]
            and not r["b_served"]
        ):
            reason = (
                "missing"
                if r["b"] is None
                else "ad"
                if r["ad"]
                else "score"
                if not r["b"]
                else "copy"
                if folded
                else "boundary"
            )
            losses[reason] += 1
    bounds = quality(full, "b_served")
    forecasted = [r for r in full if r["b"] is not None and r["A"] is not None]
    # Compare equal volume independently per complete window. Stable input order
    # resolves ties, and advertisements remain ineligible in every variant.
    for day in {r["day"] for r in forecasted}:
        group = [r for r in forecasted if r["day"] == day]
        n = sum(r["A"] for r in group)
        ranked = sorted((r for r in group if not r["ad"]), key=lambda r: -r["effective"])
        seen = set()
        chosen = set()
        for r in ranked:
            if len(chosen) >= n:
                break
            if r["fact"] and r["fact"] in seen:
                continue
            seen.add(r["fact"])
            chosen.add(r["id"])
        # If folding leaves fewer distinct originals, shorten A to match B.
        reference = sorted((r for r in group if r["A"]), key=lambda r: -r["score"])
        equal_a = {r["id"] for r in reference[: len(chosen)]}
        for r in group:
            r["equal"] = int(r["id"] in chosen)
            r["equal_a"] = int(r["id"] in equal_a)
    # Only whole, confirmed windows can contribute to the promotion gate.
    # Keep incomplete and skipped windows in post-level reporting.
    sizes = Counter(r["day"] for r in full if r["checked"])
    days = {d for d, count in sizes.items() if count == 8}
    reviewed = [r for r in full if r["day"] in days]
    gate = quality(reviewed, "b_served")
    skipped = quality([r for r in full if not r["checked"]], "b_served")
    events = {}
    roots = {}
    missed_updates = 0
    for x in reviewed:
        roots[x["id"]] = roots.get(x["parent"], x["id"])
        if x["answer"] != "yes" or x["familiar"] or x["unavailable"]:
            continue
        key = roots[x["id"]]
        state = events.setdefault(key, [False, False, False])
        state[0] |= bool(x["A_served"])
        state[1] |= bool(x["b_served"])
        state[2] |= bool(x["important"] or x["role"] == "update")
        missed_updates += int(x["role"] == "update" and not x["b_served"])
    new_loss = sum(a and not b for a, b, _ in events.values())
    a_count = sum(bool(r["A"]) for r in full)
    b_count = sum(r["card"] for r in full)
    gain = sum(b - a for a, b, _ in events.values())
    # With one ambiguous answer, do not promote based on a single borderline win.
    saved = sum((r["A"] or 0) - r["card"] for r in reviewed)
    benefit = (saved > 0 and gain >= 0) or (saved == 0 and gain >= 2)
    disputed_loss = any(
        x["A_served"]
        and not x["b_served"]
        and (x["answer"] not in ("yes", "no") or x["unavailable"] or x["familiar"])
        for x in reviewed
    )
    completed = len(days)
    ready = bool(
        start
        and now >= after + 7 * DAY
        and not plan(db)["disabled"]
        and completed >= 3
        and not pending
        and all(r["role"] for r in reviewed if r["answer"] in ("yes", "no"))
        and sum(
            r["eligible"]
            and r["answer"] in ("yes", "no")
            and not r["familiar"]
            and not r["unavailable"]
            for r in forecasted
            if r["day"] in days
        )
        >= 10
        and not missed_updates
        and all(r["b"] is not None for r in reviewed if r["A"] is not None)
        and sum(important for _, _, important in events.values()) >= 2
        and not new_loss
        and not disputed_loss
        and not gate["lost"]
        and benefit
        and (gate["low"] or 0) >= 0.9
        and (gate["hit"] or 0) >= 10
        and not important_loss
    )
    return {
        "ready": ready,
        "random": {k: quality(random, k) for k in ("A", "b")},
        "sensitivity": sensitivity(random, start, after, plan(db)["threshold"]),
        "validation": comparisons,
        "windows": bounds,
        "gate": gate,
        "skippedPosts": skipped,
        "scored": quality(forecasted, "b"),
        "sameVolume": quality(forecasted, "equal"),
        "sameVolumeA": quality(forecasted, "equal_a"),
        "windowCount": len(full),
        "cards": {"A": a_count, "b": b_count},
        "lossReasons": dict(losses),
        "events": {
            "total": len(events),
            "A": sum(a for a, _, _ in events.values()),
            "b": sum(b for _, b, _ in events.values()),
            "important": sum(i for _, _, i in events.values()),
        }
        if reviewed
        else None,
        "pairCount": len(forecasted),
        "checkedCount": len(confirmed),
        "skippedWindows": len({r["day"] for r in full if not r["checked"]}),
        "newLoss": new_loss if reviewed else None,
        "uncertainLoss": disputed_loss,
        "fullA": quality(full, "A_served"),
        "completed": completed,
        "missedUpdates": missed_updates if reviewed else None,
        "fallback": sum(not r["eligible"] for r in forecasted),
        "unpaired": sum(r["b"] is None for r in rows),
    }


def latest(db):
    return db.execute("""SELECT * FROM feed_trials WHERE cycle=(SELECT cycle FROM feed_plan)
                       ORDER BY sequence DESC LIMIT 1""").fetchone()


def report(db, verified):
    now = int(time.time())
    day = now // DAY
    p = plan(db)
    age = phase(db, day)
    results = study(db, now)
    if results["ready"] and p["trial_after"] is None:
        # Freeze the lower boundary before offering the first voluntary session.
        db.execute("UPDATE feed_plan SET trial_after=?", (now,))
    t = latest(db)
    trial = None
    if t and not t["responded"] and not t["invalid"]:
        status = "due" if now >= t["started"] + DAY else "pending" if t["finished"] else "reading"
        trial = {
            "id": t["id"],
            "until": t["started"] + DAY,
            "mode": "all" if t["arm"] == "all" else "selected",
            "status": status,
        }
    applicable = []
    for q in db.execute("""SELECT q.* FROM feed_questions q
          LEFT JOIN ratings r USING(source,mid,revision) WHERE q.task!='help'
          AND q.applied IS NULL AND NOT unavailable AND answer IN ('yes','no') AND r.label IS NULL
          ORDER BY day DESC,q.rowid"""):
        if closed(db, q, day) and permitted(db, q["source"], q["mid"], verified):
            date = datetime.fromtimestamp(q["day"] * DAY, UTC).strftime("%d.%m")
            answer = "Да" if q["answer"] == "yes" else "Нет"
            applicable.append(
                {"question": q["id"], "title": f"{date} · №{len(applicable) + 1} · {answer}"}
            )
        if len(applicable) == 50:
            break
    timing_stats = summarize(
        db.execute("""SELECT * FROM feed_trials
                              WHERE cycle=(SELECT cycle FROM feed_plan) ORDER BY sequence""").fetchall()
    )
    unanswered, unavailable, known = (
        db.execute("""SELECT count(*) FILTER(WHERE answer IS NULL AND NOT unavailable),
        sum(unavailable),sum(familiar) FROM feed_questions WHERE task IN ('check','window')
        AND cycle=(SELECT cycle FROM feed_plan)""").fetchone()
    )
    latest_details = db.execute("""SELECT details FROM feed_scores ORDER BY json_extract(details,'$.at') DESC,
        coalesce(json_extract(details,'$.excluded'),0),source,mid LIMIT 1""").fetchone()
    total, paired, near = (
        db.execute("""SELECT count(*),count(details),coalesce(sum(json_extract(details,'$.near')),0)
        FROM feed_first WHERE created>=(SELECT opened FROM feed_plan)""").fetchone()
    )
    votes = dict(
        db.execute("""WITH seen AS (SELECT source,mid,revision,min(exposed) first,max(confirmed) viewed,
            max(familiar) familiar FROM feed_views WHERE mode IN ('all','selected')
            GROUP BY source,mid,revision)
        SELECT coalesce(label,'neutral'),count(*) FROM seen v LEFT JOIN ratings r USING(source,mid,revision)
        WHERE viewed IS NOT NULL AND NOT familiar AND NOT EXISTS(
         SELECT 1 FROM feed_questions q WHERE (q.source,q.mid,q.revision)=(v.source,v.mid,v.revision)
         AND q.shown*1000<=v.first) GROUP BY label""")
    )
    samples = dict(
        db.execute("""SELECT coalesce(label,'other'),count(*) FROM posts JOIN ratings
        USING(source,mid,revision) JOIN sources s ON s.id=source WHERE s.active GROUP BY label""")
    )
    lines = [
        (
            "Сравнение приостановлено"
            if p["disabled"]
            else "Ожидание первого парного расчёта"
            if age < 0
            else f"День {age + 1} · "
            + ("наблюдение" if age < 7 else "проверка" if age < 14 else "итоги")
        ),
        f"Парных решений {paired} из {total} · похожих публикаций для проверки {near}",
        (
            f"После просмотра · плюсов {votes.get('like', 0)}, нейтральных {votes.get('neutral', 0)}, "
            f"минусов {votes.get('topic', 0) + votes.get('dislike', 0)}"
        ),
    ]
    before, after = db.execute("""SELECT count(*) FILTER(WHERE score IS NULL),
        count(*) FILTER(WHERE score>=threshold) FROM feed_losses
        WHERE created>=(SELECT opened FROM feed_plan)""").fetchone()
    lines.append(
        f"Граница прошла без подтверждённого просмотра · до расчёта {before}, после отбора {after}"
    )
    if results["ready"] and not trial:
        lines.append(
            "Для порции подойдут только новые поступления после допуска или прошлой порции."
        )
    if not trial:
        lines.append(
            f"Контроль · без ответа {unanswered}, недоступно {unavailable or 0}, уже знакомы {known or 0}"
        )
        if latest_details:
            meta = json.loads(latest_details[0])
            if "evalMs" in meta:
                mem = f" · прирост до {meta['evalMib']:.1f} МиБ" if "evalMib" in meta else ""
                lines.append(f"Сравнение · {meta['evalMs']:.1f} мс на пост{mem}")
            if "facts" in meta:
                lines.append(
                    f"Примеров в последнем профиле {meta['facts']} · "
                    f"плюсов {meta.get('likes', 0)}, минусов {meta.get('dislikes', 0)}"
                )
        for key, m in results["random"].items():
            lines.append(
                f"{key.upper()} · точность {pct(m['precision'])}, полнота {pct(m['recall'])}, "
                f"полезных отобрано {m['hit']:g} из {m['useful']:g} с учётом весов"
            )
    bounds = results["gate"]
    if results["windowCount"] and not trial:
        lines.append(
            f"Полнота среди рассчитанных {pct(results['scored']['recall'])} · "
            f"при равном объёме A {pct(results['sameVolumeA']['recall'])}, B {pct(results['sameVolume']['recall'])}"
        )
        if results["events"]:
            lines.append(
                f"Новых потерь событий {results['newLoss']}, пропущенных продолжений {results['missedUpdates']}"
            )
    if timing_stats["count"] >= 6:
        lines.append(
            "Цель 30% по времени достигнута."
            if timing_stats["total"] >= 0.30
            else "Цель 30% по времени пока не достигнута."
        )
    lines.extend(
        [
            f"Полных окон подтверждено {results['completed']} из 3 · нижняя граница полноты {pct(bounds['low'])}",
            f"Сопоставимых троек {timing_stats['count']} · исключено {timing_stats['excluded']}",
            f"Экономия чтения {pct(timing_stats['reading'])} · с проверкой и поиском {pct(timing_stats['total'])}",
        ]
    )
    anchor = db.execute("""SELECT a.source,cast(a.mid AS TEXT) mid,a.revision FROM feed_anchor a
        JOIN posts p USING(source,mid,revision) JOIN jobs j USING(source,mid) WHERE NOT p.seen""").fetchone()
    return {
        "lines": lines,
        "sections": [] if trial else feed_evidence.sections(db, p, results, timing_stats, now),
        "applicable": applicable,
        "trial": trial,
        "variant": "A",
        "paused": bool(p["disabled"]),
        "anchor": dict(anchor)
        if anchor and permitted(db, anchor[0], anchor[1], verified)
        else None,
        "canStart": bool(results["ready"] and not trial),
        "study": results if not trial else None,
        "timing": timing_stats,
        "votes": votes,
        "samples": samples,
    }


def start_trial(db, verified, now, device=None):
    t = latest(db)
    if not study(db, now)["ready"] or (t and not t["invalid"] and not t["responded"]):
        conflict()
    p = plan(db)
    after = t["started"] if t else p["trial_after"]
    if after is None:
        conflict()
    seq = db.execute("SELECT coalesce(max(sequence)+1,0) FROM feed_trials").fetchone()[0]
    number = db.execute("SELECT count(*) FROM feed_trials WHERE cycle=?", (p["cycle"],)).fetchone()[
        0
    ]
    arm = ARMS[number % len(ARMS)]
    trial = secrets.token_hex(16)
    rows = db.execute(
        f"""SELECT p.source,p.mid,p.revision,j.score,
        CASE WHEN json_extract(x.details,'$.eligible')=1 THEN json_extract(x.details,'$.b')
        WHEN x.details IS NOT NULL THEN j.score END b,
        t.media,CASE WHEN sep.event IS NULL THEN fx.fact END fact
        FROM posts p JOIN jobs j USING(source,mid) JOIN sources s ON s.id=p.source
        JOIN feed_arrivals ar USING(source,mid,revision)
        LEFT JOIN feed_scores x USING(source,mid,revision)
        LEFT JOIN tags t USING(source,mid)
        LEFT JOIN feed_facts fx USING(source,mid,revision)
        LEFT JOIN current_topics ct USING(source,mid,revision)
        LEFT JOIN separated sep ON sep.event=ct.event
        LEFT JOIN ad_flags f USING(source,mid) LEFT JOIN feed_cohort c USING(source,mid,revision)
        LEFT JOIN feed_questions q USING(source,mid,revision)
        WHERE s.active AND NOT s.excluded AND NOT p.seen AND p.mid>{pilot.FEED_BOUNDARY}
        AND f.mid IS NULL AND c.mid IS NULL AND q.mid IS NULL AND ar.arrived>? AND ar.arrived<=?
        AND NOT EXISTS(SELECT 1 FROM ratings r WHERE (r.source,r.mid,r.revision)=(p.source,p.mid,p.revision))
        AND NOT EXISTS(SELECT 1 FROM private_posts x WHERE (x.source,x.mid)=(p.source,p.mid) AND x.suspended)
        AND NOT EXISTS(SELECT 1 FROM feed_views v WHERE (v.source,v.mid,v.revision)=(p.source,p.mid,p.revision))
        AND (? IS NULL OR p.source IN (SELECT value FROM json_each(?)))
        ORDER BY p.published,p.source,p.mid""",
        (after, now, verified, verified),
    ).fetchall()
    if not rows or any(r["score"] is None or r["b"] is None for r in rows):
        raise HTTPException(409, "Дождись парного расчёта свежих постов.")
    sources = pilot.token(*sorted({r["source"] for r in rows}))
    db.execute(
        """INSERT INTO feed_trials(id,sequence,arm,started,total,media,sources,cycle,device)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            trial,
            seq,
            arm,
            now,
            len(rows),
            sum(bool(r["media"]) for r in rows),
            sources,
            p["cycle"],
            pilot.token(trial, device) if device else None,
        ),
    )
    seen = set()
    for r in rows:
        score = r["b"] if arm == "B" else r["score"]
        selected = arm == "all" or score >= plan(db)["threshold"]
        if arm == "B" and selected and r["fact"]:
            selected = r["fact"] not in seen
            seen.add(r["fact"])
        db.execute(
            "INSERT INTO feed_cohort VALUES(?,?,?,?,?,?)", (*r[:3], trial, score, int(selected))
        )


def window_day(item):
    try:
        return (
            int(datetime.strptime(item.day or "", "%Y-%m-%d").replace(tzinfo=UTC).timestamp())
            // DAY
        )
    except (ValueError, OverflowError, OSError):
        conflict()


def window_rows(db, day):
    rows = db.execute(
        """SELECT * FROM feed_questions WHERE day=? AND task='window'
        AND cycle=(SELECT cycle FROM feed_plan) ORDER BY rowid""",
        (day,),
    ).fetchall()
    if not rows or any(not r["answer"] and not r["unavailable"] for r in rows):
        conflict()
    return rows


def confirm_window(db, day, links, verified):
    rows = window_rows(db, day)
    if any(
        not r["unavailable"] and not permitted(db, r["source"], r["mid"], verified) for r in rows
    ):
        conflict()
    if links is None:
        links = [
            EventLink(question=r["id"], role=r["role"] or "new", parent=r["parent"])
            for r in rows
            if not r["unavailable"] and r["answer"] in ("yes", "no")
        ]
    previous = set()
    updates = []
    proposed = {x.question: x for x in links}
    if len(proposed) != len(links):
        conflict()
    for r in rows:
        if r["unavailable"] or r["answer"] not in ("yes", "no"):
            continue
        link = proposed.get(r["id"])
        if not link:
            conflict()
        if link.role == "new" and link.parent is not None:
            conflict()
        if link.role != "new" and link.parent not in previous:
            conflict()
        if (link.role, link.parent) != (r["role"], r["parent"]):
            updates.append((link.role, link.parent, r["id"]))
        previous.add(r["id"])
    if previous != set(proposed):
        conflict()
    if updates and db.execute("SELECT 1 FROM feed_confirmed WHERE day=?", (day,)).fetchone():
        conflict()
    db.executemany("UPDATE feed_questions SET role=?,parent=? WHERE id=?", updates)


def control(db, item, verified):
    now = int(time.time())
    if item.action == "incomplete":
        db.execute(
            """UPDATE feed_trials SET remaining=-1 WHERE id=?
            AND cycle=(SELECT cycle FROM feed_plan) AND started>?""",
            (item.trial, now - DAY),
        )
        return
    if item.action in ("confirm", "skip_window"):
        day = window_day(item)
        final = db.execute("SELECT confirmed FROM feed_confirmed WHERE day=?", (day,)).fetchone()
        confirm = item.action == "confirm"
        if final is not None and bool(final[0]) != confirm:
            conflict()
        if confirm:
            confirm_window(db, day, item.links, verified)
        else:
            window_rows(db, day)
        # Zero closes the window for post metrics only, never for event metrics.
        db.execute("INSERT OR IGNORE INTO feed_confirmed VALUES(?,?)", (day, now if confirm else 0))
    elif item.action == "resume":
        db.execute("UPDATE feed_plan SET disabled=0")
    elif item.action == "rollback":
        db.execute("UPDATE feed_plan SET disabled=1")
        db.execute("UPDATE feed_trials SET invalid=1 WHERE responded IS NULL")
    elif item.action == "start":
        start_trial(db, verified, now, item.device)
    else:
        t = latest(db)
        if not t or t["id"] != item.trial or t["invalid"] or t["responded"]:
            conflict()
        # Only the originating browser can confirm that all its local intervals
        # reached the server. An answer elsewhere is accepted but cannot prove savings.
        if item.action in ("finish", "followup") and (
            item.incomplete or not item.device or t["device"] != pilot.token(t["id"], item.device)
        ):
            db.execute("UPDATE feed_trials SET remaining=-1 WHERE id=?", (item.trial,))
        if item.action == "cancel":
            db.execute("UPDATE feed_trials SET invalid=1 WHERE id=?", (t["id"],))
        elif item.action == "finish" and not t["finished"] and now < t["started"] + DAY:
            remaining = db.execute(
                """SELECT count(*) FROM feed_cohort c WHERE trial=? AND chosen
                AND NOT EXISTS(SELECT 1 FROM feed_views v WHERE
                (v.source,v.mid,v.revision)=(c.source,c.mid,c.revision) AND v.mode=? AND
                v.confirmed>=?*1000)""",
                (t["id"], "all" if t["arm"] == "all" else "selected", t["started"]),
            ).fetchone()[0]
            db.execute(
                "UPDATE feed_trials SET finished=?,remaining=CASE WHEN remaining=-1 THEN -1 ELSE ? END WHERE id=?",
                (now, remaining, t["id"]),
            )
        elif item.action == "followup" and now >= t["started"] + DAY:
            seconds = item.minutes * 60 if item.minutes is not None else None
            db.execute(
                "UPDATE feed_trials SET external=?,responded=? WHERE id=?", (seconds, now, t["id"])
            )
        else:
            conflict()

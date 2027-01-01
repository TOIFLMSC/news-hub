"""Private, bounded recommendation experiment. No text, attachments or vector logs."""

import json
import re

from . import pilot

DAY = 86400
WINDOWS = {8: 7, 10: 12, 13: 17}
WINDOWS.update({15 + 2 * i: (7, 12, 17)[i % 3] for i in range(23)})
RULES = "feed-v2.1"


def migrate(db):
    # Run within the caller's transaction (executescript implicitly commits).
    for sql in (
        """CREATE TABLE IF NOT EXISTS feed_anchor(
        id INTEGER PRIMARY KEY CHECK(id=1),source TEXT,mid INTEGER,revision INTEGER,
        FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE)""",
        """CREATE TABLE IF NOT EXISTS feed_facts(
        source TEXT,mid INTEGER,revision INTEGER,stamp TEXT,fact TEXT,links TEXT,media TEXT,
        length INTEGER,PRIMARY KEY(source,mid),
        FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE)""",
        "CREATE INDEX IF NOT EXISTS feed_fact_lookup ON feed_facts(fact)",
        """CREATE TABLE IF NOT EXISTS feed_guard(
        source TEXT,mid INTEGER,revision INTEGER,example TEXT,target INTEGER,
        score REAL,ad INTEGER,details TEXT,PRIMARY KEY(source,mid),
        FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE,
        FOREIGN KEY(example,target) REFERENCES ratings ON DELETE CASCADE)""",
        """CREATE TRIGGER IF NOT EXISTS feed_guard_changed AFTER UPDATE OF label,revision ON ratings
        WHEN OLD.label!=NEW.label OR OLD.revision!=NEW.revision BEGIN
        DELETE FROM feed_guard WHERE (example,target)=(OLD.source,OLD.mid);
        END""",
        """CREATE TABLE IF NOT EXISTS feed_baseline(
        source TEXT,mid INTEGER,revision INTEGER,label TEXT,origin TEXT,PRIMARY KEY(source,mid),
        FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE)""",
        """CREATE TABLE IF NOT EXISTS feed_plan(
        id INTEGER PRIMARY KEY CHECK(id=1),started INTEGER,threshold REAL,disabled INTEGER DEFAULT 0,
        frozen INTEGER DEFAULT 0, run_at INTEGER, rules TEXT)""",
        "INSERT OR IGNORE INTO feed_plan(id) VALUES(1)",
        """CREATE TABLE IF NOT EXISTS feed_pending(
        source TEXT,mid INTEGER,details TEXT,PRIMARY KEY(source,mid),
        FOREIGN KEY(source,mid) REFERENCES staging ON DELETE CASCADE)""",
        """CREATE TABLE IF NOT EXISTS feed_scores(
        source TEXT,mid INTEGER,revision INTEGER,details TEXT,PRIMARY KEY(source,mid),
        FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE)""",
        """CREATE TABLE IF NOT EXISTS feed_first(
        source TEXT,mid INTEGER,revision INTEGER,created INTEGER,details TEXT,fact TEXT,
        stamp TEXT,PRIMARY KEY(source,mid,revision),
        FOREIGN KEY(source,mid,revision) REFERENCES audit ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED)""",
        """CREATE TABLE IF NOT EXISTS feed_arrivals(
        source TEXT,mid INTEGER,revision INTEGER,arrived INTEGER,stamp TEXT,PRIMARY KEY(source,mid))""",
        """CREATE TRIGGER IF NOT EXISTS feed_capture AFTER INSERT ON jobs BEGIN
        INSERT OR IGNORE INTO feed_arrivals SELECT source,mid,revision,unixepoch(),NULL FROM posts
        WHERE source=NEW.source AND mid=NEW.mid;
        END""",
        """CREATE TRIGGER IF NOT EXISTS feed_edit AFTER UPDATE OF revision ON posts
        WHEN OLD.revision!=NEW.revision BEGIN
        DELETE FROM feed_facts WHERE source=NEW.source AND mid=NEW.mid;
        DELETE FROM feed_baseline WHERE source=NEW.source AND mid=NEW.mid;
        DELETE FROM feed_scores WHERE source=NEW.source AND mid=NEW.mid;
        DELETE FROM feed_guard WHERE source=NEW.source AND mid=NEW.mid;
        END""",
        """CREATE TRIGGER IF NOT EXISTS feed_withdraw AFTER DELETE ON ratings BEGIN
        DELETE FROM feed_baseline WHERE source=OLD.source AND mid=OLD.mid;
        END""",
        """CREATE TABLE IF NOT EXISTS feed_questions(
        id TEXT PRIMARY KEY,day INTEGER,task TEXT,source TEXT,mid INTEGER,revision INTEGER,
        event TEXT,arm INTEGER,size INTEGER,taken INTEGER,shown INTEGER,stamp TEXT,
        answer TEXT,reason TEXT,important INTEGER,answered INTEGER,applied INTEGER,role TEXT,parent TEXT,
        familiar INTEGER DEFAULT 0,unavailable INTEGER DEFAULT 0,UNIQUE(source,mid,revision))""",
        "CREATE INDEX IF NOT EXISTS feed_questions_day ON feed_questions(day,task)",
        "CREATE TABLE IF NOT EXISTS feed_confirmed(day INTEGER PRIMARY KEY,confirmed INTEGER)",
        """CREATE TABLE IF NOT EXISTS feed_effort(
        cycle INTEGER,day INTEGER,task TEXT,seconds INTEGER,
        PRIMARY KEY(cycle,day,task))""",
        """CREATE TABLE IF NOT EXISTS feed_losses(
        source TEXT,mid INTEGER,revision INTEGER,created INTEGER,score REAL,threshold REAL,
        PRIMARY KEY(source,mid,revision))""",
        """CREATE TRIGGER IF NOT EXISTS feed_lost_before_read BEFORE UPDATE OF read_until ON sources
        WHEN OLD.active AND NOT OLD.excluded AND NEW.read_until>OLD.read_until BEGIN
        INSERT OR IGNORE INTO feed_losses
        SELECT p.source,p.mid,p.revision,unixepoch(),j.score,threshold
        FROM posts p JOIN jobs j USING(source,mid) CROSS JOIN pilot
        LEFT JOIN ad_flags a USING(source,mid)
        WHERE p.source=OLD.id AND p.mid>OLD.read_until AND p.mid<=NEW.read_until
        AND NOT p.seen AND a.mid IS NULL
        AND NOT EXISTS(SELECT 1 FROM feed_views v WHERE
          (v.source,v.mid,v.revision)=(p.source,p.mid,p.revision)
          AND mode IN ('all','selected') AND v.confirmed IS NOT NULL);
        END""",
        """CREATE TABLE IF NOT EXISTS feed_trials(
        id TEXT PRIMARY KEY,sequence INTEGER UNIQUE,arm TEXT,started INTEGER,finished INTEGER,
        total INTEGER,media INTEGER,sources TEXT,seconds INTEGER DEFAULT 0,
        support INTEGER DEFAULT 0,catchup INTEGER DEFAULT 0,external INTEGER,
        responded INTEGER,remaining INTEGER,invalid INTEGER DEFAULT 0)""",
        """CREATE TABLE IF NOT EXISTS feed_cohort(
        source TEXT,mid INTEGER,revision INTEGER,trial TEXT REFERENCES feed_trials ON DELETE CASCADE,
        score REAL,chosen INTEGER,PRIMARY KEY(source,mid,revision))""",
        """CREATE TABLE IF NOT EXISTS feed_clock(
        trial TEXT REFERENCES feed_trials ON DELETE CASCADE,second INTEGER,kind TEXT,
        PRIMARY KEY(trial,second))""",
    ):
        db.execute(sql)
    if "origin" not in {r[1] for r in db.execute("PRAGMA table_info(feed_baseline)")}:
        db.execute("ALTER TABLE feed_baseline ADD COLUMN origin TEXT")
    for table, columns in (
        (
            "feed_plan",
            ("cycle INTEGER DEFAULT 0", "trial_after INTEGER", "opened INTEGER DEFAULT 0"),
        ),
        ("feed_questions", ("cycle INTEGER DEFAULT 0",)),
        ("feed_trials", ("cycle INTEGER DEFAULT 0", "device TEXT")),
    ):
        present = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            if column.split()[0] not in present:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")


def identify(db, parts):
    """Only verified TDLib originals can establish exact equality. Missing evidence splits."""
    from .interactions import message_stamp

    last = parts[-1]
    address = str(last["chat_id"]), last["id"]
    row = db.execute("SELECT revision,body FROM posts WHERE source=? AND mid=?", address).fetchone()
    if not row or row[0] != max(m.get("edit_date") or m["date"] for m in parts):
        return
    stamp = message_stamp(parts)
    db.execute(
        """UPDATE feed_arrivals SET stamp=? WHERE (source,mid,revision)=(?,?,?)
        AND stamp IS NULL""",
        (stamp, *address, row[0]),
    )
    texts, links, media = [], [], []
    original_length = 0
    safe = True
    for m in parts:
        c = m["content"]
        t = c.get("@type")
        formatted = c.get("text") if t == "messageText" else c.get("caption")
        formatted = formatted if isinstance(formatted, dict) else {}
        body = formatted.get("text", "")
        original_length += len(body)
        texts.append(" ".join(body.split()).lower())
        explicit = re.findall(r"(?:https?://|www\.)\S+", body)
        for entity in formatted.get("entities", []):
            e = entity.get("type", {})
            if e.get("url") or e.get("user_id") or e.get("custom_emoji_id"):
                explicit.append(json.dumps(entity, sort_keys=True))
        preview = c.get("link_preview") or {}
        if preview.get("url"):
            explicit.append(preview["url"])
        links.extend(explicit)
        if m.get("reply_to") or m.get("restriction_info"):
            safe = False
        if t == "messageText":
            continue
        attachment = c.get(t.removeprefix("message").lower(), {})
        if t == "messagePhoto":
            sizes = c.get("photo", {}).get("sizes", [])
            file = max(sizes, key=lambda x: x.get("width", 0) * x.get("height", 0), default={}).get(
                "photo", {}
            )
        elif t in ("messageVideo", "messageDocument", "messageAnimation", "messageAudio"):
            file = attachment.get(t[7:].lower(), {})
        else:
            file = {}
        uid = (file.get("remote") or {}).get("unique_id")
        if not uid:
            safe = False
        media.append((t, uid))
    # Preserve case-sensitive link targets, punctuation, digits and album order.
    fact = (
        pilot.token(json.dumps([texts, links, media]))
        if safe and (any(texts) or media)
        else pilot.token(*address, row[0], stamp)
    )
    old = db.execute("SELECT fact FROM feed_facts WHERE source=? AND mid=?", address).fetchone()
    if old and old[0] != fact:
        db.execute("DELETE FROM feed_guard WHERE source=? AND mid=?", address)
        db.execute("DELETE FROM feed_scores WHERE source=? AND mid=?", address)
        db.execute("DELETE FROM feed_baseline WHERE source=? AND mid=?", address)
    db.execute(
        "INSERT OR REPLACE INTO feed_facts VALUES(?,?,?,?,?,?,?,?)",
        (
            *address,
            row[0],
            stamp,
            fact,
            pilot.token(*links) if links else "",
            pilot.token(*media) if media else "",
            original_length,
        ),
    )


def prepare(db):
    """Freeze only labels, never duplicate the inputs. Revocation always wins."""
    if db.execute("UPDATE feed_plan SET frozen=1 WHERE frozen=0").rowcount:
        db.execute(
            """INSERT OR IGNORE INTO feed_baseline
            SELECT r.source,r.mid,r.revision,r.label,v.origin FROM ratings r
            LEFT JOIN feed_votes v USING(source,mid,revision)"""
        )


def preserve(db, key):
    """A teaching answer cannot change its own membership on the next refresh."""
    db.execute(
        """INSERT OR IGNORE INTO feed_guard
        SELECT p.source,p.mid,p.revision,?,?,j.score,f.mid IS NOT NULL,sc.details
        FROM posts p JOIN jobs j USING(source,mid)
        LEFT JOIN feed_facts x USING(source,mid,revision)
        LEFT JOIN feed_scores sc USING(source,mid,revision)
        LEFT JOIN ad_flags f USING(source,mid)
        WHERE j.score IS NOT NULL AND ((p.source,p.mid,p.revision)=(?,?,?) OR x.fact=(
          SELECT fact FROM feed_facts WHERE (source,mid,revision)=(?,?,?)))""",
        (*key[:2], *key, *key),
    )


def retained(db, address):
    return db.execute(
        """SELECT g.score,g.ad,g.details FROM feed_guard g
        JOIN feed_votes v ON (v.source,v.mid)=(g.example,g.target)
        JOIN posts p ON (p.source,p.mid,p.revision)=(g.source,g.mid,g.revision)
        WHERE (g.source,g.mid)=(?,?) AND v.origin IN ('review','help') AND v.created IS NOT NULL
        AND NOT EXISTS(SELECT 1 FROM private_posts x WHERE
          (x.source,x.mid)=(v.source,v.mid) AND x.suspended)""",
        address,
    ).fetchone()


def metadata(row):
    data = {"origin": pilot.token(row["source"], row["mid"])}
    if row["fact"]:
        data.update(
            fact=row["fact"],
            originalLength=row["original_length"],
            hasLink=bool(row["links_key"]),
            linksKey=row["links_key"],
            mediaKey=row["media_key"],
        )
    return data


def enrich(db, items):
    at, disabled = db.execute("SELECT run_at,disabled FROM feed_plan").fetchone()
    for item in items:
        r = db.execute(
            """SELECT j.source,j.mid,x.fact,x.length original_length,x.links links_key,
            x.media media_key FROM jobs j JOIN posts p USING(source,mid)
            LEFT JOIN feed_facts x USING(source,mid,revision) WHERE lease=?""",
            (item["lease"],),
        ).fetchone()
        if r:
            item.update(metadata(r))
            if at and not disabled:
                item.update(shadowAt=at, frozen=True)


def stage(db, address, shadow):
    if not isinstance(shadow, dict):
        return
    at, disabled = db.execute("SELECT run_at,disabled FROM feed_plan").fetchone()
    if disabled or not at or shadow.get("at") != at or shadow.get("version") != RULES:
        return
    if not re.fullmatch("[0-9a-f]{64}", str(shadow.get("profile", ""))):
        return
    # Never persist arbitrary worker text or malformed metrics. A remains serviceable.
    valid = {k: shadow[k] for k in ("version", "profile", "at")}
    for key in ("b", "b0", "recent", "channel", "tfidf", "neighbors", "a0"):
        value = shadow.get(key)
        if key == "a0" and value is None:
            continue
        if type(value) not in (int, float) or not 0 <= value <= 1:
            return
        valid[key] = value
    for key in (
        "eligible",
        "insufficient",
        "hasParent",
        "hasSummary",
        "contextMissing",
        "r",
        "f",
        "positive",
        "negative",
        "facts",
        "likes",
        "dislikes",
        "styleCount",
        "regression",
        "channelBias",
        "similarity",
        "excluded",
        "formatLikes",
        "evalMs",
        "evalMib",
    ):
        value = shadow.get(key)
        if isinstance(value, (bool, float, int)) and -1e8 < value < 1e8:
            valid[key] = value
    if shadow.get("mode") in ("neighbors", "logistic", "cold"):
        valid["mode"] = shadow["mode"]
    valid["eligible"] = bool(
        shadow.get("eligible") is True
        and not valid.get("insufficient")
        and min(valid.get("likes", 0), valid.get("dislikes", 0)) >= 4
    )
    valid["near"] = bool(shadow.get("near"))
    db.execute("INSERT INTO feed_pending VALUES(?,?,?)", (*address, json.dumps(valid)))


def publish(db, now):
    # Keep B bound to this exact A run. Old worker results invalidate stale B.
    db.execute("DELETE FROM feed_scores WHERE (source,mid) IN (SELECT source,mid FROM staging)")
    db.execute("""INSERT INTO feed_scores SELECT source,mid,revision,details
                FROM staging JOIN feed_pending USING(source,mid)""")
    db.execute(
        """UPDATE feed_plan SET started=?,threshold=(SELECT threshold FROM pilot),rules=?
        WHERE started IS NULL AND NOT disabled AND EXISTS(SELECT 1 FROM feed_pending
            WHERE json_extract(details,'$.eligible')=1
            AND json_extract(details,'$.at')=feed_plan.run_at
            AND NOT EXISTS(SELECT 1 FROM feed_guard g
             WHERE (g.source,g.mid)=(feed_pending.source,feed_pending.mid)))""",
        (now, RULES),
    )
    db.execute(
        """INSERT OR IGNORE INTO feed_first
        SELECT s.source,s.mid,s.revision,?,x.details,
        CASE WHEN sep.event IS NULL THEN f.fact END,f.stamp FROM staging s
        LEFT JOIN feed_pending x USING(source,mid) LEFT JOIN feed_facts f USING(source,mid,revision)
        LEFT JOIN separated sep ON sep.event=s.event
        WHERE NOT EXISTS(SELECT 1 FROM audit a WHERE
        (a.source,a.mid,a.revision)=(s.source,s.mid,s.revision))""",
        (now,),
    )
    cutoff = now - 60 * DAY
    for table, field in (
        ("feed_first", "created"),
        ("feed_arrivals", "arrived"),
        ("feed_questions", "day"),
        ("feed_confirmed", "day"),
        ("feed_effort", "day"),
        ("feed_losses", "created"),
        ("feed_trials", "started"),
    ):
        db.execute(
            f"DELETE FROM {table} WHERE {field}<?", (cutoff // DAY if field == "day" else cutoff,)
        )


def reasons(row, threshold, variant):
    if row["ad"]:
        return ["Фильтр нашёл признаки рекламы. Если он ошибся, выбери «Не реклама»."]
    score = row["score"]
    if score is None:
        return ["Расчёт ещё не завершён."]
    details = json.loads(row["details"] or "{}")
    reasons = []
    if variant == "B" and details.get("eligible"):
        b0 = details["b0"]
        recent = details["recent"]
        if recent >= threshold > score:
            reasons.append("Подача похожа на ту, которую ты отмечал как неудачную.")
        if (b0 >= threshold) != (recent >= threshold) and (recent >= threshold) == (
            score >= threshold
        ):
            reasons.append("Решение изменилось из-за твоих недавних оценок.")
        if details.get("insufficient"):
            reasons.append("Недостаточно текста для отдельной оценки.")
        elif details.get("similarity", 0) > 0 and score >= threshold:
            reasons.append("Среди похожих постов больше тех, что тебе понравились.")
        elif details.get("similarity", 0) < 0 and score < threshold:
            reasons.append("Похожие публикации ты чаще отмечал как неинтересные.")
    if not reasons:
        reasons.append(
            "Балл интереса достиг порога отбора."
            if score >= threshold
            else "Балл интереса ниже порога отбора."
        )
    return reasons[:2]

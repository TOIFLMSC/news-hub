"""Versioned recommendation snapshots. No text, embeddings or media in audit tables."""

import hashlib
import json
import time
from typing import Literal, get_args

Topic = Literal[
    "politics",
    "military",
    "economy",
    "ai",
    "tech",
    "it",
    "science",
    "health",
    "games",
    "humor",
    "society",
    "other",
]
TOPICS = get_args(Topic)

SCHEMA = """
CREATE TABLE IF NOT EXISTS pilot(
 id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER DEFAULT 1,
 threshold REAL DEFAULT 0.5, requested INTEGER DEFAULT 0, heartbeat INTEGER,
 state TEXT DEFAULT 'waiting', completed INTEGER, model TEXT,
 samples INTEGER DEFAULT 0, elapsed REAL, peak REAL);
INSERT OR IGNORE INTO pilot(id) VALUES(1);
CREATE TABLE IF NOT EXISTS running(run TEXT PRIMARY KEY,expires INTEGER);
CREATE TABLE IF NOT EXISTS workset(
 source TEXT,mid INTEGER,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS deferred_jobs(
 source TEXT,mid INTEGER,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
-- Keep the decision when Telegram can only supply a newer version of its text.
CREATE TABLE IF NOT EXISTS stale_examples(
 source TEXT,mid INTEGER,revision INTEGER,PRIMARY KEY(source,mid,revision),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS tags(
 source TEXT,mid INTEGER,media INTEGER,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS staging(
 source TEXT,mid INTEGER,revision INTEGER,version INTEGER,score REAL,model TEXT,
 category TEXT,event TEXT,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS predictions(
 source TEXT,mid INTEGER,revision INTEGER,version INTEGER,category TEXT,event TEXT,
 PRIMARY KEY(source,mid),FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS ad_staging(
 source TEXT,mid INTEGER,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES staging ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS ad_flags(
 source TEXT,mid INTEGER,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES jobs ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS ad_exceptions(
 source TEXT,mid INTEGER,revision INTEGER,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
CREATE TRIGGER IF NOT EXISTS clear_ad AFTER UPDATE OF revision ON posts
WHEN NEW.revision!=OLD.revision BEGIN
 DELETE FROM ad_exceptions WHERE source=NEW.source AND mid=NEW.mid;
 DELETE FROM ad_flags WHERE source=NEW.source AND mid=NEW.mid;
END;
CREATE TABLE IF NOT EXISTS separated(event TEXT PRIMARY KEY,created INTEGER);
CREATE TABLE IF NOT EXISTS corrections(
 source TEXT,mid INTEGER,revision INTEGER,category TEXT NOT NULL,PRIMARY KEY(source,mid),
 FOREIGN KEY(source,mid) REFERENCES posts ON DELETE CASCADE);
-- Snapshot only the choices that predate the split. CREATE AS runs once,
-- including for a fresh, empty database. Do not copy post bodies or votes.
CREATE TABLE IF NOT EXISTS broad_topics AS
 SELECT source,mid,revision,category FROM corrections WHERE category IN ('politics','tech');
CREATE UNIQUE INDEX IF NOT EXISTS broad_key ON broad_topics(source,mid);
CREATE TRIGGER IF NOT EXISTS clear_broad AFTER DELETE ON corrections BEGIN
 DELETE FROM broad_topics WHERE source=OLD.source AND mid=OLD.mid;
END;
CREATE VIEW IF NOT EXISTS annotations AS
 SELECT source,mid,revision FROM corrections UNION ALL SELECT source,mid,revision FROM ad_exceptions;
CREATE TRIGGER IF NOT EXISTS reset_topic AFTER UPDATE OF revision ON posts
WHEN NEW.revision!=OLD.revision BEGIN
 DELETE FROM corrections WHERE source=NEW.source AND mid=NEW.mid;
END;
CREATE TABLE IF NOT EXISTS audit(
 source TEXT,mid INTEGER,revision INTEGER,created INTEGER,model TEXT,
 score REAL,threshold REAL,event TEXT,category TEXT,published INTEGER,PRIMARY KEY(source,mid,revision));
CREATE INDEX IF NOT EXISTS audit_time ON audit(created);
CREATE TABLE IF NOT EXISTS ad_audit(
 source TEXT,mid INTEGER,revision INTEGER,PRIMARY KEY(source,mid,revision),
 FOREIGN KEY(source,mid,revision) REFERENCES audit ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS activity(
 day TEXT,mode TEXT,seconds INTEGER,PRIMARY KEY(day,mode));
CREATE TABLE IF NOT EXISTS bookmarks(
 source TEXT,mid INTEGER,published INTEGER,category TEXT,PRIMARY KEY(source,mid));
CREATE TABLE IF NOT EXISTS intake(
 day TEXT PRIMARY KEY,received INTEGER DEFAULT 0,read_before INTEGER DEFAULT 0);
CREATE TRIGGER IF NOT EXISTS track_intake AFTER INSERT ON jobs BEGIN
 INSERT INTO intake(day,received) VALUES(date('now'),1)
 ON CONFLICT(day) DO UPDATE SET received=received+1;
END;
CREATE TABLE IF NOT EXISTS runs(
 id INTEGER PRIMARY KEY,completed INTEGER,model TEXT,samples INTEGER,
 elapsed REAL,peak INTEGER,total INTEGER,selected INTEGER,threshold REAL);
CREATE TRIGGER IF NOT EXISTS reset_revision AFTER UPDATE OF revision ON posts
WHEN NEW.revision!=OLD.revision BEGIN
 DELETE FROM staging WHERE source=NEW.source AND mid=NEW.mid;
 DELETE FROM predictions WHERE source=NEW.source AND mid=NEW.mid;
END;
"""


def token(*parts):
    return hashlib.sha256("/".join(map(str, parts)).encode()).hexdigest()


def identity(row):
    result = {
        "key": token(row["source"], row["mid"], row["revision"]),
        "author": token(row["source"]),
        "published": row["published"],
        "media": bool(row["media"]),
    }
    if "vote_time" in set(row.keys()):
        from .experiment import metadata
        if row["vote_stamp"]:
            result["key"] = token(row["source"], row["mid"], row["revision"], row["vote_stamp"])
        result.update(metadata(row), ratedAt=(row["vote_time"] or 0)//1000,
                      frozenLabel=row["frozen_label"], frozenOrigin=row["frozen_origin"],
                      feedbackOrigin=row["feedback_origin"])
    return result


def config(db):
    return dict(db.execute("SELECT * FROM pilot WHERE id=1").fetchone())


def invalidate(db):
    db.execute("UPDATE pilot SET version=version+1")
    db.execute("DELETE FROM running")
    db.execute("DELETE FROM workset")
    db.execute("DELETE FROM staging")


def manifest(db):
    keys = [
        token(*r)
        for r in db.execute("""WITH retained AS (
      SELECT source,mid,revision FROM jobs JOIN posts USING(source,mid)
      UNION SELECT source,mid,revision FROM ratings JOIN posts USING(source,mid,revision)
      UNION SELECT source,mid,revision FROM corrections JOIN posts USING(source,mid,revision)
      UNION SELECT source,mid,revision FROM ad_exceptions JOIN posts USING(source,mid,revision))
      SELECT source,mid,revision FROM retained LEFT JOIN private_posts USING(source,mid)
      WHERE suspended IS NOT 1""")
    ]
    # Stamped examples have distinct vector keys. Keep them through a successful
    # full pass while their original and feedback remain eligible.
    for source,mid,revision,stamp,context_stamp in db.execute("""
      SELECT v.source,v.mid,v.revision,v.stamp,x.stamp FROM feed_votes v
      JOIN ratings USING(source,mid,revision) JOIN posts USING(source,mid,revision)
      LEFT JOIN private_posts priv USING(source,mid)
      LEFT JOIN origin_context x ON (x.source,x.mid,x.revision)=(v.source,v.mid,v.revision)
        AND x.created>unixepoch()-172800
      WHERE priv.suspended IS NOT 1 AND v.created IS NOT NULL AND v.stamp IS NOT NULL"""):
        key=token(source,mid,revision,stamp)
        keys.append(token(key,context_stamp) if context_stamp else key)
    return keys


def stage(db, item, version):
    from . import experiment
    if config(db)["version"] != version:
        return False
    row = db.execute(
        """UPDATE jobs SET lease=NULL,expires=NULL WHERE pending=1
        AND lease=? AND expires>? RETURNING source,mid""",
        (item.lease, int(time.time())),
    ).fetchone()
    if not row:
        return False
    held = experiment.retained(db,tuple(row))
    db.execute(
        """INSERT INTO staging SELECT source,mid,revision,?,?,?,?,?
        FROM posts WHERE source=? AND mid=?""",
        (version, held[0] if held else item.score, item.model, item.category, item.event, *row),
    )
    ad = getattr(item, "ad", None)
    if held:
        ad=held[1]
        if held[2]:
            db.execute("INSERT INTO feed_pending VALUES(?,?,?)",(*row,held[2]))
    else:
        experiment.stage(db, tuple(row), getattr(item, "shadow", None))
    if ad is None:
        ad = db.execute("SELECT 1 FROM ad_flags WHERE source=? AND mid=?", tuple(row)).fetchone()
    if (
        ad
        and not db.execute(
            "SELECT 1 FROM ad_exceptions WHERE source=? AND mid=?", tuple(row)
        ).fetchone()
    ):
        db.execute("INSERT INTO ad_staging VALUES(?,?)", tuple(row))
    return True


def publish(db, version, model, samples, elapsed, peak):
    from . import experiment
    if config(db)["version"] != version:
        return False
    if db.execute(
        "SELECT 1 FROM staging WHERE version!=? OR model!=?", (version, model)
    ).fetchone():
        db.execute("DELETE FROM staging")
        return False
    now = int(time.time())
    db.execute(
        """INSERT INTO runs(completed,model,samples,elapsed,peak,total,selected,threshold)
       SELECT ?,?,?,?,?,count(*),coalesce(sum(score>=p.threshold AND ad.mid IS NULL),0),(SELECT threshold FROM pilot)
       FROM staging LEFT JOIN ad_staging ad USING(source,mid) CROSS JOIN pilot p""",
        (now, model, samples, elapsed, peak),
    )
    db.execute("DELETE FROM runs WHERE id<=(SELECT max(id)-120 FROM runs)")
    db.execute("""DELETE FROM ad_flags WHERE (source,mid) IN (SELECT source,mid FROM staging)""")
    db.execute("INSERT INTO ad_flags SELECT * FROM ad_staging")
    experiment.publish(db, now)
    new_ads = db.execute("""SELECT source,mid,revision FROM ad_staging JOIN staging USING(source,mid)
        EXCEPT SELECT source,mid,revision FROM audit""").fetchall()
    db.execute(
        """INSERT OR IGNORE INTO audit SELECT s.source,s.mid,s.revision,?,s.model,
        s.score,p.threshold,s.event,s.category,o.published FROM staging s
        JOIN posts o USING(source,mid,revision) CROSS JOIN pilot p""",
        (now,),
    )
    db.executemany("INSERT INTO ad_audit VALUES(?,?,?)", new_ads)
    db.execute(
        """INSERT OR REPLACE INTO predictions SELECT source,mid,revision,version,category,event FROM staging"""
    )
    db.execute("""UPDATE jobs SET score=s.score,model=s.model,pending=0
        FROM staging s WHERE jobs.source=s.source AND jobs.mid=s.mid""")
    db.execute("DELETE FROM staging")
    db.execute("DELETE FROM audit WHERE created<?", (now - 60 * 86400,))
    db.execute("DELETE FROM separated WHERE created<?", (now - 60 * 86400,))
    db.execute(
        """UPDATE pilot SET completed=?,model=?,samples=?,elapsed=?,peak=?,state='ready',
        heartbeat=?,requested=0""",
        (now, model, samples, elapsed, peak, now),
    )
    return True


def stats(db):
    result = config(db)
    result["runs"] = [dict(r) for r in db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 10")]
    result["intake"] = [
        dict(r) for r in db.execute("SELECT * FROM intake ORDER BY day DESC LIMIT 30")
    ]
    result["ratings"] = dict(
        db.execute(
            "SELECT label,count(*) FROM ratings JOIN posts USING(source,mid,revision) GROUP BY label"
        )
    )
    result["counts"] = dict(
        db.execute("""SELECT CASE WHEN f.mid IS NOT NULL THEN 'ads' WHEN j.score IS NULL THEN 'waiting'
        WHEN j.score>=threshold THEN 'selected' ELSE 'missed' END,count(*)
        FROM jobs j LEFT JOIN ad_flags f USING(source,mid) CROSS JOIN pilot GROUP BY 1""")
    )
    result["categories"] = dict(
        db.execute("""SELECT coalesce(c.category,t.category,'pending'),count(*)
        FROM jobs JOIN posts USING(source,mid)
        LEFT JOIN current_topics t USING(source,mid,revision)
        LEFT JOIN corrections c USING(source,mid,revision)
        LEFT JOIN ad_flags f USING(source,mid) WHERE f.mid IS NULL GROUP BY 1""")
    )
    result["corrections"] = db.execute("SELECT count(*) FROM corrections").fetchone()[0]
    result["groups"] = db.execute("""SELECT count(*) FROM (SELECT event FROM predictions
        WHERE event NOT IN (SELECT event FROM separated) GROUP BY event HAVING count(*)>1)""").fetchone()[0]
    result["split"] = db.execute("SELECT count(*) FROM separated").fetchone()[0]
    # The first decision is immutable, including its threshold. Re-scoring cannot improve history.
    result["days"] = [
        dict(r)
        for r in db.execute("""SELECT date(a.created,'unixepoch') day,
        count(*) total,sum(score>=threshold AND ad.mid IS NULL) selected,count(label) reviewed,
        sum(CASE WHEN label='like' AND score>=threshold AND ad.mid IS NULL THEN 1 ELSE 0 END) hits,
        sum(CASE WHEN label='like' AND (score<threshold OR ad.mid IS NOT NULL) THEN 1 ELSE 0 END) misses,
        sum(CASE WHEN label IS NOT NULL AND score>=threshold AND ad.mid IS NULL THEN 1 ELSE 0 END) checked_selected,
        count(DISTINCT event) events FROM audit a LEFT JOIN ratings USING(source,mid,revision)
        LEFT JOIN ad_audit ad USING(source,mid,revision)
        GROUP BY day ORDER BY day DESC LIMIT 30""")
    ]
    result["time"] = [
        dict(r) for r in db.execute("SELECT * FROM activity ORDER BY day DESC LIMIT 120")
    ]
    return result


def mark_stale(db, row, parts, album):
    """Retire only the verified original, including its full stored album."""
    address = row["source"], row["mid"]
    stored = [
        r[0] for r in db.execute(
            "SELECT part FROM album_parts WHERE source=? AND mid=? ORDER BY part", address
        )
    ]
    if bool(stored) != album or (stored or [row["mid"]]) != parts:
        return False
    changed = db.execute(
        """INSERT OR IGNORE INTO stale_examples
           SELECT p.source,p.mid,p.revision FROM posts p JOIN sources s ON s.id=p.source
           LEFT JOIN private_posts x USING(source,mid)
           WHERE (p.source,p.mid,p.revision,p.published)=(?,?,?,?)
           AND s.active AND NOT s.excluded AND x.suspended IS NOT 1""",
        (*address, row["revision"], row["published"]),
    ).rowcount
    if changed:
        db.execute("UPDATE pilot SET requested=1")
    return bool(changed)


EXAMPLE_ROWS = """FROM posts p
      JOIN sources s ON s.id=p.source LEFT JOIN ratings r USING(source,mid,revision)
      LEFT JOIN feed_votes v USING(source,mid,revision)
      LEFT JOIN feed_baseline base USING(source,mid,revision)
      LEFT JOIN feed_facts facts USING(source,mid,revision)
      LEFT JOIN private_posts priv USING(source,mid)
      LEFT JOIN corrections c USING(source,mid,revision) LEFT JOIN tags t USING(source,mid)
      LEFT JOIN broad_topics b ON (b.source,b.mid,b.revision,b.category)=(p.source,p.mid,p.revision,c.category)
      LEFT JOIN ad_exceptions e USING(source,mid,revision)
      LEFT JOIN origin_context x ON (p.source,p.mid,p.revision)=(x.source,x.mid,x.revision)
        AND x.created>unixepoch()-172800
      WHERE priv.suspended IS NOT 1 AND (? OR r.label IS NOT 'ad')
        AND (s.active OR s.excluded)
        AND NOT EXISTS(SELECT 1 FROM left_channels WHERE id=p.source)
        AND NOT EXISTS(SELECT 1 FROM stale_examples v
          WHERE (v.source,v.mid,v.revision)=(p.source,p.mid,p.revision))
        AND NOT EXISTS(SELECT 1 FROM origin_links l JOIN ratings o
          ON (l.target,l.original,l.target_revision)=(o.source,o.mid,o.revision)
          JOIN sources z ON z.id=o.source WHERE z.active AND NOT z.excluded
          AND NOT EXISTS(SELECT 1 FROM private_posts v
            WHERE (v.source,v.mid)=(o.source,o.mid) AND v.suspended)
          AND NOT EXISTS(SELECT 1 FROM stale_examples v
            WHERE (v.source,v.mid,v.revision)=(o.source,o.mid,o.revision))
          AND o.label='like' AND r.label='like'
          AND (l.source,l.mid,l.revision)=(p.source,p.mid,p.revision))
        AND (r.label IS NOT NULL OR (? AND c.category IS NOT NULL) OR (? AND e.mid IS NOT NULL))
      """


def example_counts(db, sources):
    return tuple(db.execute(
        "SELECT count(r.label), count(*)-count(r.label) " + EXAMPLE_ROWS
        + " AND p.source IN (SELECT value FROM json_each(?))",
        (True, True, True, json.dumps(sorted(sources))),
    ).fetchone())


def examples(db, topics, offset, ads=False):
    return db.execute(
        """SELECT p.*,r.label,t.media,s.active,s.excluded,c.category topic,
      CASE WHEN v.created IS NOT NULL THEN v.stamp END vote_stamp,v.created vote_time,
      v.origin feedback_origin,base.origin frozen_origin,
      CASE WHEN r.label IS NOT NULL THEN base.label END frozen_label,
      facts.fact,facts.length original_length,facts.links links_key,facts.media media_key,
      x.stamp AS context_stamp,x.data AS context_data,
      b.category IS NOT NULL broad,e.mid IS NOT NULL not_ad,priv.mid IS NOT NULL private """
        + EXAMPLE_ROWS + " ORDER BY p.source,p.mid LIMIT 256 OFFSET ?",
        (ads, topics, ads, offset),
    ).fetchall()


# A pending impression hides the skipped interval only from new feed pages.
# The Telegram watermark and the work queue still depend on the inbox update.
FEED_BOUNDARY = """max(s.read_until, coalesce((
    SELECT max(mid) FROM feed_reads WHERE source=s.id AND jump=1
), 0))"""


def _grouped(mode, verified, legacy=False, *, include_read=False, copies=None, trial=None, fold=False):
    query = f"""WITH eligible AS (
      SELECT p.source,p.mid,p.published,p.revision,j.score baseScore,
        CASE WHEN q.trial IS NOT NULL THEN q.score ELSE j.score END score,
        j.model,f.mid IS NOT NULL ad,xs.details,fx.stamp contentStamp,
        CASE WHEN x.event IS NULL THEN fx.fact END fact, sr.mid IS NOT NULL done,
        (coalesce(q.score,j.score)>=cfg.threshold AND f.mid IS NULL) picked,
        coalesce(c.category,t.category,'pending') own,c.category manualTopic,
        b.mid IS NOT NULL broadTopic,
        coalesce(t.category,'pending') predicted,
        CASE WHEN f.mid IS NULL AND x.event IS NULL AND t.event IS NOT NULL THEN t.event
             ELSE p.source||':'||p.mid END story
      FROM jobs j JOIN posts p USING(source,mid) JOIN sources s ON s.id=p.source
      LEFT JOIN current_topics t USING(source,mid,revision) LEFT JOIN separated x ON t.event=x.event
      LEFT JOIN corrections c USING(source,mid,revision)
      LEFT JOIN broad_topics b ON (b.source,b.mid,b.revision,b.category)=(p.source,p.mid,p.revision,c.category)
      LEFT JOIN ad_flags f USING(source,mid)
      LEFT JOIN feed_scores xs USING(source,mid,revision)
      LEFT JOIN feed_facts fx USING(source,mid,revision)
      LEFT JOIN selected_reads sr USING(source,mid,revision)
      LEFT JOIN feed_cohort q ON (q.source,q.mid,q.revision)=(p.source,p.mid,p.revision)
        AND q.trial=?
      CROSS JOIN pilot cfg
      WHERE s.active AND NOT p.seen AND p.mid>{FEED_BOUNDARY}
        AND (? IS NULL OR q.trial IS NOT NULL)
        AND NOT EXISTS(SELECT 1 FROM private_posts priv WHERE
          (priv.source,priv.mid)=(p.source,p.mid) AND priv.suspended)
        AND (f.mid IS NULL OR ?='missed')
        AND NOT EXISTS(SELECT 1 FROM ratings r WHERE
          (r.source,r.mid,r.revision)=(p.source,p.mid,p.revision) AND r.label='ad')
        AND (? IS NULL OR p.source IN (SELECT value FROM json_each(?)))),
      ranked AS (SELECT *,row_number() OVER w copyRank, sum(coalesce(picked,0)) OVER
        (PARTITION BY coalesce(fact,source||':'||mid)) members,
        sum(done AND picked) OVER (PARTITION BY coalesce(fact,source||':'||mid)) readGroup,
        first_value(source) OVER w leadSource,first_value(mid) OVER w leadMid
        FROM eligible WINDOW w AS (PARTITION BY coalesce(fact,source||':'||mid)
            ORDER BY picked DESC,published,source,mid)),
      themed AS (SELECT *,first_value(
          CASE WHEN ? THEN CASE own WHEN 'military' THEN 'politics' WHEN 'it' THEN 'tech' ELSE own END
          ELSE own END) OVER
          (PARTITION BY story ORDER BY manualTopic IS NULL,published,source,mid) category FROM ranked),
      grouped AS (SELECT themed.*,
          first_value(published) OVER w AS stamp,first_value(source) OVER w AS src,
          first_value(mid) OVER w AS ident FROM themed
          WHERE (?='all' OR (?='selected' AND picked AND
                ((? IS NULL AND (? OR NOT done) AND (NOT ? OR (copyRank=1 AND (? OR NOT readGroup))))
                OR (? IS NOT NULL AND copyRank>1 AND (leadSource,leadMid)=(?,?))))
             OR (?='missed' AND (NOT picked OR ad)))
          WINDOW w AS (PARTITION BY story ORDER BY published,source,mid)) """
    # Collapse split topics before grouping and pagination for an already open ten-topic tab.
    args = (trial,trial,mode,verified,verified,legacy,mode,mode,
            None if not copies else 1,include_read,fold,include_read,
            None if not copies else 1,*(copies or (None,None)),mode)
    return query, args


def series_topics(db, mode, verified, source, mids, *, legacy=False):
    """Project after grouping. A story can have an earlier lead outside the selection."""
    query, args = _grouped(mode, verified, legacy)
    counts, topics = {}, {}
    for category, size, members in db.execute(
        query
        + """SELECT category, count(*), json_group_array(CAST(mid AS TEXT))
            FILTER (WHERE source=? AND mid IN (SELECT value FROM json_each(?)))
            FROM grouped GROUP BY category""",
        (*args, source, json.dumps(mids)),
    ):
        counts[category] = size
        topics.update(dict.fromkeys(json.loads(members), category))
    return {"ok": True, "topicCounts": counts, "topics": topics}


def page(db, mode, category, after, limit=20, verified=None, order=TOPICS, counts=None, known=None,
         *, include_read=False, copies=None, trial=None, fold=False, anchor=None):
    legacy = "military" not in order
    if mode in ("saved", "review"):
        aliases = {"military": "politics", "it": "tech"} if legacy else {}
        compatible = {v: k for k, v in aliases.items()}.get(category, category)
    if mode == "saved":
        rows = db.execute(
            """SELECT b.*,0 revision,b.source||':'||b.mid story
          FROM bookmarks b JOIN sources s ON s.id=b.source WHERE s.active
          AND NOT EXISTS(SELECT 1 FROM private_posts x
                         WHERE x.source=b.source AND x.mid=b.mid AND x.suspended)
          AND (? IS NULL OR b.source IN (SELECT value FROM json_each(?)))
          AND (?='all' OR b.category IN (?,?)) AND (b.published,b.source,b.mid)>(?,?,?)
          ORDER BY b.published,b.source,b.mid LIMIT ?""",
            (verified, verified, category, category, compatible, *after, limit + 1),
        ).fetchall()
        cursor = (
            json.dumps([rows[limit - 1][k] for k in ("published", "source", "mid")])
            if len(rows) > limit
            else None
        )
        return [
            dict(r, mid=str(r["mid"]), category=aliases.get(r["category"], r["category"]))
            for r in rows[:limit]
        ], cursor
    if mode == "review":
        # Explicit blind audit can revisit already read posts. The journal retains IDs only.
        rows = db.execute(
            """SELECT a.source,a.mid,a.published,a.revision,a.category,
             a.source||':'||a.mid story,a.score,a.model FROM audit a
             JOIN sources s ON s.id=a.source LEFT JOIN ratings r USING(source,mid,revision)
             WHERE s.active AND r.label IS NULL AND (? IS NULL OR a.source IN (SELECT value FROM json_each(?)))
             AND (?='all' OR a.category IN (?,?)) AND (a.published,a.source,a.mid)>(?,?,?)
             ORDER BY a.published,a.source,a.mid LIMIT ?""",
            (verified, verified, category, category, compatible, *after, limit + 1),
        ).fetchall()
        cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            cursor = json.dumps([last["published"], last["source"], last["mid"]])
        return [
            dict(r, mid=str(r["mid"]), category=aliases.get(r["category"], r["category"]))
            for r in rows[:limit]
        ], cursor
    # Order complete groups by their earliest eligible original before applying a cursor.
    query, args = _grouped(mode, verified, legacy="military" not in order,include_read=include_read,
                           copies=copies,trial=trial,fold=fold)
    if counts is not None:
        counts.update(
            db.execute(query + "SELECT category,count(*) FROM grouped GROUP BY category", args)
        )
    if len(after) == 3:
        after = (-1, *after)
    if anchor:
        row=db.execute(query+"""SELECT category,stamp,src,ident FROM grouped
            WHERE source=? AND mid=? AND revision=?""",(*args,*anchor)).fetchone()
        if row:
            after=([*order,"pending"].index(row[0]),row[1],row[2],row[3]-1)
    # Filter already displayed originals only after topic counts and story order are fixed.
    skip = ""
    if known:
        db.create_function("on_screen", 2, lambda src, mid: token(src, mid)[:16] in known)
        skip = " AND NOT on_screen(source,mid)"
    rows = db.execute(
        query
        + """, ordered AS (
      SELECT g.*,CAST(o.key AS INTEGER) priority FROM grouped g JOIN json_each(?) o ON o.value=g.category)
      SELECT * FROM ordered WHERE (?='all' OR category=?) AND (priority,stamp,src,ident)>(?,?,?,?)"""
        + skip
        + """
       ORDER BY priority,stamp,src,ident,published,source,mid LIMIT ?""",
        (*args, json.dumps([*order, "pending"]), category, category, *after, limit * 8 + 1),
    )
    out = []
    last = None
    for row in rows:
        key = (row["priority"], row["stamp"], row["src"], row["ident"])
        if key != last and len(out) >= limit:
            return out, json.dumps(last, separators=(",", ":"))
        last = key
        out.append(dict(row, mid=str(row["mid"])))
    return out, None

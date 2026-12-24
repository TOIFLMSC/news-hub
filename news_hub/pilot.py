"""Versioned recommendation snapshots. No text, embeddings or media in audit tables."""

import hashlib
import json
import time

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
CREATE TABLE IF NOT EXISTS separated(event TEXT PRIMARY KEY,created INTEGER);
CREATE TABLE IF NOT EXISTS audit(
 source TEXT,mid INTEGER,revision INTEGER,created INTEGER,model TEXT,
 score REAL,threshold REAL,event TEXT,category TEXT,published INTEGER,PRIMARY KEY(source,mid,revision));
CREATE INDEX IF NOT EXISTS audit_time ON audit(created);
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
    return {
        "key": token(row["source"], row["mid"], row["revision"]),
        "author": token(row["source"]),
        "published": row["published"],
        "media": bool(row["media"]),
    }


def config(db):
    return dict(db.execute("SELECT * FROM pilot WHERE id=1").fetchone())


def invalidate(db):
    db.execute("UPDATE pilot SET version=version+1")
    db.execute("DELETE FROM running")
    db.execute("DELETE FROM workset")
    db.execute("DELETE FROM staging")


def manifest(db):
    return [
        token(*r)
        for r in db.execute("""SELECT source,mid,revision FROM jobs JOIN posts USING(source,mid)
      UNION SELECT source,mid,revision FROM ratings JOIN posts USING(source,mid,revision)""")
    ]


def stage(db, item, version):
    if config(db)["version"] != version:
        return False
    row = db.execute(
        """UPDATE jobs SET lease=NULL,expires=NULL WHERE pending=1
        AND lease=? AND expires>? RETURNING source,mid""",
        (item.lease, int(time.time())),
    ).fetchone()
    if not row:
        return False
    db.execute(
        """INSERT INTO staging SELECT source,mid,revision,?,?,?,?,?
        FROM posts WHERE source=? AND mid=?""",
        (version, item.score, item.model, item.category, item.event, *row),
    )
    return True


def publish(db, version, model, samples, elapsed, peak):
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
       SELECT ?,?,?,?,?,count(*),coalesce(sum(score>=p.threshold),0),(SELECT threshold FROM pilot)
       FROM staging CROSS JOIN pilot p""",
        (now, model, samples, elapsed, peak),
    )
    db.execute("DELETE FROM runs WHERE id<=(SELECT max(id)-120 FROM runs)")
    db.execute(
        """INSERT OR IGNORE INTO audit SELECT s.source,s.mid,s.revision,?,s.model,
        s.score,p.threshold,s.event,s.category,o.published FROM staging s
        JOIN posts o USING(source,mid,revision) CROSS JOIN pilot p""",
        (now,),
    )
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
        db.execute("""SELECT CASE WHEN j.score IS NULL THEN 'waiting'
        WHEN j.score>=threshold THEN 'selected' ELSE 'missed' END,count(*)
        FROM jobs j CROSS JOIN pilot GROUP BY 1""")
    )
    result["categories"] = dict(
        db.execute("""SELECT coalesce(category,'other'),count(*)
        FROM jobs LEFT JOIN predictions USING(source,mid) GROUP BY 1""")
    )
    result["groups"] = db.execute("""SELECT count(*) FROM (SELECT event FROM predictions
        WHERE event NOT IN (SELECT event FROM separated) GROUP BY event HAVING count(*)>1)""").fetchone()[0]
    result["split"] = db.execute("SELECT count(*) FROM separated").fetchone()[0]
    # The first decision is immutable, including its threshold. Re-scoring cannot improve history.
    result["days"] = [
        dict(r)
        for r in db.execute("""SELECT date(a.created,'unixepoch') day,
        count(*) total,sum(score>=threshold) selected,count(label) reviewed,
        sum(CASE WHEN label='like' AND score>=threshold THEN 1 ELSE 0 END) hits,
        sum(CASE WHEN label='like' AND score<threshold THEN 1 ELSE 0 END) misses,
        sum(CASE WHEN label IS NOT NULL AND score>=threshold THEN 1 ELSE 0 END) checked_selected,
        count(DISTINCT event) events FROM audit a LEFT JOIN ratings USING(source,mid,revision)
        GROUP BY day ORDER BY day DESC LIMIT 30""")
    ]
    result["time"] = [
        dict(r) for r in db.execute("SELECT * FROM activity ORDER BY day DESC LIMIT 120")
    ]
    return result


def page(db, mode, category, after, limit=20, verified=None):
    if mode == "saved":
        rows = db.execute(
            """SELECT b.*,0 revision,b.source||':'||b.mid story
          FROM bookmarks b JOIN sources s ON s.id=b.source WHERE s.active
          AND (? IS NULL OR b.source IN (SELECT value FROM json_each(?)))
          AND (?='all' OR b.category=?) AND (b.published,b.source,b.mid)>(?,?,?)
          ORDER BY b.published,b.source,b.mid LIMIT ?""",
            (verified, verified, category, category, *after, limit + 1),
        ).fetchall()
        cursor = (
            json.dumps([rows[limit - 1][k] for k in ("published", "source", "mid")])
            if len(rows) > limit
            else None
        )
        return [dict(r, mid=str(r["mid"])) for r in rows[:limit]], cursor
    if mode == "review":
        # Explicit blind audit can revisit already read posts. The journal retains IDs only.
        rows = db.execute(
            """SELECT a.source,a.mid,a.published,a.revision,a.category,
             a.source||':'||a.mid story,a.score,a.model FROM audit a
             JOIN sources s ON s.id=a.source LEFT JOIN ratings r USING(source,mid,revision)
             WHERE s.active AND r.label IS NULL AND (? IS NULL OR a.source IN (SELECT value FROM json_each(?)))
             AND (?='all' OR a.category=?) AND (a.published,a.source,a.mid)>(?,?,?)
             ORDER BY a.published,a.source,a.mid LIMIT ?""",
            (verified, verified, category, category, *after, limit + 1),
        ).fetchall()
        cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            cursor = json.dumps([last["published"], last["source"], last["mid"]])
        return [dict(r, mid=str(r["mid"])) for r in rows[:limit]], cursor
    # Order complete groups by their earliest eligible original before applying a cursor.
    rows = db.execute(
        """WITH eligible AS (
      SELECT p.source,p.mid,p.published,p.revision,j.score,j.model,coalesce(t.category,'other') category,
        CASE WHEN x.event IS NULL AND t.event IS NOT NULL THEN t.event
             ELSE p.source||':'||p.mid END story
      FROM jobs j JOIN posts p USING(source,mid) JOIN sources s ON s.id=p.source
      LEFT JOIN predictions t USING(source,mid,revision) LEFT JOIN separated x ON t.event=x.event
      CROSS JOIN pilot
      WHERE s.active AND NOT p.seen AND p.mid>s.read_until
        AND (? IS NULL OR p.source IN (SELECT value FROM json_each(?)))
        AND (?='all' OR coalesce(t.category,'other')=?)
        AND (?='all' OR (?='selected' AND j.score>=threshold)
             OR (?='missed' AND j.score<threshold))),
      ordered AS (SELECT *,first_value(published) OVER w AS stamp,first_value(source) OVER w AS src,
          first_value(mid) OVER w AS ident FROM eligible
          WINDOW w AS (PARTITION BY story ORDER BY published,source,mid))
      SELECT * FROM ordered WHERE (stamp,src,ident)>(?,?,?)
       ORDER BY stamp,src,ident,published,source,mid LIMIT ?""",
        (verified, verified, category, category, mode, mode, mode, *after, limit * 8 + 1),
    )
    out = []
    last = None
    for row in rows:
        key = (row["stamp"], row["src"], row["ident"])
        if key != last and len(out) >= limit:
            return out, json.dumps(last, separators=(",", ":"))
        last = key
        out.append(dict(row, mid=str(row["mid"])))
    return out, None

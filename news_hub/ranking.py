"""Offline desktop ranker. No model or GPU dependency in the server process."""

import hashlib
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from . import promotions
from .topics import SEEDS

VERSIONS = {"qwen": "97b0c614", "large": "5cf2132a", "bge": "5617a9f6"}
INTEREST_LABELS = {"like", "dislike", "topic", "style"}
TEACHING = {"help", "review"}


def load_large(path):
    """Copy the two verified BF16 shards in bounded chunks, avoiding Windows mmap commit."""
    import torch
    from transformers import AutoConfig, AutoModel
    from transformers.modeling_utils import no_init_weights

    cfg = AutoConfig.from_pretrained(path, local_files_only=True)
    with torch.device("cuda"), no_init_weights():
        model = AutoModel.from_config(cfg, dtype=torch.bfloat16)
    weights = model.state_dict()
    block = bytearray(16 * 1024**2)
    for shard in sorted(path.glob("model-*.safetensors")):
        with shard.open("rb") as f:
            size = int.from_bytes(f.read(8), "little")
            if size > 10000000:
                raise ValueError("bad header")
            header = json.loads(f.read(size))
            header.pop("__metadata__", None)
            for name, info in header.items():
                target = weights.pop(name)
                start, end = info["data_offsets"]
                if (
                    info["dtype"] != "BF16"
                    or list(target.shape) != info["shape"]
                    or end - start != 2 * target.numel()
                ):
                    raise ValueError("unexpected tensor")
                f.seek(8 + size + start)
                flat = target.view(-1)
                for pos in range(0, end - start, len(block)):
                    span = memoryview(block)[: min(len(block), end - start - pos)]
                    if f.readinto(span) != len(span):
                        raise ValueError("short weight")
                    flat[pos // 2 : pos // 2 + len(span) // 2].copy_(
                        torch.frombuffer(span, dtype=torch.bfloat16)
                    )
    if weights:
        raise ValueError("missing weights")
    return model.eval()


class Encoder:
    def __init__(self, root, name="qwen", device="cuda"):
        import torch
        from transformers import AutoModel, AutoTokenizer

        path = Path(root) / name
        if not (path / "revision.txt").read_text().startswith(VERSIONS[name]):
            raise ValueError("unexpected encoder revision")
        if device == "cuda":
            if (
                not torch.cuda.is_available()
                or torch.cuda.mem_get_info()[0] < (12 if name == "large" else 5) * 1024**3
            ):
                raise RuntimeError("GPU busy")
            torch.cuda.reset_peak_memory_stats()
        self.device, self.name = device, name
        self.version = f"{name}-{VERSIONS[name]}-v1"
        self.tokenizer = AutoTokenizer.from_pretrained(
            path, local_files_only=True, padding_side="right" if name == "bge" else "left"
        )
        self.model = (
            load_large(path)
            if name == "large" and device == "cuda"
            else AutoModel.from_pretrained(
                path,
                local_files_only=True,
                weights_only=True,
                dtype=torch.bfloat16 if device == "cuda" else torch.float32,
            )
            .eval()
            .to(device)
        )
        self.model.config.use_cache = False

    def encode(self, texts):
        import torch

        # Bound each microbatch and pool chunks by their token count.
        tokens = self.tokenizer(texts, add_special_tokens=True, verbose=False)["input_ids"]
        spans = []
        for i, ids in enumerate(tokens):
            for start in range(0, min(len(ids), 8192), 1024):
                spans.append((i, ids[start : start + 1024]))
        spans.sort(key=lambda x: len(x[1]))
        sums = np.zeros((len(texts), self.model.config.hidden_size), np.float32)
        with torch.inference_mode():
            while spans:
                n = max(1, min(32, 4096 // len(spans[-1][1])))
                batch = spans[-n:]
                del spans[-n:]
                inputs = self.tokenizer.pad(
                    {"input_ids": [ids for _, ids in batch]},
                    padding=True,
                    return_tensors="pt",
                    verbose=False,
                ).to(self.device)
                out = self.model(**inputs).last_hidden_state[:, 0 if self.name == "bge" else -1]
                vectors = torch.nn.functional.normalize(out.float(), dim=-1).cpu().numpy()
                for (i, ids), vec in zip(batch, vectors, strict=True):
                    sums[i] += vec * len(ids)
        return sums / np.maximum(np.linalg.norm(sums, axis=1, keepdims=True), 1e-8)


class Cache:
    """Persist vectors only on the desktop. Drop keys absent from the latest manifest."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS vectors(key TEXT PRIMARY KEY, model TEXT, vector BLOB)"
        )

    def prune(self, keys):
        self.db.execute("CREATE TEMP TABLE valid(key TEXT PRIMARY KEY)")
        self.db.executemany("INSERT OR IGNORE INTO valid VALUES(?)", [(k,) for k in keys])
        self.db.execute("DELETE FROM vectors WHERE key NOT IN (SELECT key FROM valid)")
        self.db.execute("DROP TABLE valid")
        self.db.commit()

    def vectors(self, encoder, rows, *, cached_only=False):
        found = {}
        missing = {}
        inputs = []
        for row in rows:
            text = row["body"].strip() or "Вложение без подписи"
            # An album caption can change without advancing the maximum edit date.
            # Bind the model field to the exact encoder input and keep the old
            # three-column layout, so a rollback also treats new entries as misses.
            digest = hashlib.sha256(text.encode("utf8")).hexdigest()
            key = (row["key"], f"{encoder.version}:{digest}")
            inputs.append(key)
            hit = self.db.execute(
                "SELECT vector FROM vectors WHERE key=? AND model=?", key
            ).fetchone()
            if hit:
                found[key] = np.frombuffer(hit[0], np.float32)
            else:
                missing[key] = text
        if missing and cached_only:
            raise LookupError("comparison needs a cached vector")
        for i in range(0, len(missing), 64):
            keys = list(missing)[i : i + 64]
            vectors = encoder.encode([missing[k] for k in keys])
            with self.db:
                for key, v in zip(keys, vectors, strict=True):
                    found[key] = v
                    self.db.execute(
                        "INSERT OR REPLACE INTO vectors VALUES(?,?,?)",
                        (*key, v.tobytes()),
                    )
        return np.stack([found[key] for key in inputs])


def form(row):
    text = row["body"]
    return [
        min(1, len(text) / 1600),
        float("http" in text),
        float(any(c.isdigit() for c in text)),
        min(1, text.count("!") / 3),
        min(1, text.count("\n") / 8),
        float(row.get("media", False)),
    ]


def features(rows, vectors):
    return np.column_stack((vectors, np.array([form(r) for r in rows], np.float32) * 0.20))


def with_context(item):
    context = item.get("context")
    if not context:
        return item
    text = item["body"].strip()
    for label, field in (("В ответ на", "parent"), ("На фото", "summary")):
        extra = context.get(field, "").strip()
        if extra and extra.casefold() not in text.casefold():
            text += f"\n{label}: {extra}"
    return dict(item, body=text.strip()) if text != item["body"].strip() else item


def fit_logistic(x, y, weights):
    """Both profiles share the same class balancing and ridge regularization."""
    w = np.zeros(x.shape[1], np.float32)
    weight = weights.copy()
    for sign in (-1, 1):
        mask = y == sign
        weight[mask] /= 2 * weight[mask].sum()
    for _ in range(90):
        w += 2 * (x.T @ (weight * y / (1 + np.exp(np.clip(y * (x @ w), -30, 30)))) - 0.025 * w)
    return w


class Profile:
    def __init__(self, examples, vectors):
        keep = [
            i
            for i, r in enumerate(examples)
            if r.get("label") in INTEREST_LABELS and r["body"].strip()
        ]
        self.examples = [examples[i] for i in keep]
        self.by_identity = defaultdict(set)
        for i, row in enumerate(self.examples):
            self.by_identity["key", row["key"]].add(i)
            if row.get("origin"):
                self.by_identity["origin", row["origin"]].add(i)
            if row.get("feedbackOrigin") in TEACHING and row.get("fact"):
                self.by_identity["fact", row["fact"]].add(i)
        self.mode = "cold"
        self.coefficients = None
        if not self.examples:
            return
        self.v = np.stack([vectors[i] for i in keep])
        self.y = np.array([1 if r["label"] == "like" else -1 for r in self.examples], np.float32)
        self.weight = np.array(
            [{"style": 0.25, "dislike": 0.6}.get(r["label"], 1) for r in self.examples], np.float32
        )
        self.mode = "neighbors"
        self.authors = Counter(r["author"] for r in self.examples)
        self.bias = Counter()
        for r, y, w in zip(self.examples, self.y, self.weight, strict=True):
            self.bias[r["author"]] += float(y * w)
        # Class-balanced ridge-regularized logistic head, refit from the current snapshot.
        if min(sum(self.y > 0), sum(self.y < 0)) >= 4 and len(self.y) >= 12:
            self.mode = "logistic"
            x = features(self.examples, self.v)
            self.coefficients = fit_logistic(x, self.y, self.weight)

    def exclusions(self, item):
        own = self.by_identity.get(("key", item["key"]), set()) | self.by_identity.get(
            ("origin", item.get("origin")), set()
        )
        facts = {item.get("fact")} | {self.examples[i].get("fact") for i in own}
        for fact in facts:
            own.update(self.by_identity.get(("fact", fact), ()))
        return own

    def without(self, excluded):
        """Refit before scoring, including the channel, format and regression terms."""
        keep = [i for i in range(len(self.examples)) if i not in excluded]
        return Profile([self.examples[i] for i in keep], self.v[keep])

    def score(self, rows, v):
        if self.mode == "cold":
            return np.full(len(rows), 0.5)
        sim = v @ self.v.T

        def nearest(mask):
            if not mask.any():
                return 0
            top = np.sort(np.maximum(0, sim[:, mask] - 0.40) * self.weight[mask], axis=1)[:, -3:]
            return top.mean(axis=1)

        value = (nearest(self.y > 0) - nearest(self.y < 0)) * 5
        if self.coefficients is not None:
            value = 0.5 * value + features(rows, v) @ self.coefficients
        value += np.array(
            [0.32 * self.bias[r["author"]] / (6 + self.authors[r["author"]]) for r in rows]
        )
        return 1 / (1 + np.exp(-value))


def terms(text):
    return {w[:6] for w in re.findall(r"[а-яёa-z]{5,}", text.casefold())}


class Stories:
    """Anchor comparison, bounded by time and count. Never merge through a chain."""

    def __init__(self):
        self.anchors = []

    def add(self, row, v):
        t = row["published"]
        words = terms(row["body"])
        nums = set(re.findall(r"\b\d+(?:[.,]\d+)?\b", row["body"]))
        if len(words) < 3:
            return row["key"]
        self.anchors = [a for a in self.anchors[-2048:] if abs(t - a[0]) <= 36 * 3600]
        for _, authors, other, numbers, vec, key in reversed(self.anchors):
            if row["author"] in authors or len(authors) >= 8 or nums != numbers:
                continue
            shared = len(words & other)
            if (
                shared >= 3
                and shared / min(len(words), len(other)) >= 0.4
                and float(vec @ v) >= 0.80
            ):
                authors.add(row["author"])
                return key
        self.anchors.append((t, {row["author"]}, words, nums, v, row["key"]))
        return row["key"]


# Topic names are broad. Short technical follow-ups often omit the force or
# military unit named by the parent. Require independent evidence on BOTH sides.
MILITARY = re.compile(
    r"\b(?:ввс|вкс|вмф|пво|нато|минобороны|вооруж[её]нн\w* сил\w*|"
    r"военн\w* (?:авиаци|баз|подразделени|учени|флот)\w*|боев\w* (?:вылет|дежурств)\w*|"
    r"замкомэск\w*|комэск\w*|истребител\w*|бомбардировщик\w*|военкомат\w*)\b",
    re.IGNORECASE,
)
OPERATIONS = re.compile(
    r"\b(?:пол[её]т\w*|вылет\w*|авиаци\w*|экипаж\w*|аэродром\w*|самол[её]т\w*|"
    r"вертол[её]т\w*|запчаст\w*|топлив\w*|горюч\w*|керосин\w*|снабжени\w*|"
    r"разв[её]ртывани\w*|боекомплект\w*|перехват\w*|ракет\w*|взл[её]т\w*|операци\w*)\b",
    re.IGNORECASE,
)


class Ranker:
    def __init__(self, encoder, cache, examples):
        self.encoder = encoder
        self.cache = cache
        self.stories = Stories()
        self.examples = examples
        self.shadow = None
        self.deferred_at = None
        self.topic_evidence = {}
        self.categories = encoder.encode([text for group in SEEDS.values() for text in group])
        interest = [r for r in examples if r.get("label") in INTEREST_LABELS]
        self.profile = Profile(interest, cache.vectors(encoder, interest) if interest else [])
        self.identity_dependent = any(
            r.get("origin") or r.get("feedbackOrigin") in TEACHING for r in self.profile.examples
        )
        self.promo_vectors = []
        for group in (
            [r for r in examples if r.get("label") == "ad"],
            [r for r in examples if r.get("notAd")],
        ):
            texts = [r for r in group if r["body"].strip()]
            self.promo_vectors.append(cache.vectors(encoder, texts) if texts else None)
        self.corrections = {}
        for i, topic in enumerate(SEEDS):
            rows = [r for r in examples if r.get("topic") == topic and r["body"].strip()]
            if rows:
                self.corrections[i] = cache.vectors(encoder, rows)
        # Pre-split corrections identify a family, never one side of a split.
        self.families = []
        for old, new in (("politics", "military"), ("tech", "it")):
            rows = [r for r in examples if r.get("broadTopic") == old and r["body"].strip()]
            if rows:
                pair = [tuple(SEEDS).index(k) for k in (old, new)]
                self.families.append((pair, cache.vectors(encoder, rows)))
        digest = hashlib.sha256()
        for r in sorted(examples, key=lambda r: r["key"]):
            label = r.get("label")
            if label == "seen":
                if not (r.get("topic") or r.get("broadTopic") or r.get("notAd")):
                    continue
                label = None
            digest.update(
                json.dumps(
                    [
                        r["key"],
                        label,
                        r.get("topic"),
                        r.get("broadTopic"),
                        bool(r.get("notAd")),
                    ]
                ).encode()
            )
            if label in INTEREST_LABELS and (
                r.get("origin") or r.get("feedbackOrigin") in TEACHING or r.get("ratedAt")
            ):
                digest.update(
                    json.dumps(
                        [
                            r.get("origin"),
                            r.get("fact"),
                            r.get("feedbackOrigin"),
                            r.get("ratedAt", 0),
                        ]
                    ).encode()
                )
        self.model = f"{encoder.version}-{self.profile.mode}-t5-{digest.hexdigest()[:12]}"

    def topic_scores(self, vectors):
        # Balance category-wide evidence with the two closest examples.
        sims = (vectors @ self.categories.T).reshape(len(vectors), len(SEEDS), -1)
        scores = (sims.mean(2) + np.sort(sims, axis=2)[:, :, -2:].mean(2)) / 2
        for pair, examples in self.families:
            nearest = (vectors @ examples.T).max(1)
            scores[:, pair] += 0.325 * np.maximum(nearest - 0.35, 0)[:, None]
        for i, examples in self.corrections.items():
            # Only the closest correction votes, so frequent topics cannot swamp rare ones.
            nearest = (vectors @ examples.T).max(1)
            scores[:, i] += 0.65 * np.maximum(nearest - 0.35, 0)
        return scores

    def topics(self, vectors):
        return [tuple(SEEDS)[i] for i in self.topic_scores(vectors).argmax(1)]

    def reply_topic(self, item, own):
        # Blend direct evidence only. Do not propagate a grandparent down a chain.
        parent = self.topic_evidence.get(item.get("topicParent"))
        body = item["body"].strip()
        military = bool(MILITARY.search(body))
        operation = bool(OPERATIONS.search(body))
        self.topic_evidence[item["key"]] = (item["author"], own.copy(), military, operation)
        if parent is not None and parent[0] == item["author"]:
            # Short comments depend most on the original. Long articles retain their own topic.
            short = len(body) <= 160
            weight = 0.6 if short else 0.25
            evidence = (
                parent[1] if parent[1] is not None else self.topic_scores(parent[4][None, :])[0]
            )
            own = (1 - weight) * own + weight * evidence
            if short and ((parent[2] and operation) or (military and parent[3])):
                # Bounded support, not a hard label. Stronger evidence still wins.
                own[tuple(SEEDS).index("military")] += 0.19
        return tuple(SEEDS)[own.argmax()]

    def compare(self, item, row, vector, original, score, cached_vectors):
        at = item["shadowAt"]
        if type(at) is not int or at <= 0 or at == self.deferred_at:
            return None
        started = time.perf_counter()
        try:
            from .ranking_v2 import Shadow, limited_blas

            with limited_blas(self.encoder):
                if self.shadow is None or self.shadow.at != at:
                    self.shadow = None
                    self.shadow = Shadow(self, at, original)
                if cached_vectors is not None:
                    context = item.get("context") or {}
                    chars = (
                        len(item["body"])
                        + len(context.get("parent", ""))
                        + len(context.get("summary", ""))
                    )
                    self.shadow.budget.check(chars * 64)
                    row = with_context(item)
                    if row is not item:
                        vector = cached_vectors.get(row["body"])
                result = self.shadow.score(item, row, vector, original, score)
            result["evalMs"] = max(0.0, (time.perf_counter() - started) * 1000)
            return result
        except MemoryError:
            self.shadow = None
            self.deferred_at = at
            return None
        except (
            ArithmeticError,
            LookupError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            sqlite3.Error,
        ):
            # Optional diagnostics must never block publication of the working score.
            return None

    def predict(self, items):
        v = self.cache.vectors(self.encoder, items)
        scoring_rows = list(items)
        scoring_vectors = v
        # Keep moderation, clustering, feedback and persistent embeddings based on
        # the original. Only the interest profile gets transient visual evidence.
        positions = []
        cached = set()
        fresh = []
        protected = {}
        scores = np.empty(len(items))
        for i, item in enumerate(items):
            context = item.get("context")
            previous = (context or {}).get("rating")
            exclusions = self.profile.exclusions(item)
            if exclusions:
                protected[i] = exclusions
            # A legacy rating does not bind the candidate's fact or exclusion set.
            if (
                previous
                and previous[0] == self.model
                and not exclusions
                and not self.identity_dependent
            ):
                scores[i] = previous[1]
                if "shadowAt" in item:
                    cached.add(i)
                continue
            fresh.append(i)
            scoring_rows[i] = with_context(item)
            if scoring_rows[i] is not item:
                positions.append(i)
        if positions:
            scoring_vectors = v.copy()
            texts = [scoring_rows[pos]["body"] for pos in positions]
            scoring_vectors[positions] = self.encoder.encode(texts)
            vectors = dict(zip(texts, scoring_vectors[positions], strict=True))
        else:
            vectors = {}
        ordinary = [i for i in fresh if i not in protected]
        if ordinary:
            scores[ordinary] = self.profile.score(
                [scoring_rows[i] for i in ordinary], scoring_vectors[ordinary]
            )
        for i, exclusions in protected.items():
            profile = self.profile.without(exclusions)
            scores[i] = profile.score([scoring_rows[i]], scoring_vectors[i : i + 1])[0]
        # Only need local topic evidence for a fallback, or for its possible parent.
        topics = (
            self.topic_scores(v)
            if any(not (r.get("context") or {}).get("category") for r in items)
            else None
        )
        positive, negative = [
            (v @ group.T).max(1) if group is not None else np.zeros(len(items))
            for group in self.promo_vectors
        ]
        for i, r in enumerate(items):
            neutral = not r["body"].strip()
            ad = bool(not neutral and promotions.classify(r["body"], positive[i], negative[i]))
            external = r.get("context")
            if external and external.get("category"):
                category = external["category"]
                if not neutral and not ad:
                    # A later batch may contain a declined reply. Delay local
                    # topic inference on its original until it is actually needed.
                    self.topic_evidence[r["key"]] = (
                        r["author"],
                        None,
                        bool(MILITARY.search(r["body"])),
                        bool(OPERATIONS.search(r["body"])),
                        v[i].copy(),
                    )
            elif neutral:
                category = "other"
            elif ad:
                category = tuple(SEEDS)[topics[i].argmax()]
            else:
                category = self.reply_topic(r, topics[i])
            result = {
                "lease": r["lease"],
                "score": 0.5 if neutral and i in fresh and i not in positions else float(scores[i]),
                "category": category,
                "ad": ad,
                "event": r["key"] if ad else self.stories.add(r, v[i]),
                "model": self.model,
            }
            if "shadowAt" in r:
                comparison = self.compare(
                    r,
                    scoring_rows[i],
                    scoring_vectors[i],
                    v[i],
                    result["score"],
                    vectors if i in cached else None,
                )
                if comparison is not None:
                    result["shadow"] = comparison
            yield result

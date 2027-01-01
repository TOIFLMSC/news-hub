"""Desktop-only comparisons on a fixed snapshot. No decisions or persistent state."""

import hashlib
import json
import math
import re
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from itertools import pairwise

import numpy as np

from .ranking import Encoder, Profile, features, fit_logistic

try:
    import psutil
except ImportError:
    psutil = None

try:
    from threadpoolctl import ThreadpoolController
except ImportError:
    blas = None
else:
    blas = ThreadpoolController()

VERSION = "feed-v2.1"
WEIGHTS = {"like": 1.0, "dislike": -0.6, "topic": -1.0}
DAY = 86400
MIB = 1024**2
MAX_EXTRA = 512 * MIB
NEAR_BYTES = 16 * MIB
NEAR_COUNT = 256
WORD = re.compile(r"[^\W_]+")


@contextmanager
def limited_blas(encoder):
    """Only the optional comparison runs under a temporary BLAS limit."""
    if blas is None:
        if isinstance(encoder, Encoder):
            raise RuntimeError("BLAS limit unavailable")
        yield
        return
    with blas.limit(limits=2, user_api="blas"):
        threads = [lib["num_threads"] for lib in blas.info() if lib["user_api"] == "blas"]
        if (isinstance(encoder, Encoder) and not threads) or any(n > 2 for n in threads):
            raise RuntimeError("BLAS limit unavailable")
        yield


def text_cost(text):
    # Count without materializing tokens. Reserve for both unigram and bigram
    # dictionaries, postings, temporary counters, and a filtered refit.
    return 64 * len(text) + 1536 * sum(1 for _ in WORD.finditer(text))


class Budget:
    """Conservative preflight plus sampled process growth, in bytes."""

    def __init__(self, examples, vector):
        self.process = None
        if psutil is not None:
            try:
                self.process = psutil.Process()
            except psutil.Error as exc:
                raise MemoryError("cannot initialize shadow memory monitor") from exc
        self.start = self.rss()
        self.peak = 0
        # Include original row references, Python metadata, cached vectors,
        # both fitted profiles, filtered copies and temporary feature matrices.
        matrix_row = (vector.size + 6) * max(vector.itemsize, 4)
        self.estimate = 8 * MIB + NEAR_BYTES + len(examples) * (4096 + 12 * matrix_row)
        for row in examples:
            self.estimate += text_cost(row["body"])
            if self.estimate > MAX_EXTRA:
                raise MemoryError("shadow profile exceeds memory budget")
        self.check()

    def rss(self):
        if self.process is None:
            return 0
        try:
            return self.process.memory_info().rss
        except psutil.Error as exc:
            raise MemoryError("cannot verify shadow memory") from exc

    def check(self, extra=0):
        self.peak = max(self.peak, self.rss() - self.start)
        if max(self.estimate, self.peak) + extra > MAX_EXTRA:
            raise MemoryError("shadow memory limit exceeded")


def fact(row):
    return row.get("fact") or row["key"]


def admissible(item, examples):
    """A context stamp can change the key of the same original between snapshots."""
    blocked = {fact(item)}
    for example in examples:
        if example["key"] == item["key"] or (
            item.get("origin") and item["origin"] == example.get("origin")
        ):
            blocked.add(fact(example))
    return [i for i, example in enumerate(examples) if fact(example) not in blocked]


def format_key(row):
    body = row["body"]
    length = row.get("originalLength", len(body))
    return (
        bool(row.get("media")),
        (length > 160) + (length > 800),
        row.get("hasLink", "http" in body),
    )


def sigmoid(value):
    return 1.0 / (1.0 + math.exp(-value))


def tokens(text):
    return WORD.findall(text.casefold())


def terms(text):
    words = tokens(text)
    return Counter(words + list(pairwise(words)))


class Tfidf:
    """Sparse word and bigram cosine with smooth IDF fitted only on training rows."""

    def __init__(self, rows):
        docs = [terms(row["body"]) for row in rows]
        counts = Counter(term for doc in docs for term in doc)
        self.idf = {term: 1 + math.log((len(docs) + 1) / (n + 1)) for term, n in counts.items()}
        self.postings = defaultdict(list)
        self.size = len(docs)
        for i, doc in enumerate(docs):
            for term, value in self.weighted(doc).items():
                self.postings[term].append((i, value))

    def weighted(self, doc):
        weights = {t: n * self.idf[t] for t, n in doc.items() if t in self.idf}
        norm = math.sqrt(sum(w * w for w in weights.values()))
        return {t: w / norm for t, w in weights.items()}

    def similarities(self, text):
        scores = np.zeros(self.size)
        for term, value in self.weighted(terms(text)).items():
            for i, weight in self.postings[term]:
                scores[i] += value * weight
        return scores


class Evidence:
    def __init__(self, rows, vectors, at):
        self.rows = [row for row in rows if row.get("label") in WEIGHTS and row["body"].strip()]
        self.vectors = np.asarray([vectors[row["key"]] for row in self.rows])
        self.weights = np.array([WEIGHTS[row["label"]] for row in self.rows])
        self.groups = defaultdict(list)
        channels = defaultdict(dict)
        formats = defaultdict(lambda: {"style": set(), "like": set()})
        for row in rows:
            label = row.get("label")
            timestamp = row.get("ratedAt", 0)
            if label in ("style", "like") and timestamp and at - timestamp <= 30 * DAY:
                formats[format_key(row)][label].add(fact(row))
        self.formats = {
            key: (len(group["style"]), len(group["like"])) for key, group in formats.items()
        }
        for i, row in enumerate(self.rows):
            sign = 1 if self.weights[i] > 0 else -1
            self.groups[fact(row), sign].append(i)
            # Count the fact once per channel, retaining the strongest vote per sign.
            votes = channels[row["author"]].setdefault(fact(row), {})
            votes[sign] = max(votes.get(sign, 0), abs(WEIGHTS[row["label"]]))
        self.bias = {
            author: 0.32
            * sum(v.get(1, 0) - v.get(-1, 0) for v in votes.values())
            / (6 + len(votes))
            for author, votes in channels.items()
        }
        positive = {key for key, sign in self.groups if sign == 1}
        negative = {key for key, sign in self.groups if sign == -1}
        self.facts = len(positive | negative)
        self.likes = len(positive - negative)
        self.dislikes = len(negative - positive)
        self.eligible = min(self.likes, self.dislikes) >= 4
        self.mode = "neighbors" if self.facts else "cold"
        self.coefficients = None
        if self.eligible and self.facts >= 12:
            self.mode = "logistic"
            weights = np.abs(self.weights).astype(np.float32)
            for indices in self.groups.values():
                group = weights[indices]
                weights[indices] *= group.max() / group.sum()
            self.coefficients = fit_logistic(
                features(self.rows, self.vectors), np.sign(self.weights).astype(np.float32), weights
            )
        self.tfidf = Tfidf(self.rows)
        self.recency = np.array(
            [
                2 ** (-(at - row["ratedAt"]) / (72 * 3600))
                if row.get("ratedAt") and at - row["ratedAt"] <= 14 * DAY
                else 0
                for row in self.rows
            ]
        )

    def nearest(self, similarities):
        contributions = np.maximum(similarities - 0.40, 0) * np.abs(self.weights)
        best = {1: [], -1: []}
        for (_, sign), indices in self.groups.items():
            best[sign].append(max(contributions[i] for i in indices))
        return tuple(
            float(np.mean(sorted(values, reverse=True)[:3])) if values else 0.0
            for values in best.values()
        )

    def score(self, item, row, vector):
        similarities = np.clip(self.vectors @ vector, -1, 1) if self.rows else np.empty(0)
        positive, negative = self.nearest(similarities)
        word_pos, word_neg = self.nearest(self.tfidf.similarities(row["body"]))
        channel = self.bias.get(item["author"], 0.0)
        similarity = (positive - negative) * (2.5 if self.coefficients is not None else 5)
        regression = 0.0
        if self.coefficients is not None:
            regression = float(features([row], vector[None, :])[0] @ self.coefficients)
        b0 = sigmoid(similarity + regression + channel)
        recent = self.weights * self.recency * np.clip((similarities - 0.55) / 0.35, 0, 1)
        r = float(recent.max(initial=0) + recent.min(initial=0))
        complaints, likes = self.formats.get(format_key(item), (0, 0))
        f = complaints / (complaints + likes + 3) if complaints >= 3 else 0.0
        return {
            "mode": self.mode,
            "eligible": self.eligible,
            "facts": self.facts,
            "likes": self.likes,
            "dislikes": self.dislikes,
            "channel": sigmoid(channel),
            "tfidf": sigmoid(5 * (word_pos - word_neg)),
            "neighbors": sigmoid(5 * (positive - negative)),
            "b0": b0,
            "recent": min(1.0, max(0.0, b0 + 0.10 * r)),
            "b": min(1.0, max(0.0, b0 + 0.10 * r - 0.05 * f)),
            "r": r,
            "f": f,
            "channelBias": channel,
            "similarity": similarity,
            "regression": regression,
            "positive": positive,
            "negative": negative,
            "styleCount": complaints,
            "formatLikes": likes,
        }


class NearDuplicates:
    """Candidates for measurement only. Never merge through an intermediate post."""

    def __init__(self):
        self.anchors = deque()
        self.bytes = 0

    def add(self, item, vector):
        size = 4096 + len(item["body"]) * 512 + vector.nbytes
        if size > NEAR_BYTES:
            return None
        words = tokens(item["body"])
        if len(words) < 20 or (item.get("media") and not item.get("mediaKey")):
            return None
        triples = set(zip(words, words[1:], words[2:]))
        # Only changes in connective words are safe to ignore without semantic proof.
        content = [w for w in words if w not in {"и", "а", "также", "ещё", "also", "and"}]
        signature = (
            content,
            re.findall(r"https?://\S+|\d+(?:[.,]\d+)*", item["body"]),
            item.get("linksKey"),
            item.get("mediaKey"),
            bool(item.get("media")),
        )
        while self.anchors and (
            self.bytes + size > NEAR_BYTES
            or len(self.anchors) >= NEAR_COUNT
            or item["published"] - self.anchors[0][0] > 36 * 3600
        ):
            self.bytes -= self.anchors.popleft()[-1]
        for published, key, group, other_vector, other_triples, other_signature, _ in reversed(
            self.anchors
        ):
            if abs(item["published"] - published) > 36 * 3600:
                continue
            if group == fact(item) or signature != other_signature or triples == other_triples:
                continue
            if len(triples & other_triples) / len(triples | other_triples) >= 0.85 and (
                float(vector @ other_vector) >= 0.92
            ):
                return key
        self.anchors.append(
            (item["published"], item["key"], fact(item), vector.copy(), triples, signature, size)
        )
        self.bytes += size
        return None


class Shadow:
    def __init__(self, ranker, at, original):
        self.at = at
        self.budget = Budget(ranker.examples, original)
        self.near = NearDuplicates()
        self.frozen = any("frozenLabel" in row for row in ranker.examples)
        self.rows = sorted(
            (
                row
                for row in ranker.examples
                if row.get("label") in (*WEIGHTS, "style")
                or row.get("frozenLabel") in (*WEIGHTS, "style")
            ),
            key=lambda row: row["key"],
        )
        self.vectors = {}
        if ranker.profile.examples:
            self.vectors.update(
                zip((r["key"] for r in ranker.profile.examples), ranker.profile.v, strict=True)
            )
        self.current = [
            row
            for row in self.rows
            if row.get("label") in (*WEIGHTS, "style") and row.get("ratedAt", 0) <= at
        ]
        self.load_vectors(ranker, self.current)
        digest = hashlib.sha256(f"{VERSION}:{ranker.encoder.version}".encode())
        for row in self.rows:
            digest.update(
                json.dumps(
                    [
                        row["key"],
                        row.get("origin"),
                        fact(row),
                        row["author"],
                        row.get("label"),
                        row.get("frozenLabel"),
                        row.get("feedbackOrigin"),
                        row.get("frozenOrigin"),
                        row.get("ratedAt", 0),
                        format_key(row),
                        row["body"],
                    ]
                ).encode()
            )
        self.profile = digest.hexdigest()
        self.base = Evidence(self.current, self.vectors, at)
        self.budget.check()
        # The current vote's timestamp says nothing about the earlier frozen label.
        frozen = [
            dict(
                row,
                label=row["frozenLabel"],
                feedbackOrigin=row.get("frozenOrigin", row.get("feedbackOrigin")),
            )
            for row in self.rows
            if row.get("frozenLabel") in (*WEIGHTS, "style") and row["body"].strip()
        ]
        try:
            self.load_vectors(ranker, frozen)
        except LookupError:
            # A stamped vote may change the key of a frozen-only example. A partial
            # A0 would silently change the comparison, so omit the entire baseline.
            self.baseline = None
        else:
            self.baseline = Profile(frozen, [self.vectors[row["key"]] for row in frozen])
        self.encoder = ranker.encoder
        self.budget.check()

    def load_vectors(self, ranker, rows):
        missing = [row for row in rows if row["key"] not in self.vectors and row["body"].strip()]
        if missing:
            if isinstance(ranker.encoder, Encoder):
                vectors = ranker.cache.vectors(ranker.encoder, missing, cached_only=True)
            else:
                vectors = ranker.cache.vectors(ranker.encoder, missing)
            self.vectors.update(zip((row["key"] for row in missing), vectors, strict=True))

    def frozen_score(self, item, row, vector):
        if self.baseline is None or not (self.frozen or item.get("frozen")):
            return None
        exclusions = self.baseline.exclusions(item)
        profile = self.baseline.without(exclusions) if exclusions else self.baseline
        return float(profile.score([row], vector[None, :])[0])

    def score(self, item, row, vector, original, a):
        self.budget.check(text_cost(row["body"]) + 8 * original.nbytes)
        if vector is None:
            if isinstance(self.encoder, Encoder):
                raise LookupError("no ready context vector")
            vector = self.encoder.encode([row["body"]])[0]
        keep = admissible(item, self.current)
        count = len(self.current) - len(keep)
        profile = self.base
        if count:
            profile = Evidence([self.current[i] for i in keep], self.vectors, self.at)
            self.budget.check()
        context = item.get("context") or {}
        insufficient = not row["body"].strip()
        result = profile.score(item, row, vector)
        result.update(
            version=VERSION,
            profile=self.profile,
            at=self.at,
            excluded=count,
            insufficient=insufficient,
            contextMissing=bool(item.get("contextMissing")),
            hasParent=bool(context.get("parent", "").strip()),
            hasSummary=bool(context.get("summary", "").strip()),
            near=self.near.add(item, original),
            a0=self.frozen_score(item, row, vector),
        )
        if insufficient:
            result.update(
                eligible=False,
                channel=a,
                tfidf=a,
                neighbors=a,
                b0=a,
                recent=a,
                b=a,
                r=0.0,
                f=0.0,
                channelBias=0.0,
                similarity=0.0,
                regression=0.0,
                positive=0.0,
                negative=0.0,
            )
            if result["a0"] is not None:
                result["a0"] = a
        self.budget.check()
        if self.budget.process is not None:
            result["evalMib"] = self.budget.peak / MIB
        return result

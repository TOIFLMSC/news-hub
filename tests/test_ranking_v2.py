import importlib.util
import json
import math
import sqlite3
import unittest
from unittest.mock import patch

if importlib.util.find_spec("numpy"):
    import numpy as np

    from news_hub.ranking import Cache, Ranker
    from news_hub.ranking_v2 import Shadow

NOW = 1_800_000_000
DAY = 86400


class Encoder:
    version = "synthetic"

    def __init__(self):
        self.calls = []

    def encode(self, texts):
        self.calls.append(texts)
        vectors = []
        for text in texts:
            cosine = {"close": 0.9, "half": 0.725, "far": 0.0}.get(text, 1.0)
            vectors.append([cosine, math.sqrt(1 - cosine**2)])
        return np.array(vectors, dtype=np.float32)


def example(key, label="like", body="close", **extra):
    return dict(key=key, author="source", body=body, label=label, **extra)


def candidate(key="target", body="target", **extra):
    return {
        "key": key,
        "author": "target",
        "body": body,
        "published": NOW,
        "lease": key,
        "shadowAt": NOW,
        **extra,
    }


def balanced(size):
    return [
        example(str(i), "dislike" if i < 4 else "like", "far" if i < 4 else "close")
        for i in range(size)
    ]


@unittest.skipUnless(importlib.util.find_spec("numpy"), "desktop dependencies")
class RankingV2Tests(unittest.TestCase):
    def ranker(self, examples):
        cache = Cache(":memory:")
        self.addCleanup(cache.db.close)
        return Ranker(Encoder(), cache, examples)

    def score(self, examples, **extra):
        result = next(self.ranker(examples).predict([candidate(**extra)]))
        return json.loads(json.dumps(result, allow_nan=False))["shadow"]

    def test_legacy_and_shadow_share_embeddings_and_preserve_results(self):
        rows = balanced(12)
        item = candidate(context={"category": "it", "parent": "reply", "summary": "photo"})
        old = dict(item)
        del old["shadowAt"]
        a = self.ranker(rows)
        b = self.ranker(rows)
        expected = next(a.predict([old]))
        result = next(b.predict([item]))
        shadow = result.pop("shadow")
        self.assertEqual(result, expected)
        self.assertEqual(a.encoder.calls, b.encoder.calls)
        self.assertTrue(shadow["hasParent"] and shadow["hasSummary"])
        self.assertNotIn("shadow", next(b.predict([old])))
        self.assertIsNone(shadow["a0"])
        with patch.object(Shadow, "score", side_effect=RuntimeError("comparison failed")):
            self.assertEqual(next(b.predict([item])), expected)

    def test_cold_one_sign_and_support_thresholds(self):
        for n, mode, eligible in [
            (0, "cold", False),
            (7, "neighbors", False),
            (8, "neighbors", True),
            (11, "neighbors", True),
            (12, "logistic", True),
        ]:
            s = self.score(balanced(n))
            self.assertEqual((s["mode"], s["eligible"], s["facts"]), (mode, eligible, n))
            self.assertAlmostEqual(
                s["b0"], 1 / (1 + math.exp(-s["similarity"] - s["regression"] - s["channelBias"]))
            )
        self.assertEqual(self.score([])["b0"], 0.5)
        self.assertFalse(self.score([example(str(i)) for i in range(12)])["eligible"])
        rows = balanced(11) + [example("copy", "dislike", fact="0")]
        self.assertEqual(self.score(rows)["mode"], "neighbors")
        rows += [example("conflict", "like", fact="0"), example("fresh")]
        s = self.score(rows)
        self.assertEqual((s["facts"], s["dislikes"], s["likes"]), (12, 3, 8))
        self.assertFalse(s["eligible"])
        self.assertEqual(self.score(rows + [example("new", "topic")])["mode"], "logistic")

    def test_best_per_fact_per_sign_then_top_three_and_channel(self):
        rows = [
            example("a", body="target"),
            example("b", body="target", fact="a"),
            example("c", body="close"),
            example("d", body="half"),
            example("e", body="far"),
            example("f", "dislike", "target"),
            example("g", "topic", "half", fact="f"),
        ]
        s = self.score(rows, author="source")
        self.assertAlmostEqual(s["positive"], (0.6 + 0.5 + 0.325) / 3)
        self.assertAlmostEqual(s["negative"], 0.6 * 0.6)
        self.assertAlmostEqual(s["channelBias"], 0.32 * (4 - 1) / (6 + 5))
        self.assertAlmostEqual(s["similarity"], 5 * (s["positive"] - s["negative"]))
        self.assertEqual(s["neighbors"], self.score(rows)["b0"])

    def test_duplicate_weight_is_shared_by_logistic(self):
        rows = balanced(12)
        extra = [example("copy", "like", fact="4"), example("copy2", "dislike", "far", fact="0")]
        base = self.score(rows, author="source")
        copies = self.score(rows + extra, author="source")
        for key in ("b0", "channelBias", "regression", "positive", "negative"):
            self.assertAlmostEqual(base[key], copies[key], places=6)

    def test_snapshot_decay_and_replacement(self):
        rows = [example("a", ratedAt=NOW - 3 * DAY)]
        worker = self.ranker(rows)
        for at, expected in [(NOW, 0.5), (NOW + 3 * DAY, 0.25), (NOW + 12 * DAY, 0)]:
            s = next(worker.predict([candidate(shadowAt=at)]))["shadow"]
            self.assertAlmostEqual(s["r"], expected)
            self.assertAlmostEqual(s["b"], min(1, s["b0"] + 0.1 * expected))
        for label in ("ad", "repeat", "style", "seen", None):
            s = self.score([example("a", label, ratedAt=NOW)])
            self.assertEqual((s["r"], s["facts"], s["b0"]), (0, 0, 0.5))
        self.assertEqual(self.score([example("a", ratedAt=0)])["r"], 0)
        self.assertEqual(self.score([example("a", ratedAt=NOW + 1)])["facts"], 0)
        self.assertAlmostEqual(
            self.score([example("a", "dislike", "half", ratedAt=NOW)])["r"], -0.3
        )

    def test_format_only_and_original_boundaries(self):
        rows = [
            example(str(i), "style", ratedAt=NOW - 30 * DAY, originalLength=160, hasLink=False)
            for i in range(3)
        ]
        rows += [
            example("copy", "style", ratedAt=NOW, fact="0"),
            example("old", "style", ratedAt=NOW - 30 * DAY - 1),
            example("like", ratedAt=NOW),
        ]
        item = {
            "body": "x" * 160,
            "context": {"summary": "https://photo", "parent": "", "category": "it"},
        }
        s = self.score(rows, **item)
        self.assertEqual((s["styleCount"], s["formatLikes"], s["facts"]), (3, 1, 1))
        self.assertAlmostEqual(s["f"], 3 / 7)
        self.assertAlmostEqual(s["b"], min(1, s["b0"] + 0.1 * s["r"] - 0.05 * s["f"]))
        for extra in ({"media": True}, {"hasLink": True}, {"originalLength": 161}):
            self.assertEqual(self.score(rows, **extra)["f"], 0)
        self.assertEqual(self.score(rows[:2])["f"], 0)
        self.assertEqual(self.score(rows[:3], author="source")["channelBias"], 0)

    def test_self_and_copies_leave_every_component_including_regression(self):
        rows = balanced(12)
        for row in rows:
            row["frozenLabel"] = row["label"]
        blocked = [
            example("same", fact="fact", origin="old", ratedAt=NOW, frozenLabel="like"),
            example("copy", fact="fact", ratedAt=NOW, frozenLabel="topic", feedbackOrigin="help"),
            example("version", origin="origin", ratedAt=NOW, frozenLabel="like"),
        ]
        item = candidate("same", body="close", fact="fact", origin="origin", author="source")
        result = next(self.ranker(rows + blocked).predict([item]))
        control = next(self.ranker(rows).predict([item]))
        self.assertEqual(result["score"], control["score"])
        shadow = result["shadow"]
        self.assertEqual(shadow["excluded"], 3)
        for key in shadow.keys() - {"profile", "excluded"}:
            self.assertEqual(shadow[key], control["shadow"][key], key)
        self.assertNotEqual(shadow["profile"], control["shadow"]["profile"])
        other = self.score(rows + blocked, key="other", author="source")
        self.assertEqual(other["facts"], 14)

    def test_cached_decision_and_frozen_profile(self):
        worker = self.ranker([example("same", frozenLabel="dislike")])
        item = candidate(
            "same",
            body="close",
            context={
                "rating": [worker.model, 0.37],
                "category": "it",
                "summary": "photo",
                "parent": "",
            },
        )
        result = next(worker.predict([item]))
        self.assertEqual(result["score"], 0.5)
        self.assertEqual(result["shadow"]["b0"], 0.5)
        self.assertEqual(result["shadow"]["a0"], 0.5)
        other = next(worker.predict([candidate()]))
        self.assertLess(other["shadow"]["a0"], 0.5)
        self.assertGreater(other["score"], 0.5)
        self.assertEqual(self.score([], frozen=True)["a0"], 0.5)
        self.assertLess(self.score([example("a", None, frozenLabel="topic")])["a0"], 0.5)

    def test_cached_context_reuses_identical_input_and_fails_open(self):
        worker = self.ranker([])
        context = {"category": "it", "parent": "reply", "summary": "photo"}
        item = candidate("cached", context={**context, "rating": [worker.model, 0.3]})
        fresh = candidate("fresh", context=context)
        cached, original = worker.predict([item, fresh])
        self.assertEqual(cached["score"], 0.3)
        self.assertEqual(cached["shadow"]["b"], original["shadow"]["b"])
        rich = [text for batch in worker.encoder.calls for text in batch if "На фото" in text]
        self.assertEqual(len(rich), 1)
        with patch.object(worker.encoder, "encode", side_effect=RuntimeError("unavailable")):
            result = next(worker.predict([item]))
        self.assertEqual(result["score"], 0.3)
        self.assertNotIn("shadow", result)

    def test_origin_across_context_keys_excludes_all_copies(self):
        rows = [
            example("old", origin="origin", fact="fact"),
            example("copy", fact="fact", feedbackOrigin="review"),
        ]
        result = next(self.ranker(rows).predict([candidate(origin="origin")]))
        self.assertEqual(result["score"], 0.5)
        self.assertEqual(result["shadow"]["facts"], 0)
        self.assertEqual(result["shadow"]["excluded"], 2)

    def test_a_guard_independent_of_shadow_for_ordinary_and_taught_copies(self):
        item = candidate(fact="f", origin="new")
        plain = dict(item)
        del plain["shadowAt"]
        for origin in ("all", "chat", "help", "review"):
            row = example("old", "topic", "target", origin="old", fact="f", feedbackOrigin=origin)
            worker = self.ranker([row])
            expected = next(worker.predict([plain]))
            result = next(worker.predict([item]))
            self.assertEqual(result["shadow"]["facts"], 0)
            del result["shadow"]
            self.assertEqual(result, expected)
            if origin in ("help", "review"):
                self.assertEqual(result["score"], 0.5)
            else:
                self.assertAlmostEqual(result["score"], 1 / (1 + math.exp(3)))
            with patch.object(Shadow, "score", side_effect=RuntimeError("unavailable")):
                self.assertEqual(next(worker.predict([item])), expected)

    def test_legacy_rating_invalidated_by_exclusion_metadata(self):
        row = example("old", "topic", "target", origin="old", fact="other", feedbackOrigin="help")
        worker = self.ranker([row])
        item = candidate(fact="f", origin="new")
        old = next(worker.predict([item]))
        context = {"category": "it", "rating": [worker.model, old["score"]]}
        for changes in ({"fact": "f"}, {"origin": "new"}, {"ratedAt": NOW + 1}):
            changed = self.ranker([{**row, **changes}])
            self.assertNotEqual(worker.model, changed.model)
            current = next(changed.predict([{**item, "context": context}]))
            fresh = next(changed.predict([item]))
            self.assertEqual(current["score"], fresh["score"])
            if "ratedAt" not in changes:
                self.assertEqual(current["score"], 0.5)
        # A candidate-only change cannot be inferred from the old model identifier.
        for changes in ({"fact": "other"}, {"origin": "old"}):
            result = next(worker.predict([{**item, **changes, "context": context}]))
            self.assertEqual(result["score"], 0.5)
            context["rating"][1] = 0.5
            result = next(worker.predict([{**item, "context": context}]))
            self.assertEqual(result["score"], old["score"])

    def test_neutral_views_do_not_change_either_score(self):
        rows = balanced(12)
        views = [example(f"view{i}", "seen", "target", ratedAt=NOW) for i in range(50)]
        item = candidate(author="source")
        for prior in ([], rows):
            previous = next(self.ranker(prior).predict([item]))
            result = next(self.ranker(prior + views).predict([item]))
            self.assertEqual(result, previous)

    def test_frozen_uses_old_label_despite_later_vote(self):
        before = example("old", "like", "target", frozenLabel="like", ratedAt=NOW - 1)
        after = {**before, "label": "topic", "ratedAt": NOW + 1}
        old, current = self.score([before]), self.score([after])
        self.assertEqual(old["a0"], current["a0"])
        self.assertGreater(current["a0"], 0.5)
        self.assertEqual((current["facts"], current["b0"]), (0, 0.5))
        self.assertEqual(self.score([after], key="old")["a0"], 0.5)
        self.assertEqual(self.score([], frozen=True)["a0"], 0.5)

    def test_frozen_cache_read_and_write_failures_preserve_a_and_allow_retry(self):
        for failure in ("SELECT", "INSERT"):
            worker = self.ranker([example("old", None, "target", frozenLabel="like")])
            item = candidate()
            plain = dict(item)
            del plain["shadowAt"]
            expected = next(worker.predict([plain]))
            db = worker.cache.db
            if failure == "SELECT":
                original = worker.cache.vectors

                def locked(encoder, rows, read=original):
                    if rows[0]["key"] == "old":
                        raise sqlite3.OperationalError("database is locked")
                    return read(encoder, rows)

                with patch.object(worker.cache, "vectors", side_effect=locked):
                    self.assertEqual(next(worker.predict([item])), expected)
            else:
                db.execute("""CREATE TRIGGER fail BEFORE INSERT ON vectors
                    BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END""")
                self.assertEqual(next(worker.predict([item])), expected)
                self.assertFalse(db.in_transaction)
                db.execute("DROP TRIGGER fail")
            result = next(worker.predict([item]))
            self.assertGreater(result["shadow"]["a0"], 0.5)
            del result["shadow"]
            self.assertEqual(result, expected)

    def test_empty_and_context_only(self):
        rows = balanced(12)
        no_text = self.score(rows, body=" ", contextMissing=True)
        self.assertTrue(no_text["insufficient"] and no_text["contextMissing"])
        self.assertFalse(no_text["eligible"])
        self.assertEqual(no_text["b"], 0.5)
        photo = self.score(
            rows, body="", context={"category": "it", "parent": "", "summary": "photo"}
        )
        self.assertTrue(photo["eligible"])
        self.assertFalse(photo["insufficient"])

    def test_tfidf_only_learns_from_past_and_uses_order(self):
        rows = [example("a", body="синий мост"), example("b", "topic", "мост синий")]
        self.assertGreater(self.score(rows, body="синий мост")["tfidf"], 0.5)
        self.assertLess(self.score(rows, body="мост синий")["tfidf"], 0.5)
        self.assertEqual(self.score(rows, body="гроза")["tfidf"], 0.5)
        self.assertEqual(self.score(rows[:1], key="a", body="синий мост")["tfidf"], 0.5)

    def test_near_duplicates_only_mark_stats_and_exclude_continuations(self):
        body = " ".join(f"слово{i}" for i in range(60))
        similar = body.replace("слово30", "также слово30")
        first = candidate("anchor", body)
        worker = self.ranker([])
        next(worker.predict([first]))
        result = next(worker.predict([candidate("next", similar)]))
        self.assertEqual(result["shadow"]["near"], "anchor")
        self.assertEqual(result["event"], "next")
        self.assertEqual(result["shadow"]["b"], 0.5)
        for text, extra in [
            (similar.replace("слово10", "слово999"), {}),
            (similar.replace("слово10", "не слово10"), {}),
            (similar, {"linksKey": "different"}),
            (similar, {"media": True, "mediaKey": "different"}),
            (similar, {"published": NOW + 36 * 3600 + 1}),
        ]:
            worker = self.ranker([])
            next(worker.predict([first]))
            second = next(worker.predict([candidate("other", text, **extra)]))
            self.assertIsNone(second["shadow"]["near"])

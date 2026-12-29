import importlib.util
import unittest

from news_hub.pilot import TOPICS
from news_hub.topics import SEEDS


class Topics(unittest.TestCase):
    def test_promotions(self):
        from news_hub.promotions import classify

        for text in (
            "Нашёл канал @demo_test, рекомендую подписаться",
            "Стоит почитать и подписаться на этот канал @demo_test",
            "Реклама. ООО Пример",
            "erid: zz1234",
        ):
            self.assertTrue(classify(text, 0, 0))
        for text in (
            "В городе открыли парк.\nПодпишись на наш канал",
            "Курс вырос на 1%.\nПодписаться",
            "Рынок рекламы вырос на 10%",
            "Мошенники рекомендуют подписаться на канал",
        ):
            self.assertFalse(classify(text, 0.7, 0))
        ambiguous = "Читаю блог @demo_test уже два месяца"
        self.assertFalse(classify(ambiguous, 0, 0))
        self.assertTrue(classify(ambiguous, 0.71, 0))
        self.assertFalse(classify(ambiguous, 0.71, 0.74))

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "desktop dependencies")
    def test_topic_parent_is_local_to_author_and_direct_edge(self):
        from types import SimpleNamespace

        import numpy as np

        from news_hub.ranking import Ranker

        seeds = np.repeat(np.eye(len(TOPICS)), 8, axis=0)
        basis = np.eye(len(TOPICS))
        model = SimpleNamespace(encode=lambda _: seeds, version="test")
        units = dict(zip(TOPICS, basis, strict=True))
        vectors = {
            "p": units["politics"],
            "r": units["economy"],
            "f": units["ai"],
            "m": units["economy"] * 0.1,
        }
        cache = SimpleNamespace(vectors=lambda _, rows: np.stack([vectors[x["key"]] for x in rows]))

        def row(key, target=None, author="one", body="Короткое продолжение"):
            return {
                "key": key,
                "author": author,
                "body": body,
                "lease": key,
                "published": 1,
                "topicParent": target,
            }

        def run(rows):
            ranker = Ranker(model, cache, [])
            return [next(ranker.predict([r])) for r in rows]

        base = run([row("p"), row("r"), row("f")])
        change = run([row("p"), row("r", "p"), row("f", "r")])
        self.assertEqual([r["category"] for r in change], ["politics", "politics", "economy"])
        self.assertEqual([r["category"] for r in base], ["politics", "economy", "ai"])
        for old, new in zip(base, change, strict=True):
            for key in ("event", "score", "ad"):
                self.assertEqual(old[key], new[key])
        for parent, reply in [
            (row("p"), row("r", "p", "other")),
            (row("p"), row("r", "p", body="Обзор экономики. " * 20)),
            (row("p"), row("r", "absent")),
            (row("p", body=""), row("r", "p")),
            (row("p", body="Реклама. ООО Пример"), row("r", "p")),
        ]:
            self.assertEqual(run([parent, reply])[-1]["category"], "economy")
        for text, expected in [
            ("Учения военной авиации", "military"),
            ("ВВС начали боевое дежурство", "military"),
            ("Цены на гражданские рейсы", "economy"),
        ]:
            reply = row("m", "m0", body="Самолёты ожидают топливо.")
            vectors["m0"] = vectors["m"]
            self.assertEqual(run([row("m0", body=text), reply])[-1]["category"], expected)

    def test_balanced_examples(self):
        self.assertEqual(tuple(SEEDS), TOPICS)
        self.assertEqual({len(v) for v in SEEDS.values()}, {8})
        self.assertEqual(len({s for rows in SEEDS.values() for s in rows}), 96)
        self.assertEqual(TOPICS[TOPICS.index("politics") + 1], "military")
        self.assertEqual(TOPICS[TOPICS.index("tech") + 1], "it")

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "desktop dependencies")
    def test_correction_moves_neighbors_without_voting(self):
        from types import SimpleNamespace

        import numpy as np

        from news_hub.ranking import Ranker

        vectors = np.repeat(np.eye(len(TOPICS)), 8, axis=0)
        encoder = SimpleNamespace(encode=lambda _: vectors, version="test")
        vector = np.zeros(len(TOPICS))
        for name, weight in {
            "politics": 0.15,
            "economy": 0.18,
            "ai": 0.24,
            "tech": 0.26,
            "health": 0.04,
            "games": 0.1,
            "humor": 0.1,
        }.items():
            vector[TOPICS.index(name)] = weight
        cache = SimpleNamespace(
            vectors=lambda enc, rows: np.stack([vector / np.linalg.norm(vector)] * len(rows))
        )
        base = Ranker(encoder, cache, [])
        corrected = Ranker(
            encoder, cache, [{"key": "a", "topic": "ai", "label": None, "body": "пример"}]
        )
        self.assertEqual(corrected.profile.mode, "cold")
        self.assertNotEqual(corrected.model, base.model)
        self.assertEqual(base.topics(vector[None, :]), ["tech"])
        self.assertEqual(corrected.topics(cache.vectors(None, [1])), ["ai"])
        self.assertEqual(
            corrected.topics(np.eye(len(TOPICS))[[TOPICS.index("science")]]), ["science"]
        )
        for old, new in (("politics", "military"), ("tech", "it")):
            prior = Ranker(encoder, cache, [{"key": "a", "broadTopic": old, "body": "пример"}])
            delta = (prior.topic_scores(vector[None, :]) - base.topic_scores(vector[None, :]))[0]
            self.assertGreater(delta[TOPICS.index(old)], 0)
            self.assertAlmostEqual(delta[TOPICS.index(old)], delta[TOPICS.index(new)])
            self.assertEqual(np.count_nonzero(delta), 2)
            self.assertEqual(prior.profile.mode, "cold")
        for label in ["ad", "repeat"]:
            neutral = Ranker(encoder, cache, [{"key": "a", "label": label, "body": "пример"}])
            self.assertEqual(neutral.profile.mode, "cold")

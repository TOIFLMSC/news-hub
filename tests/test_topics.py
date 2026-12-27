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

    def test_balanced_examples(self):
        self.assertEqual(tuple(SEEDS), TOPICS)
        self.assertEqual({len(v) for v in SEEDS.values()}, {8})
        self.assertEqual(len({s for rows in SEEDS.values() for s in rows}), 80)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "desktop dependencies")
    def test_correction_moves_neighbors_without_voting(self):
        from types import SimpleNamespace

        import numpy as np

        from news_hub.ranking import Ranker

        vectors = np.repeat(np.eye(len(TOPICS)), 8, axis=0)
        encoder = SimpleNamespace(encode=lambda _: vectors, version="test")
        vector = np.array([0.15, 0.18, 0.24, 0.26, 0, 0.04, 0.1, 0.1, 0, 0])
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
        self.assertEqual(corrected.topics(np.eye(len(TOPICS))[[4]]), ["science"])
        for label in ["ad", "repeat"]:
            neutral = Ranker(encoder, cache, [{"key": "a", "label": label, "body": "пример"}])
            self.assertEqual(neutral.profile.mode, "cold")

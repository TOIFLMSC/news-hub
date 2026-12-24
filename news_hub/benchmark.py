"""Desktop-only reproducible synthetic smoke test. No access to the live queue."""

import json
import sys
import time
from pathlib import Path

from .ranking import Cache, Encoder, Ranker
from .worker import predict

TRAIN = [
    "Инженеры ускорили вывод языковых моделей на видеокарте",
    "Выпущены открытые веса новой нейросети для программирования",
    "Обзор бесплатных инструментов для локального ИИ",
    "Первая ступень ракеты вернулась на стартовую площадку",
    "Орбитальный телескоп нашёл воду на далёкой планете",
    "Станция сфотографировала спутник Юпитера",
    "Рынок облигаций отреагировал на рост ключевой ставки",
    "Банк России опубликовал данные по инфляции",
    "Распродажа футболок с бесплатной доставкой",
    "Гороскоп на следующую неделю для стрельцов",
    "Вратарь подписал новый контракт с футбольным клубом",
    "Итоги чемпионата мира по хоккею",
    "Как испечь пирог с малиной к чаю",
    "Рецепт домашнего хлеба и сырников",
    "Промокод на скидку в магазине одежды",
    "Певица представила новый клип и тур по стадионам",
]
TEST = [
    "Астрономы обнаружили новую экзопланету у красного карлика",
    "Алгоритм сжатия больших трансформеров уменьшил потребление VRAM",
    "Регулятор повысил стоимость заимствований до 15 процентов",
    "Новый компилятор ускоряет обучение LLM на GPU",
    "Зонд передал первые снимки поверхности Марса",
    "Свежие данные о росте потребительских цен за декабрь",
    "На орбиту успешно вывели три исследовательских аппарата",
    "Обзор open source систем генерации кода без облака",
    "Только сегодня куртки за полцены по купону",
    "Прогноз астрологов для близнецов и дев на пятницу",
    "Сборная забила решающий гол в дополнительное время",
    "Объявлено расписание концертов популярной группы",
    "Быстрый ужин с овощами и курицей на сковороде",
    "Открылась продажа билетов на музыкальный фестиваль",
    "Полузащитник перешёл в команду из столицы",
    "Смешайте муку с яйцами и молоком и обжарьте блины",
]
STORIES = [
    "В Казани открыли новый мост через реку Казанку для пешеходов",
    "Для пешеходов в Казани открыли новый мост через реку Казанку",
    "В Казани закрыли старый мост на капитальный ремонт",
    "Центральный банк повысил ставку до 15 процентов на заседании совета",
    "Центральный банк на заседании совета повысил ставку до 15 процентов",
    "Центральный банк повысил ставку до 17 процентов на заседании совета",
]


def sample(i, t):
    return {"key": f"{i:064x}", "body": t, "author": str(i), "published": 1000 + i, "lease": str(i)}


def run(name, device):
    import numpy as np
    import torch

    torch.set_num_threads(6)
    start = time.perf_counter()
    enc = Encoder(Path(".local/models"), name, device)
    load = time.perf_counter() - start
    train = [dict(sample(i, t), label="like" if i < 8 else "dislike") for i, t in enumerate(TRAIN)]
    items = [sample(100 + i, t) for i, t in enumerate(TEST + STORIES)]
    cache = Cache(":memory:")
    rank = Ranker(enc, cache, train)
    start = time.perf_counter()
    results = list(rank.predict(items))
    seconds = time.perf_counter() - start
    text = [" ".join([t] * 6) for t in TEST]
    trials = []
    for _ in range(3):
        start = time.perf_counter()
        v = enc.encode(text)
        assert np.allclose(np.linalg.norm(v, axis=1), 1, atol=0.001)
        trials.append(time.perf_counter() - start)
    events = [r["event"] for r in results[16:]]

    def metrics(out):
        flags = [x["score"] >= 0.5 for x in out[:16]]
        return {"tp": sum(flags[:8]), "fp": sum(flags[8:]), "miss": 8 - sum(flags[:8])}

    print(
        json.dumps(
            {
                "model": name,
                "device": device,
                "load": round(load, 3),
                "rank22": round(seconds, 3),
                "chars": sum(map(len, text)),
                "seconds": [round(x, 3) for x in trials],
                "posts_sec": round(16 / np.median(trials), 2),
                "vram_mib": round(torch.cuda.max_memory_allocated() / 2**20)
                if device == "cuda"
                else 0,
                "lexical": metrics(list(predict({"items": items, "examples": train}))),
                "head": metrics(results),
                "event_pairs": sum(events[i] == events[i + 1] for i in (0, 3)),
                "false_pairs": sum(
                    events[i] == events[j]
                    for i in range(6)
                    for j in range(i + 1, 6)
                    if (i, j) not in [(0, 1), (3, 4)]
                ),
                "scores": [round(r["score"], 3) for r in results[:16]],
            }
        )
    )
    cache.db.close()


if __name__ == "__main__":
    run(*sys.argv[1:])

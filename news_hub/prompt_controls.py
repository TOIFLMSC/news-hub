"""Independent synthetic checks. The image cases test reading, not real photography."""

import hashlib
import io
import json
import textwrap
from collections import Counter
from functools import lru_cache

from . import pilot, topic_prompt, vision

CASES = (
    (
        "politics",
        "В ответ на давление островное государство угрожает перекрыть пролив. Экспортёры могут потерять миллиарды.",
        "Government threatens to close a strait after a political dispute",
    ),
    (
        "economy",
        "После угрозы перекрытия пролива ставки фрахта выросли вдвое. Сравниваем расходы перевозчиков.",
        "Shipping rates double after a threat to close the strait",
    ),
    (
        "military",
        "Корабли двух стран начали разминирование морского коридора. Один тральщик прикрывает группу водолазов.",
        "Navy divers clear underwater mines",
    ),
    (
        "politics",
        "Делегации согласовали снятие санкций на экспорт газа в обмен на допуск наблюдателей.",
        "Diplomats agree to lift gas sanctions for access by observers",
    ),
    (
        "economy",
        "Стоимость газа на бирже опустилась на 8%. Участники связывают падение с ожиданиями отмены санкций.",
        "Gas prices fall by eight percent on sanctions news",
    ),
    (
        "military",
        "На аэродром доставили запасные части для боевых самолётов. Две эскадрильи вернутся к дежурству.",
        "Air force receives spare parts for jets",
    ),
    (
        "tech",
        "Инженеры представили новый чип для накопителя. Два слоя керамики снижают риск перегрева.",
        "New storage chip uses ceramic layers to reduce overheating",
    ),
    (
        "it",
        "Разработчики представили драйвер для нового чипа накопителя. Исправлена ошибка очереди записи.",
        "New storage chip driver fixes a software error",
    ),
    (
        "ai",
        "Разработчики представили модель распознавания речи для нового чипа. Она различает пять собеседников.",
        "Speech model for a new chip recognizes five speakers",
    ),
    (
        "science",
        "Астрономы измерили массу далёкой звезды по движению её спутника.",
        "Astronomers weigh a star using its moon",
    ),
    (
        "health",
        "Врачи сравнили две схемы лечения мигрени и частоту приступов через полгода.",
        "Doctors compare migraine therapies",
    ),
    (
        "games",
        "Вышел трейлер экранизации игры. Представили актёра на роль главного героя.",
        "First trailer for a game adaptation",
    ),
    ("humor", "Кот взял выходной. От работы котом.", "My cat took a day off from being a cat"),
    (
        "society",
        "Волонтёры открыли пункт сбора вещей для семей, пострадавших от паводка.",
        "Volunteers collect clothes for flood victims",
    ),
    (
        "other",
        "Старинный рецепт приготовления сливового варенья без сахара.",
        "A recipe for plum jam",
    ),
    (
        "politics",
        "На переговорах правительство увязало открытие порта с выводом иностранных советников.",
        "Government sets conditions to reopen a port",
    ),
    (
        "economy",
        "Грузооборот порта вырос на 12%. Растут доходы операторов терминалов.",
        "Port revenue rises by twelve percent",
    ),
    (
        "military",
        "Бригада получила новую систему наведения для артиллерийских расчётов.",
        "Artillery crews receive new targeting equipment",
    ),
    (
        "tech",
        "Инженеры представили чип для модели распознавания речи. Снизили нагрев процессора.",
        "New chip for speech models runs cooler",
    ),
    (
        "it",
        "Обновление системы управления базами данных исправляет потерю соединения при смене пароля.",
        "Database patch fixes connection errors",
    ),
    (
        "ai",
        "Авторы генератора изображений выпустили новую модель и сравнили качество передачи надписей.",
        "Image generation model draws better letters",
    ),
    (
        "science",
        "Исследователи обнаружили следы водяного пара в атмосфере экзопланеты.",
        "Scientists find water vapour on an exoplanet",
    ),
    (
        "health",
        "В клинике начали применять новый протокол реабилитации после перелома.",
        "Clinic tests a recovery plan after a fracture",
    ),
    (
        "games",
        "В новом сезоне сериала вернётся персонаж, исчезнувший в финале первого сезона.",
        "Lead character returns in the next season",
    ),
    (
        "humor",
        "На вопрос, почему я опоздал, ответил, что шёл вовремя, но в другую сторону.",
        "I arrived late because I left on time in the wrong direction",
    ),
    (
        "society",
        "Жители района организовали дежурства у переправы после разрушения пешеходного моста.",
        "Residents help families cross a broken bridge",
    ),
    (
        "other",
        "Коллекция старинных узоров для вышивки на льне.",
        "Traditional patterns for linen embroidery",
    ),
)


# Only these independently authored pairs have the same action and subject on
# both sides. The indices bind the text and the corresponding image together.
BOUNDARIES = (
    ("угроза", "пролив", 0, 1),
    ("перекрытие", "пролив", 0, 1),
    ("санкции", "газ", 3, 4),
    ("выпуск", "чип", 6, 7),
    ("выпуск", "модель ИИ", 8, 18),
)


def boundary(rule):
    before, after, action, subject = rule
    for verb, noun, a, b in BOUNDARIES:
        if (action, subject) != (verb, noun):
            continue
        for target, counter in ((a, b), (b, a)):
            if (CASES[target][0], CASES[counter][0]) == (after, before):
                return target, counter
    return None


def card(fact):
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (768, 320), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=34)
    draw.multiline_text((36, 48), textwrap.fill(fact, 32), font=font, fill="black", spacing=10)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


@lru_cache(maxsize=1)
def controls():
    counts = Counter(label for label, _, _ in CASES)
    if set(counts) != set(pilot.TOPICS) or min(counts.values()) < 2:
        raise ValueError("incomplete control set")
    pairs = {}
    manifest = []
    for index, (label, text, fact) in enumerate(CASES):
        if not text.strip() or not fact.strip():
            raise ValueError("empty control")
        image = card(fact)
        caption = "Что произошло?"
        pairs["sol", index] = (label, vision.Post(text))
        pairs["luna", index] = (label, vision.Post(caption, photos=(image,)))
        manifest.append((label, text, caption, hashlib.sha256(image).hexdigest()))
    for action, subject, first, second in BOUNDARIES:
        for index in (first, second):
            if not {action, subject} <= set(topic_prompt.features(CASES[index][1])):
                raise ValueError("invalid control boundary")
    return pilot.token(json.dumps([manifest, BOUNDARIES], ensure_ascii=False)), pairs

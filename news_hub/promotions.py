"""High precision text cues for channel promotions, shared by ingestion and ranking."""

import re

DISCLOSURE = re.compile(
    r"(?:\berid\s*[:=]\s*[a-z0-9_-]{5,}|(?:^|\n)\s*#реклама\b|"
    r"(?:^|\n)\s*реклама[.:\s,–—-]+(?:ооо|ип|ао|пао|инн|рекламодатель)\b)"
)
OFFER = re.compile(r"\b(?:промокод\w*|купон\w*)\b")
SALE = re.compile(r"\b(?:скидк\w*|бонус\w*|закаж\w*|покупк\w*|оформляй\w*)\b")
PITCH = re.compile(
    r"\b(?:подпишись|подпишитесь|подписаться|подписывайтесь|подписывайся|"
    r"переходите|переходи|забирайте|вступайте|присоединяйтесь|подписка здесь)\b"
)
CHANNEL = re.compile(r"\b(?:канал\w*|блог\w*|паблик\w*)\b|t\.me/|@[a-z][a-z0-9_]{4,}")
ENDORSE = re.compile(
    r"\b(?:рекомендую|советую|рекомендуем|советуем|читаю|подписан|подписана|"
    r"его автор|автор канала|стоит почитать|стоит читать|лучше читать|наш[её]л для вас|"
    r"наткнул\w*|успейте|успей|пока (?:он |это )?бесплатн\w*|по ссылке ниже)\b"
)
OWN = re.compile(
    r"\b(?:наш(?:ем|его|ему|им)?|мо(?:й|ём|ем|его|ему|им))\s+(?:телеграм[- ]?)?канал\w*\b"
)
BOILERPLATE = re.compile(r"^(?:[^\w\n]*)(?:подпишись|подпишитесь|подписывайтесь|подписывайся)\b")
WARNING = re.compile(r"\b(?:мошенник\w*|фишинг\w*|не подписывайтесь|навязчив\w* реклам\w*)\b")


def signals(text):
    """Return a certain match and whether nearest-neighbour matching is appropriate."""
    s = text.casefold().strip()
    if DISCLOSURE.search(s):
        return True, True
    if not s or WARNING.search(s):
        return False, False
    if OFFER.search(s) and SALE.search(s):
        return True, True
    paragraphs = [p.strip() for p in s.splitlines() if p.strip()]
    if len(paragraphs) > 1 and BOILERPLATE.match(paragraphs[-1]) and len(paragraphs[-1]) <= 85:
        main = "\n".join(paragraphs[:-1])
        if not (CHANNEL.search(main) and ENDORSE.search(main)):
            s = main
    if OWN.search(s):
        return False, False
    pitch = bool(PITCH.search(s))
    channel = bool(CHANNEL.search(s))
    endorsement = bool(ENDORSE.search(s))
    strong = channel and pitch and endorsement
    return strong, strong or (channel and (endorsement or pitch)) or (
        pitch and endorsement
    ) or bool(OFFER.search(s))


def classify(text, positive, negative):
    """A correction must beat the nearest counterexample. No score is a probability."""
    certain, candidate = signals(text)
    if negative >= 0.80 and negative > positive:
        return False
    if certain:
        return True
    return positive > negative + 0.08 and (positive >= 0.90 or (candidate and positive >= 0.52))

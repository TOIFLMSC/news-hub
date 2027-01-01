"""Owner-facing aggregate evidence. Never include post bodies, source IDs or hints."""

from datetime import UTC, datetime

from .experiment import DAY, WINDOWS

MODELS = {
    "A": "A",
    "b": "B",
    "b0": "B без недавних оценок и подачи",
    "recent": "B с недавними оценками",
    "channel": "Канал",
    "tfidf": "Слова",
    "neighbors": "Похожие посты",
    "a0": "Исходный профиль A₀",
}
LOSS = {
    "missing": "Нет своевременного прогноза",
    "ad": "Фильтр рекламы",
    "score": "Балл ниже порога",
    "copy": "Объединено с другой карточкой",
    "boundary": "Граница чтения прошла до подтверждённого просмотра",
}
EXCLUSIONS = {
    "cancelled": "Отмена",
    "mismatch": "Разные условия чтения",
    "unfinished": "Чтение не завершено",
    "unread": "Остались выбранные посты",
    "interval": "Не удалось подтвердить всё время",
    "pending": "Нет итогового ответа",
    "external": "Неизвестно время поиска",
}


def pct(value):
    return "нет данных" if value is None else f"{value:.1%}"


def duration(seconds):
    return f"{seconds // 60} мин {seconds % 60} с" if seconds >= 60 else f"{seconds} с"


def effort(db, plan, day):
    lines = []
    for label, start in (("Сегодня, UTC", day * DAY), ("За цикл", plan["opened"])):
        notes, changes, undo = db.execute(
            """SELECT count(*) FILTER(WHERE label!='remove'),
            count(*) FILTER(WHERE previous IS NOT NULL AND label!='remove'),
            count(*) FILTER(WHERE label='remove') FROM feed_actions
            WHERE mode NOT IN ('review','help') AND label NOT IN ('seen','exposed','unread')
            AND created>=?""",
            (max(plan["opened"], start) * 1000,),
        ).fetchone()
        answered, skips, helped, applied = db.execute(
            """SELECT
            count(*) FILTER(WHERE answered>=?1 AND answer IN ('yes','no')),
            count(*) FILTER(WHERE answered>=?1 AND answer='skip'),
            count(*) FILTER(WHERE answered>=?1 AND task='help' AND answer IN ('yes','no')),
            count(*) FILTER(WHERE task!='help' AND applied>=?1 AND reason IS NOT 'ad')
            FROM feed_questions WHERE cycle=?2""",
            (start, plan["cycle"]),
        ).fetchone()
        secs = dict(
            db.execute(
                """SELECT task,sum(seconds) FROM feed_effort WHERE cycle=? AND day>=?
            GROUP BY task""",
                (plan["cycle"], start // DAY),
            )
        )
        lines.append(f"{label} · оценок {notes}, из них изменений {changes}, отмен {undo}")
        lines.append(
            f"Ответов {answered}, из них в помощи {helped}, пропусков {skips}. Применено из сверки {applied}"
        )
        lines.append(
            f"Короткая сверка {duration(secs.get('check', 0))} · помощь {duration(secs.get('help', 0))} · "
            f"разбор окон {duration(secs.get('window', 0))} · полная сверка {duration(secs.get('full', 0))}"
        )
        if secs.get("unknown"):
            lines.append(f"Без разделения режима {duration(secs['unknown'])}")
    return lines


def windows(plan, study, now):
    lines = []
    if plan["started"] and plan["trial_after"] is None:
        start = plan["started"] // DAY
        for offset, hour in WINDOWS.items():
            ts = (start + offset) * DAY + hour * 3600
            if ts >= now:
                date = datetime.fromtimestamp(ts, UTC).strftime("%d.%m %H:%M")
                lines.append(
                    f"Следующее окно при продолжении проверки · {date} UTC, до 8 новых постов"
                )
                break
    n = study["windowCount"]
    if not n:
        return lines
    paired = study["pairCount"]
    lines.append(
        f"В окнах {n} публикаций, парных решений {paired}, из них возвратов к A {study['fallback']}"
    )
    for name, metric, key in (("A", "fullA", "A"), ("B", "windows", "b")):
        m = study[metric]
        lines.append(
            f"{name} · основных карточек {study['cards'][key]}, полезных сохранено "
            f"{m['hit']:g} из {m['useful']:g}, неизвестно {m['unknown']:g}. "
            f"Сквозная полнота {pct(m['low'])} – {pct(m['high'])}"
        )
    if study["skippedWindows"]:
        posts = study["skippedPosts"]
        lines.append(
            f"Без разбора · окон {study['skippedWindows']}, B сохранил {posts['hit']:g} из {posts['useful']:g} полезных постов. События и продолжения неизвестны."
        )
    gate = study["gate"]
    lines.append(
        f"Для допуска учитываются только подтверждённые окна из 8 постов. B сохранил {gate['hit']:g} из {gate['useful']:g} полезных."
    )
    events = study["events"]
    if events:
        lines.append(
            f"Полезных событий {events['total']}, из них важных или с продолжением {events['important']}. "
            f"Сохранил A {events['A']}, B {events['b']}"
        )
    elif not study["skippedWindows"]:
        lines.append("Оценка событий появится после подтверждения связей в окнах.")
    if study["lossReasons"]:
        lines.append("Причины потери полезных постов в B")
        lines.extend(f"{LOSS[k]} · {v}" for k, v in study["lossReasons"].items())
    if study["uncertainLoss"]:
        lines.append(
            "Есть посты, которые выбрал только A и для которых неизвестна полезность. Пилот пока закрыт."
        )
    return lines


def observation(study):
    lines = []
    cuts = study["sensitivity"]
    if cuts:
        lines.append(
            f"Первая неделя · ответов {cuts[0]['count']}, из них возвратов B к A {cuts[0]['fallback']}. "
            "Одинаковые посты и веса выборки, до объединения копий. Рабочий порог не меняется."
        )
        for row in cuts:
            mark = " (текущий)" if row["current"] else ""
            value = str(row["threshold"]).replace(".", ",")
            if len(value) == 3:
                value += "0"
            lines.append(f"Порог {value}{mark}")
            for key in ("A", "b"):
                x = row[key]
                lines.append(
                    f"{key.upper()} · с учётом весов отобрано {x['selected']:g} из {x['reviewed']:g}. "
                    f"Точность {pct(x['precision'])}, полнота {pct(x['recall'])} "
                    f"({x['hit']:g} из {x['useful']:g} полезных)"
                )
    return lines


def comparisons(study):
    lines = []
    if study["checkedCount"]:
        lines.append(
            "Проверочная часть коротких сверок. Вес ответа равен размеру группы, делённому на число вопросов в ней."
        )
        for key, label in MODELS.items():
            x = study["validation"][key]
            if x["reviewed"]:
                lines.append(
                    f"{label} · полезных отобрано {x['hit']:g} из {x['useful']:g}, "
                    f"всего отобрано {x['selected']:g} из {x['reviewed']:g}. "
                    f"Точность {pct(x['precision'])}, полнота {pct(x['recall'])}"
                )
                if "reference" in x:
                    a = x["reference"]
                    lines.append(
                        f"A на тех же примерах · точность {pct(a['precision'])}, полнота {pct(a['recall'])}"
                    )
    return lines


def cost(stats):
    lines = []
    if stats["partial"]:
        lines.append(f"В незаконченной тройке {stats['partial']} из 3 порций.")
    if stats["count"]:
        lines.append(
            f"Полная экономия B относительно A {pct(stats['vsA'])}. Суммарное время в зачётных тройках"
        )
        for k, m in stats["seconds"].items():
            lines.append(
                f"{'Все' if k == 'all' else k} · чтение {duration(m['seconds'])}, "
                f"обучение {duration(m['support'])}, дочитывание {duration(m['catchup'])}, "
                f"вне Hub {duration(m['external'])}"
            )
    if stats["excluded"]:
        lines.append("Исключённые тройки по основной причине")
        lines.extend(f"{EXCLUSIONS[k]} · {v}" for k, v in stats["reasons"].items())
    return lines


def reliability(db, plan):
    total, scored, paired, eligible, elapsed, empty = db.execute(
        """
        SELECT count(*), count(f.created),count(f.details),
            count(*) FILTER(WHERE json_extract(f.details,'$.eligible')=1),
            avg(f.created-a.arrived) FILTER(WHERE f.created>=a.arrived),
            count(*) FILTER(WHERE d.score=0.5 AND json_extract(f.details,'$.contextMissing')=1)
        FROM feed_arrivals a LEFT JOIN feed_first f USING(source,mid,revision)
        LEFT JOIN audit d USING(source,mid,revision)
        WHERE a.arrived>=?""",
        (plan["opened"],),
    ).fetchone()
    if not total:
        return []
    lines = [
        f"Зарегистрировано {total}, первых расчётов {scored}, без расчёта {total - scored}",
        f"Парных прогнозов {paired}, из них самостоятельных решений B {eligible}",
        f"Оценок A ровно 0,50 без готового контекста в парных расчётах {empty}",
    ]
    if elapsed is not None:
        lines.append(f"От поступления до первого расчёта в среднем {duration(round(elapsed))}")
    return lines


def sections(db, plan, study, stats, now):
    arrivals = reliability(db, plan)
    if study["unpaired"]:
        arrivals.append(f"Без своевременной пары прогнозов {study['unpaired']} в сверках")
    groups = [
        ("Полные окна и потери", windows(plan, study, now)),
        ("Пороги за неделю наблюдения", observation(study)),
        ("Модели на проверочной выборке", comparisons(study)),
        ("Время и исключённые замеры", cost(stats)),
        ("Поступления и прогнозы", arrivals),
        ("Обучение и сверка", effort(db, plan, now // DAY)),
    ]
    return [{"title": title, "lines": lines} for title, lines in groups if lines]

"""Адресный ответ чата из календаря группы, без вызова модели."""
import re
from datetime import date, datetime, timedelta

from kapibara.core.utils import TZ
from kapibara.features.lectures import day as lecture_day
from kapibara.features.lectures.picker import subject_mentioned
from kapibara.features.schedule import parser
from kapibara.features.schedule.events import timed_event_summaries
from kapibara.features.schedule.format import DAY_NAMES, MONTHS_GEN, _split_kind

_KIND_NAMES = {
    "экз": "экзамен", "э": "экзамен", "экзамен": "экзамен",
    "зачет": "зачёт", "зач": "зачёт", "зд": "зачёт с оценкой",
    "консультаци": "консультация",
}
_ASSESSMENT = re.compile(
    r"\b(?:(?P<graded_credit>зач[её]т[а-яё]*\s+с\s+оценкой)"
    r"|(?P<kind>экзамен|зач[её]т|консультаци)[а-яё]*)\b", re.I,
)
_ASK = re.compile(r"\b(когда|где|во сколько|каки[ейх]|как(?:ой|ая|ое)|буд[еуы][тм]|покажи|расписани[ея]|ближайш[а-яё]*)\b", re.I)
_SCHEDULE = re.compile(r"\b(пар[аыуе]|расписани[ея]|заняти[еяй]|урок[иаов]*|перв[а-яё]+\s+пар[аые])\b", re.I)
_FOLLOWUP = re.compile(
    r"^\s*(?:а\s+)?(?:где|во сколько|когда|как[а-яё]*)\s*(?:(?:там|это|у нас|"
    r"перв[а-яё]+|следующ[а-яё]+|аудитори[яию]|кабинет|корпус)\s*)*[?.!]*$", re.I,
)
_MONTH = re.compile(r"\b(\d{1,2})\s+(" + "|".join(MONTHS_GEN) + r")(?:\s+(\d{4}))?\b", re.I)
_NUM = re.compile(r"(?<![\d.])(\d{1,2})[./](\d{1,2})(?:[./](\d{4}|\d{2}))?(?![\d.])")
_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_WEEK = re.compile(r"\b(понедельник|вторник|среду|среда|четверг|пятницу|пятница|субботу|суббота|воскресенье)\b", re.I)
_DAY_INDEX = {s.lower(): i for i, s in enumerate(DAY_NAMES)} | {"среду": 2, "пятницу": 4, "субботу": 5}
_RELATIVE = {"вчера": -1, "сегодня": 0, "завтра": 1, "послезавтра": 2}
_RELATIVE_DATE = re.compile(r"\b(вчера|сегодня|завтра|послезавтра)\b", re.I)
_FIRST = re.compile(r"\b(перв[а-яё]+|ближайш[а-яё]+|следующ[а-яё]+)\b", re.I)
_PURE_SCHEDULE = re.compile(r"\b(?:расписани[ея]|пар[аыеу]|когда|во сколько|где|аудитори[яию])\b", re.I)
_OUTSIDE_LOOKUP = re.compile(
    r"\b(?:подготов[а-яё]*|объясни|сдать|на экзамене буд[а-яё]*|вопросы|билет[а-яё]*|дедлайн[а-яё]*"
    r"|формат|как\s+(?:(?:будет|обычно)\s+)?(?:проход[а-яё]*|устроен[а-яё]*))\b", re.I,
)
_WEEK_RANGE = re.compile(r"\b(?:на\s+)?(?:(этой|следующей|прошлой|текущей)\s+)?недел[еюи]\b", re.I)
_NUM_RANGE = re.compile(
    r"\bс\s+(\d{1,2})\s+по\s+(\d{1,2})\s+(" + "|".join(MONTHS_GEN) + r")(?:\s+(\d{4}))?\b", re.I,
)
_ANY_RANGE = re.compile(r"\bс\s+(.+?)\s+по\s+(.+?)[?!.]?$", re.I)
_AFTER_DATE = re.compile(r"\bпосле\s+(?=\d)", re.I)


def _date_parts(text: str, now: datetime) -> date | None:
    iso = _ISO.search(text)
    if iso:
        return date.fromisoformat(iso[0])
    month_text, numeric = _MONTH.search(text), _NUM.search(text)
    if month_text or numeric:
        if month_text:
            day, month, year = month_text.groups()
            m = MONTHS_GEN.index(month.lower()) + 1
        else:
            assert numeric is not None
            day, month, year = numeric.groups()
            m = int(month)
        y = int(year) if year else now.year
        if year and len(year) == 2:
            y += 2000
        if not year and now.month == 12 and m == 1:
            y += 1
        return date(y, m, int(day))
    if relative := _RELATIVE_DATE.search(text):
        shift = _RELATIVE[relative[0].lower()]
        if shift > 0 and lecture_day.is_night(now) and "после сна" in text.lower():
            shift -= 1
        return now.date() + timedelta(days=shift)
    weekday = _WEEK.search(text)
    if weekday:
        delta = (_DAY_INDEX[weekday[0].lower()] - now.weekday()) % 7
        return now.date() + timedelta(days=delta)
    return None


def _period(text: str, now: datetime) -> tuple[date, date] | None:
    if after := _AFTER_DATE.search(text):
        anchor = _date_parts(text[after.end():], now)
        if anchor is not None:
            return anchor + timedelta(days=1), anchor + timedelta(days=90)
    if short := _NUM_RANGE.search(text):
        left, right, month, year = short.groups()
        tail = f"{month} {year}" if year else month
        start = _date_parts(f"{left} {tail}", now)
        end = _date_parts(f"{right} {tail}", now)
        assert start is not None and end is not None
        return start, end
    if pair := _ANY_RANGE.search(text):
        start, end = (_date_parts(p, now) for p in pair.groups())
        if start is not None and end is not None:
            return start, end
    if week := _WEEK_RANGE.search(text):
        shift = {"следующей": 7, "прошлой": -7}.get((week[1] or "").lower(), 0)
        start = now.date() - timedelta(days=now.weekday()) + timedelta(days=shift)
        return start, start + timedelta(days=6)
    if target := _date_parts(text, now):
        return target, target
    return None


def _is_schedule(text: str) -> bool:
    if _OUTSIDE_LOOKUP.search(text):
        return False
    if _ASSESSMENT.search(text):
        return bool(_ASK.search(text) or _MONTH.search(text) or _NUM.search(text) or _ISO.search(text) or _FIRST.search(text))
    return bool(_SCHEDULE.search(text) and (_PURE_SCHEDULE.search(text) or _RELATIVE_DATE.search(text))
                and not lecture_day.asks_about_lecture(text))


def _event_name(summary: str) -> tuple[str, str]:
    # До мержа #430 старый общий парсер не знает короткие маркеры выгрузки МИРЭА.
    title, kind, _ = _split_kind(summary)
    if not kind:
        prefix, _, rest = summary.strip().partition(" ")
        if rest and prefix.lower() in {"э", "зд"}:
            return rest.strip(), _KIND_NAMES[prefix.lower()]
    return title, kind


def _timed_events(raw: bytes, start: date, end: date) -> list[tuple[date, str, str, dict]]:
    # Вычислить только дни с событиями, затем использовать общий фильтр пользователя
    # (скрытые дисциплины, время и аудитории нормализуются тем же парсером).
    if end == start:
        days = {start}
    else:
        days = set()
        for event in parser.occurrences_between(raw, start, end + timedelta(days=1)):
            stamp = event.decoded("DTSTART", None)
            if isinstance(stamp, datetime):
                days.add(stamp.astimezone(TZ).date() if stamp.tzinfo else stamp.date())
    rows = []
    for day in sorted(d for d in days if start <= d <= end):
        for event in parser.parse_events_for_date(raw, day):
            if event["time_start"] is None:
                continue
            title, kind = _event_name(event["summary"])
            rows.append((day, title, kind, event))
    return rows


async def answer(user_id: int, history: list[dict], subject: str, now: datetime | None = None) -> str | None:
    last = history[-1]["content"]
    text = last
    if not _is_schedule(last):
        if not _FOLLOWUP.match(last):
            return None
        # Уточнение привязано к непосредственно предыдущему вопросу о расписании,
        # а не к случайной старой лекции или дедлайну из того же разговора.
        for m in reversed(history[:-1]):
            if m["role"] != "user":
                continue
            q = m["content"].split("\n\n=== Файл", 1)[0].strip()
            if _FOLLOWUP.match(q):
                continue
            if _is_schedule(q):
                text = q
            break
        if text == last:
            return None
    now = now or datetime.now(TZ)
    try:
        period = _period(text, now)
    except ValueError:
        return "Не получилось разобрать дату. Напиши её в формате ДД.ММ.ГГГГ."
    kinds = {
        _KIND_NAMES["зд"] if match["graded_credit"] else _KIND_NAMES[match["kind"].lower().replace("ё", "е")]
        for match in _ASSESSMENT.finditer(text)
    }
    if not period and not kinds and not _FIRST.search(text):
        return "На какую дату или неделю показать расписание?"
    start, end = period or (now.date(), now.date() + timedelta(days=90 if kinds else 7))
    if end < start or (end - start).days > 90:
        return "Проверь порядок дат и укажи период не больше 90 дней."
    try:
        raw = await parser.raw_for_user(user_id)
    except parser.FETCH_ERRORS:
        return "Не удалось загрузить расписание группы. Попробуй позже."
    rows = _timed_events(raw, start, end)
    # Дисциплина может быть известна группе, но отсутствовать в выбранный день.
    # Ищем имя по всему календарю, выдаём только события из запрошенного периода.
    names = list(dict.fromkeys(
        _event_name(summary)[0]
        for summary in timed_event_summaries(raw)
        if summary
    ))
    if subject and subject not in names:
        names.append(subject)
    explicit = subject_mentioned(text, names)
    # Без названия предмета «Какие пары в четверг?» спрашивает про всю группу,
    # даже если в чате выбрана дисциплина для разбора лекций.
    selected = explicit or (subject if kinds else "")
    if selected:
        normalized = selected.casefold().replace("ё", "е")
        rows = [r for r in rows if r[1].casefold().replace("ё", "е") == normalized]
    if kinds:
        rows = [r for r in rows if any(r[2].startswith(k) for k in kinds)]
    if not period:
        rows = [r for r in rows if (r[3]["time_end"] or r[3]["time_start"]) >= now]
    if not rows:
        date_note = (f" на {start:%d.%m.%Y}" if start == end else
                     f" с {start:%d.%m.%Y} по {end:%d.%m.%Y}")
        look = f" ({selected})" if selected else ""
        return (f"В расписании группы{date_note} нет событий этого типа{look}." if kinds
                else f"По расписанию группы{date_note} пар нет{look}.")
    # «Следующей» внутри периода определяет неделю, а не количество событий.
    if _FIRST.search(_WEEK_RANGE.sub("", text)) or (
        last != text and _FIRST.search(last)
    ):
        rows = rows[:1]
    result = []
    for day, title, event_kind, event in rows[:12]:
        label = f"{event_kind.capitalize()}: {title}" if event_kind else title
        line = f"{day:%d.%m.%Y}, {event['time']} МСК — {label}"
        if event["location"]:
            line += f", {event['location']}"
        if event["teacher"]:
            line += f" · {event['teacher']}"
        result.append(line)
    if len(rows) > 12:
        result.append(f"Показаны первые 12 из {len(rows)} событий.")
    return "По расписанию группы:\n" + "\n".join(f"• {line}" for line in result)

"""
Парсер СДО (Moodle) поверх переиспользуемой сессионной куки.

Вместо автоматизации логина+2FA (которую по факту невозможно сделать
надёжно без ручного вмешательства — см. PLAN.md, Фаза 4) используется
кука MoodleSession, полученная один раз обычным входом в браузере
(с галочкой "запомнить меня"). Скрипт просто переиспользует эту куку
в запросах. Когда она протухнет, Moodle редиректит на страницу логина
вместо нужной страницы — это ловится явно и превращается в понятное
уведомление старосте, а не в молчаливый сбой или мусорные данные.

Источник данных — стандартная страница Moodle "Календарь: Предстоящие
события" (/calendar/view.php?view=upcoming). Она отдаёt события с
data-атрибутами (data-event-id, data-event-title, data-course-id,
data-event-component, data-event-eventtype) — парсится надёжно, без
регулярок по русским названиям месяцев.

Фильтруем только сроки сдачи (DEADLINE_EVENTS): задания (mod_assign,
due), закрытие тестов (mod_quiz, close) и похожие. Остальные типы событий
Moodle (закрытие опросов mod_feedback, обычные события курса и т.д.)
пропускаем — они не дедлайны в смысле, который нужен боту.

Основной источник теперь — календарь по месяцам (AJAX
core_calendar_get_calendar_monthly_view, CALENDAR_MONTHS вперёд):
владелец заметил, что дедлайнов «маловато». «Предстоящие события» в
Moodle по умолчанию — только 21 день вперёд и не больше 10 событий, а
закрытия тестов туда ещё и не попадали в фильтр. Страница «Предстоящие»
осталась запасным путём, если AJAX на сервере СДО недоступен.
"""

import html as html_lib
import re
import logging
from calendar import monthrange
from datetime import datetime
from urllib.parse import parse_qs, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from kapibara.features.sdo import net as sdo_net
from kapibara.features.sdo.courses import (  # noqa: F401 — их брали отсюда
    KEEP_COURSES, SEMESTER_WINDOW, course_of, current_semester_tag, is_old_semester, not_this_semester, off_schedule,
)
from kapibara.features.sdo.net import SdoSessionExpired, get_checked  # noqa: F401 — их брали отсюда
from kapibara.core.config import SDO_SESSION_COOKIE, SDO_BASE_URL, TIMEZONE

logger = logging.getLogger(__name__)

from kapibara.core.errors import NETWORK, aside  # noqa: E402
TZ = ZoneInfo(TIMEZONE)

UPCOMING_URL = f"{SDO_BASE_URL}/calendar/view.php?view=upcoming"
CALENDAR_MONTHS = 5  # текущий месяц и четыре вперёд — до конца семестра
GONE_AFTER = 2       # столько синков подряд задания нет в календаре — убираем у себя

# (компонент, тип события) — сроки, которые бот считает дедлайнами
DEADLINE_EVENTS = {
    ("mod_assign", "due"),              # задание: срок сдачи
    ("mod_quiz", "close"),              # тест закрывается
    ("mod_lesson", "deadline"),         # лекция-урок: крайний срок
    ("mod_workshop", "submissionend"),  # семинар: конец приёма работ
    ("mod_forum", "due"),               # форум с оценкой: срок
}


def deadline_activity(value: str) -> dict | None:
    """Каноническая ссылка и тип активности по ссылке из календаря СДО."""
    base = SDO_BASE_URL.rstrip("/")
    origin = urlsplit(base)
    try:
        candidate = urlsplit(urljoin(base + "/", value))
        if (candidate.scheme, candidate.netloc) != (origin.scheme, origin.netloc):
            return None
        match = re.fullmatch(re.escape(origin.path) + r"/mod/([a-z][a-z0-9_]*)/view\.php", candidate.path)
        ids = parse_qs(candidate.query).get("id", [])
        if not match or len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]*", ids[0]):
            return None
        cmid = int(ids[0])
    except ValueError:
        return None
    module = match.group(1)
    return {"module": module, "cmid": cmid, "url": f"{base}/mod/{module}/view.php?id={cmid}"}


IDLE_TIMEOUT: int | None = None     # сек: сколько сессия живёт без запросов (для /status)


async def _time_remaining(client: httpx.AsyncClient, html: str) -> int | None:
    """core_session_time_remaining сразу после запроса — это и есть срок жизни
    сессии без обращений (у МИРЭА меньше 6 ч; точное число — в /status)."""
    m = re.search(r'"sesskey":"([^"]+)"', html or "")
    if not m:
        return None
    method = "core_session_time_remaining"
    try:
        r = await client.post(f"{SDO_BASE_URL}/lib/ajax/service.php?sesskey={m.group(1)}&info={method}",
                              json=[{"index": 0, "methodname": method, "args": {}}])
        data = r.json()[0]
        return None if data.get("error") else int(data["data"]["timeremaining"])
    except (*NETWORK, ValueError, KeyError, IndexError, TypeError) as e:      # сеть или чужой ответ вместо JSON Moodle
        logger.info(f"СДО: срок сессии не узнал ({e})")
        return None


async def keepalive(peek=None) -> bool | None:
    """Лёгкий запрос в СДО, чтобы сессия Moodle не истекла без обращений
    (сколько она живёт без них — не знаем; синк раз в 6 ч её не спас).
    True — сессия жива. peek(client, html) — заодно заглянуть в календарь
    той же сессией (quiz_alerts.peek: не открыли ли тест), его сбой сессию
    живой не делает мёртвой. None — СДО не ответил: про куку ничего не
    знаем (16.10: /status писал «возможно, кука протухла», а СДО просто не
    открывался с сервера)."""
    if not SDO_SESSION_COOKIE:
        return False
    global IDLE_TIMEOUT
    try:
        async with sdo_net.client(SDO_SESSION_COOKIE) as client:
            resp = await get_checked(client, f"{SDO_BASE_URL}/my/")
            IDLE_TIMEOUT = await _time_remaining(client, resp.text) or IDLE_TIMEOUT
            if peek:
                with aside(logger, "СДО keepalive: peek", level=logging.INFO):
                    await peek(client, resp.text)
        return True
    except SdoSessionExpired as e:
        logger.info(f"СДО keepalive: {e}")
        return False
    except NETWORK as e:
        logger.info(f"СДО keepalive: СДО не ответил: {type(e).__name__}: {e}")
        return None


async def home_cookie() -> tuple[str, int | None]:
    """Кука, которой бот ходит в СДО за свою группу: общая с сервера
    (SDO_SESSION_COOKIE), пока она жива; протухла — живой вход приложения
    старосты или того, кто делится дедлайнами (accounts.backup_login).
    → (кука или "", user_id входа; None — это общая кука)."""
    from kapibara.features.sdo import accounts
    from database import get_setting
    env = SDO_SESSION_COOKIE
    if env and (await get_setting(accounts.SHARED_DEAD) or "") != accounts._fingerprint(env):
        return env, None
    if backup := await accounts.backup_login():
        return backup[1], backup[0]
    return env, None


async def fetch_upcoming_html(cookie: str | None = None) -> str:
    cookie = cookie or SDO_SESSION_COOKIE
    if not cookie:
        raise SdoSessionExpired("SDO_SESSION_COOKIE не задана")

    async with sdo_net.client(cookie) as client:
        resp = await get_checked(client, UPCOMING_URL)
        resp.raise_for_status()
        html = resp.text

        # Если кука протухла, Moodle молча редиректит на страницу логина —
        # никакой HTTP-ошибки не будет, страница просто не та, что мы просили.
        if "usermenu" not in html or str(resp.url).rstrip("/").endswith("/login/index.php"):
            raise SdoSessionExpired(
                f"Похоже, сессия СДО протухла (итоговый URL: {resp.url})"
            )

        return html


def parse_deadlines(html: str) -> list[dict]:
    """Возвращает список {external_id, subject, course, due_date, due_time, url}."""
    soup = BeautifulSoup(html, "html.parser")
    results = []

    for event_div in soup.select('div[data-type="event"]'):
        component  = event_div.get("data-event-component", "")
        event_type = event_div.get("data-event-eventtype", "")
        if (component, event_type) not in DEADLINE_EVENTS:
            continue

        event_id = event_div.get("data-event-id", "")
        title    = str(event_div.get("data-event-title", "Без названия")).strip()

        # Таймстамп события — из ссылки "Когда" (calendar/view.php?...&time=UNIX)
        when_link = event_div.select_one('a[href*="time="]')
        due_date = due_time = None
        if when_link:
            m = re.search(r"time=(\d+)", str(when_link["href"]))
            if m:
                dt = datetime.fromtimestamp(int(m.group(1)), tz=TZ)
                due_date = dt.date().isoformat()
                due_time = dt.strftime("%H:%M")

        # Название курса — ссылка на course/view.php внутри блока описания
        course_link = event_div.select_one('a[href*="course/view.php"]')
        course_name = course_link.get_text(strip=True) if course_link else ""

        # Прямая ссылка на элемент курса (mod/assign/view.php)
        item_link = event_div.select_one('a.card-link')
        item_url  = item_link["href"] if item_link else ""

        if not due_date:
            # Без даты это событие нам не нужно — не сможем ни отсортировать,
            # ни напомнить вовремя.
            continue

        results.append({
            "title":       title,
            "course":      course_name,
            "external_id": f"sdo:{event_id}",
            "subject":     f"{title} ({course_name})" if course_name else title,
            "description": item_url,
            "due_date":    due_date,
            "due_time":    due_time,
        })

    return results


# Метка семестра в названии курса СДО: «Архитектура_Экзамен [I.26-27]» —
async def fetch_calendar_events(client: httpx.AsyncClient, months: int = CALENDAR_MONTHS) -> list[dict] | None:
    """Все события календаря за months месяцев начиная с текущего (JSON
    Moodle). None — AJAX недоступен, пусть работает запасной путь."""
    resp = await get_checked(client, f"{SDO_BASE_URL}/my/")
    resp.raise_for_status()
    m = re.search(r'"sesskey":"([^"]+)"', resp.text)
    if not m:
        return None
    return await calendar_months(client, m.group(1), months)


class _CalendarEvents(list[dict]):
    """События можно добавить и из части календаря. Для удаления нужно всё окно."""
    complete = False
    window_end: str | None = None


def _number(value: object) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 12 and value.isdecimal():
        return int(value)
    return None


def _day_number(day: dict, year: int, month: int) -> int | None:
    """У Moodle день содержит timestamp, mday, year и yday (нумерация с нуля)."""
    stamp = _number(day.get("timestamp"))
    if stamp is None:
        return None
    try:
        actual = datetime.fromtimestamp(stamp, tz=TZ).date()
    except (ValueError, OverflowError, OSError):
        return None
    if (actual.year, actual.month) != (year, month):
        return None
    for key, value in (("year", year), ("mon", month), ("mday", actual.day), ("yday", actual.timetuple().tm_yday - 1)):
        if key in day and _number(day[key]) != value:
            return None
    return actual.day


def _valid_event(event: dict) -> bool:
    # Не даём одной битой записи сорвать разбор остальных событий.
    start = _number(event.get("timestart"))
    course = event.get("course") or {}
    if not start or start < 0:
        return False
    try:
        datetime.fromtimestamp(start, tz=TZ)
    except (ValueError, OverflowError, OSError):
        return False
    return bool((_number(event.get("id")) or 0) > 0
                and isinstance(event.get("eventtype"), str) and event["eventtype"]
                and isinstance(event.get("component") or event.get("modulename") or "", str)
                and isinstance(event.get("name") or "", str) and isinstance(event.get("url") or "", str)
                and isinstance(course, dict) and isinstance(course.get("fullname") or "", str))


def _month_events(data: dict, year: int, month: int) -> _CalendarEvents:
    events = _CalendarEvents()
    complete = (data.get("initialeventsloaded", True) is True
                and _number(data.get("year", year)) == year and _number(data.get("month", month)) == month)
    dates = []
    weeks = data.get("weeks")
    if not isinstance(weeks, list):
        return events
    for week in weeks:
        days = week.get("days") if isinstance(week, dict) else None
        if not isinstance(days, list) or not days:
            complete = False
            continue
        if len(days) > 7:
            complete = False
        for day in days:
            if not isinstance(day, dict):
                complete = False
                continue
            if day.get("iscurrentmonth") is False and "events" not in day:
                continue
            dates.append(_day_number(day, year, month))
            batch = day.get("events")
            if not isinstance(batch, list):
                complete = False
                continue
            if day.get("hasevents", bool(batch)) != bool(batch):
                complete = False
            for event in batch:
                if not isinstance(event, dict) or not _valid_event(event):
                    complete = False
                    continue
                component = event.get("component") or event.get("modulename")
                if not event.get("name") or (not component and any(t == event["eventtype"] for _, t in DEADLINE_EVENTS)):
                    complete = False
                events.append(event)
    events.complete = complete and dates == list(range(1, monthrange(year, month)[1] + 1))
    return events


async def calendar_months(client: httpx.AsyncClient, sesskey: str, months: int = CALENDAR_MONTHS) -> list[dict] | None:
    """События календаря за months месяцев с текущего — по запросу на месяц.
    None — AJAX недоступен."""
    method = "core_calendar_get_calendar_monthly_view"
    today = datetime.now(TZ).date()
    year, month = today.year, today.month
    events = _CalendarEvents()
    events.complete = months == CALENDAR_MONTHS
    events.window_end = calendar_end(today)
    for _ in range(months):
        try:
            r = await client.post(
                f"{SDO_BASE_URL}/lib/ajax/service.php?sesskey={sesskey}&info={method}",
                json=[{"index": 0, "methodname": method, "args": {
                    "year": year, "month": month, "courseid": 1, "includenavigation": False, "mini": False}}],
            )
            r.raise_for_status()
            data = r.json()[0]
        except (*NETWORK, ValueError, KeyError, IndexError, TypeError) as e:
            # В URL ошибки HTTP может быть sesskey.
            logger.info("СДО: календарь по AJAX не ответил (%s) — беру «Предстоящие»", type(e).__name__)
            return None
        if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("data"), dict):
            logger.info("СДО: неполный ответ календаря по AJAX — беру «Предстоящие»")
            return None
        batch = _month_events(data["data"], year, month)
        events.complete = events.complete and batch.complete
        events.extend(batch)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return events


def quiz_opens(events: list[dict]) -> dict[int, str]:
    """Когда открываются тесты: {cmid: «ГГГГ-ММ-ДД ЧЧ:ММ»} из событий
    «… открывается» (mod_quiz, open) — для «Тест открылся» (quiz_alerts.py)."""
    from kapibara.features.deadlines.quiz_time import quiz_cmid
    out = {}
    for e in events:
        component = e.get("component") or (f"mod_{e['modulename']}" if e.get("modulename") else "")
        if (component, e.get("eventtype")) == ("mod_quiz", "open") and (c := quiz_cmid(e.get("url"))):
            out[c] = datetime.fromtimestamp(int(e.get("timestart") or 0), tz=TZ).strftime("%Y-%m-%d %H:%M")
    return out


def parse_calendar_events(events: list[dict]) -> list[dict]:
    """То же, что parse_deadlines, но из JSON календаря; прошедшие — мимо.
    У закрытия теста — opens: когда он открывается (нет события — None)."""
    from kapibara.features.deadlines.quiz_time import quiz_cmid
    today = datetime.now(TZ).date()
    opens = quiz_opens(events)
    results, seen = [], set()
    for e in events:
        component = e.get("component") or (f"mod_{e['modulename']}" if e.get("modulename") else "")
        if (component, e.get("eventtype")) not in DEADLINE_EVENTS or e.get("id") in seen:
            continue
        seen.add(e.get("id"))
        dt = datetime.fromtimestamp(int(e.get("timestart") or 0), tz=TZ)
        if dt.date() < today:
            continue
        # Moodle отдаёт названия уже экранированными для HTML (&amp;, &quot;)
        title = html_lib.unescape(e.get("name") or "Без названия").strip()
        course = html_lib.unescape((e.get("course") or {}).get("fullname") or "").strip()
        results.append({
            "title":       title,
            "course":      course,
            "external_id": f"sdo:{e['id']}",   # тот же id события, что и в «Предстоящих» — без дублей
            "subject":     f"{title} ({course})" if course else title,
            "description": e.get("url") or "",
            "due_date":    dt.date().isoformat(),
            "due_time":    dt.strftime("%H:%M"),
            "calendar":    True,               # источник времени открытия тестов
            "window_end": events.window_end if isinstance(events, _CalendarEvents) and events.complete else None,
        })
        if component == "mod_quiz":
            cm = quiz_cmid(e.get("url"))
            results[-1]["opens"] = opens.get(cm) if cm is not None else None
    results.sort(key=lambda d: (d["due_date"], d["due_time"]))
    return results


async def fetch_calendar_deadlines(cookie: str | None = None) -> list[dict] | None:
    async with sdo_net.client(cookie or SDO_SESSION_COOKIE) as client:
        events = await fetch_calendar_events(client)
    return None if events is None else parse_calendar_events(events)


async def fetch_deadline_items(cookie: str | None = None) -> list[dict]:
    """Дедлайны из календаря по месяцам, а если AJAX недоступен — со
    страницы «Предстоящие события» (ближайшие 21 день, до 10 событий)."""
    cookie = cookie or SDO_SESSION_COOKIE
    if not cookie:
        raise SdoSessionExpired("SDO_SESSION_COOKIE не задана")
    items = await fetch_calendar_deadlines(cookie)
    if items is None:
        items = parse_deadlines(await fetch_upcoming_html(cookie))
    return items


async def sync_deadlines() -> dict:
    """Тянет актуальные дедлайны из СДО и добавляет новые в базу бота.

    Возвращает {"added": int, "updated": int, "skipped": int, "expired": bool}.
    updated — уже известные задания, у которых в СДО поменялись срок или
    название (препод продлил/перенёс сдачу): раньше дедуп по external_id их
    просто пропускал, и бот до конца семестра показывал и напоминал старую
    дату.
    При протухшей куке НЕ бросает исключение наружу — возвращает
    expired=True, чтобы вызывающий код (scheduler/хендлер) сам решил,
    как об этом сообщить старосте, вместо падения джобы целиком.
    """
    from kapibara.core.locks import lock
    async with lock("sdo_sync"):        # синк по расписанию и внеочередной (peek теста) — не вместе
        return await _sync_deadlines()


async def _sync_deadlines() -> dict:
    cookie, via = await home_cookie()
    try:
        items = await fetch_deadline_items(cookie)
    except SdoSessionExpired as e:
        logger.warning(f"СДО sync: {e}")
        return {"added": 0, "updated": 0, "skipped": 0, "expired": True,
                "missing": not cookie, "via": via}
    except (*NETWORK, ValueError, KeyError) as e:
        logger.error(f"СДО sync: не удалось получить страницу: {type(e).__name__}: {e}")
        return {"added": 0, "updated": 0, "skipped": 0, "expired": False, "error": str(e)}

    # В личном календаре запасного входа могут отсутствовать курсы других студентов.
    res = await apply_items(items, allow_removal=via is None)
    res["via"] = via                    # None — общей кукой; число — входом этого человека
    logger.info(f"СДО sync{f' (вход {via})' if via else ''}: добавлено {res['added']}, обновлено {res['updated']}, пропущено {res['skipped']}, "
                f"прошлый семестр {res['old_semester']}, пропало из СДО {len(res['gone'])}")
    return res


async def apply_items(items: list[dict], group_id: int | None = None, *, allow_removal: bool = True) -> dict:
    """Задания из СДО → дедлайны группы. Своя группа (group_id None) — как
    всегда: external_id «sdo:<id>»; чужая (этап 1 (в), group_sync.py) —
    «sdo:<группа>:<id>» и group_id: одно задание курса потока у каждой группы
    своим дедлайном, со своими правками и удалениями."""
    from database import add_deadline, get_deadline_by_external_id, is_deadline_skipped, update_deadline_due
    from kapibara.features.schedule.parser import get_group_subjects
    added = updated = skipped = 0
    new_ids: list[int] = []               # для рассылки «новые задания» (new_tasks.py)
    moved: dict[int, str] = {}            # id → прежний срок «YYYY-MM-DD»: преподаватель перенёс
    subjects = await get_group_subjects(**SEMESTER_WINDOW, **({"group_id": group_id} if group_id else {}))
    old = [i for i in items if not_this_semester(i, subjects)]
    items = [i for i in items if not not_this_semester(i, subjects)]
    # понятные названия — после проверки семестра (метка «[I.26-27]» уходит)
    from kapibara.features.deadlines.names import pretty
    for i in items:
        if i.get("title"):
            i["subject"] = pretty(i["title"], i.get("course") or "", subjects)
        if group_id:
            i["external_id"] = i["external_id"].replace("sdo:", f"sdo:{group_id}:", 1)

    for item in items:
        existing = await get_deadline_by_external_id(item["external_id"])
        if existing and existing.get("manual_edit"):
            skipped += 1  # староста поправил вручную — его версия главнее СДО
            continue
        if not existing and await is_deadline_skipped(item["external_id"]):
            skipped += 1  # староста удалил его — не возвращаем
            continue
        if existing:
            fresh = (item["subject"], item["due_date"], item["due_time"])
            if (existing["subject"], existing["due_date"], existing["due_time"]) != fresh:
                previous = await update_deadline_due(existing["id"], *fresh)
                if previous is None:
                    skipped += 1
                    continue
                updated += 1
                if previous != fresh[1:]:
                    moved[existing["id"]] = previous[0]
            else:
                skipped += 1
            continue
        did = await add_deadline(
            subject=item["subject"],
            description=item["description"],
            due_date=item["due_date"],
            due_time=item["due_time"],
            created_by=0,
            external_id=item["external_id"],
            group_id=group_id,
        )
        added += 1
        if did:
            new_ids.append(did)

    if group_id:
        for i in old:
            i["external_id"] = i["external_id"].replace("sdo:", f"sdo:{group_id}:", 1)
    gone = await drop_vanished(items + old, group_id, allow_removal=allow_removal)
    with aside(logger, "СДО sync: открытие тестов не записал"):  # тесты: когда открываются (quiz_opens.py, «Тест открылся»)
        from kapibara.features.deadlines import quiz_opens
        await quiz_opens.note_opens(items + old)
        if not group_id and items + old and all(i.get("calendar") for i in items + old):
            await quiz_opens.remember(items + old)
    return {"added": added, "updated": updated, "skipped": skipped, "old_semester": len(old), "new_ids": new_ids,
            "moved": moved, "gone": gone,
            "old_courses": sorted({i.get("course") or course_of(i["subject"]) for i in old} - {""}),
            "expired": False}


def calendar_end(today=None) -> str:
    """Первый день после окна календаря (CALENDAR_MONTHS месяцев с текущего)."""
    today = today or datetime.now(TZ).date()
    k = today.year * 12 + today.month - 1 + CALENDAR_MONTHS
    return f"{k // 12:04d}-{k % 12 + 1:02d}-01"


def _of_group(external_id: str, group_id: int | None) -> bool:
    """Задание СДО этой группы: своя — «sdo:<id>», чужая — «sdo:<группа>:<id>»."""
    rest = external_id[len("sdo:"):]
    if group_id:
        return rest.startswith(f"{group_id}:")
    return ":" not in rest


async def drop_vanished(items: list[dict], group_id: int | None = None, *, allow_removal: bool = True) -> list[str]:
    """Убрать дедлайны, которых больше нет в СДО (преподаватель удалил или
    скрыл задание), — раньше они висели до срока и о них напоминали.

    Решаем только по полному календарю общей сессии. «Предстоящие» —
    21 день и 10 событий, по ним отсутствие ничего не значит. Пустой ответ
    тоже не повод — скорее сбой. Задание должно пропасть GONE_AFTER синков
    подряд (СДО иногда отдаёт календарь не целиком). Не трогаем прошедшие,
    сроки за окном календаря и поправленные старостой вручную. В
    deadlines_skipped не пишем: вернётся в СДО — вернётся и в боте.
    У каждой группы — свои задания и свой счёт пропусков (этап 1 (в)).
    → названия убранных."""
    import json
    from database import delete_deadline, get_sdo_deadlines, get_setting, set_setting
    if not items:
        return []
    key = f"sdo_missing:{group_id}" if group_id else "sdo_missing"
    seen = {i["external_id"] for i in items}
    now = datetime.now(TZ).date()
    today, end = now.isoformat(), calendar_end(now)
    try:
        misses = json.loads(await get_setting(key) or "{}")
    except ValueError:
        misses = {}
    if not isinstance(misses, dict):
        misses = {}
    # Между чтением первого месяца и применением снимка мог начаться новый месяц.
    if not allow_removal or not all(i.get("calendar") and i.get("window_end") == end for i in items):
        # Даже неполный ответ подтверждает присутствие увиденных заданий.
        if seen.intersection(misses):
            await set_setting(key, json.dumps({k: n for k, n in misses.items() if k not in seen}))
        return []
    left, gone = {}, []
    for d in await get_sdo_deadlines():
        ext = d["external_id"]
        if not _of_group(ext, group_id) or ext in seen or d.get("manual_edit") or not (today <= d["due_date"] < end):
            continue
        previous = misses.get(ext)
        n = previous + 1 if type(previous) is int and 0 < previous < GONE_AFTER else 1
        if n < GONE_AFTER:
            left[ext] = n
            continue
        await delete_deadline(d["id"], remember=False)
        gone.append(d["subject"])
    if left != misses:
        await set_setting(key, json.dumps(left))
    if gone:
        logger.info(f"СДО sync: пропали из СДО и убраны — {gone}")
    return gone

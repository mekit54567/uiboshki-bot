"""
Контекст группы для ИИ-чата WebApp: сегодняшняя дата, пары на сегодня и
завтра, ближайшие дедлайны (как их видит этот студент — общие + его личные)
и свежие ДЗ. Короткий обычный текст (без HTML) в конец системного промпта —
чтобы на «что сдавать на неделе?» или «когда у нас анализ данных?» чат
отвечал по делу, а не «я не знаю вашего расписания».
"""

import logging
import re
from datetime import date, datetime, timedelta

import aiosqlite

import database
from database import _conn
from kapibara.core.config import GROUP_NAME
from kapibara.features.lectures.day import NIGHT_UNTIL
from kapibara.core.utils import TZ, today_msk
from kapibara.core.errors import aside
from kapibara.features.schedule.parser import FETCH_ERRORS

logger = logging.getLogger(__name__)

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
_TAG_RE = re.compile(r"<[^>]+>")


def _plain(html: str) -> str:
    return _TAG_RE.sub("", html).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


async def list_homework(limit: int = 30, group_id: int | None = None) -> list[dict]:
    """ДЗ с доски (/addhw), свежие сверху. Таблица создаётся лениво
    (database/homework.init_hw_table) — на пустой базе её может не быть."""
    try:
        from database.homework import init_hw_table
        await init_hw_table()            # колонка group_id (этап 1 (б)) — и у таблиц старого вида
        async with _conn.connect() as db:
            db.row_factory = aiosqlite.Row
            from database.groups import g_or_home, scope_sql
            cur = await db.execute(
                "SELECT id, subject, content, lesson_date, created_at, file_id, file_type, created_by FROM homework "
                f"WHERE {scope_sql()} "
                "ORDER BY COALESCE(lesson_date, substr(created_at, 1, 10)) DESC, id DESC LIMIT ?",
                (g_or_home(group_id), limit),
            )
            return [dict(r) for r in await cur.fetchall()]
    except aiosqlite.OperationalError:
        return []


async def _schedule_lines(days: int = 2, user_id: int | None = None) -> list[str]:
    from kapibara.features.schedule.parser import format_day, parse_events_for_date, raw_for_user
    try:
        raw = await raw_for_user(user_id or 0)
    except FETCH_ERRORS as e:
        logger.info(f"group_context: расписание недоступно: {e}")
        return []
    today = today_msk()
    night = datetime.now(TZ).hour < NIGHT_UNTIL
    out = []
    for i in range(days):
        d = today + timedelta(days=i)
        label = ("Сегодня (после сна — «завтра» для студента)" if night else "Сегодня") if i == 0 else "Завтра"
        events = parse_events_for_date(raw, d)
        out.append(f"{label}: " + _plain(format_day(events, d, compact=True, extra="teacher")))
        out += _lecture_numbers(raw, events, d)
    return out


def _lecture_numbers(raw: bytes, events: list[dict], day: date) -> list[str]:
    """«Моделирование бизнес-процессов (лк) — лекция №5 семестра»: какая по
    счёту лекция предмета (Никита 21.10: «можно посмотреть, какая она по
    счёту, по расписанию»)."""
    from kapibara.features.schedule import attendance
    from kapibara.features.schedule.format import _split_kind
    out, seen = [], set()
    for e in events:
        title, _, short = _split_kind(e.get("summary", ""))
        if short != "лк" or title in seen:
            continue
        seen.add(title)
        try:
            dates = attendance.lecture_dates(raw, title, day)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if day in dates:
            out.append(f"  {title} (лк) {day:%d.%m} — лекция №{dates.index(day) + 1} по этому предмету в семестре")
    return out


async def build_group_context(user_id: int, deadline_days: int = 21) -> str:
    from kapibara.features.groups import groups
    from database.groups import viewer_group
    gid = await viewer_group(user_id)
    name = (await groups.name_of(gid)) or GROUP_NAME
    today = today_msk()
    lines = [
        f"Контекст группы {name} (используй, если вопрос про учёбу группы; не пересказывай без нужды).",
        f"Сегодня {today.strftime('%d.%m.%Y')}, {WEEKDAYS[today.weekday()]}, "
        f"{datetime.now(TZ).strftime('%H:%M')} по Москве.",
    ]
    if datetime.now(TZ).hour < NIGHT_UNTIL:
        # 01:00 четверга: «что завтра на лекции» — это про четверг, человек ещё
        # не ложился (Никита 21.10: помощник ответил про пятницу)
        lines.append(f"Сейчас ночь: «завтра» в вопросе студента почти наверняка значит наступивший день — "
                     f"{WEEKDAYS[today.weekday()]} {today.strftime('%d.%m')} (он ещё не спал). Отвечай про этот день "
                     "и не поправляй студента.")
    lines += await _schedule_lines(user_id=user_id)

    deadlines = []
    with aside(logger, "контекст ИИ без дедлайнов"):
        deadlines = await database.get_active_deadlines(user_id)
    horizon = today + timedelta(days=deadline_days)
    upcoming = [d for d in deadlines if today.isoformat() <= d["due_date"] <= horizon.isoformat()]
    if upcoming:
        lines.append("Ближайшие дедлайны:")
        for d in upcoming[:15]:
            when = date.fromisoformat(d["due_date"]).strftime("%d.%m") + (f" {d['due_time']}" if d.get("due_time") else "")
            lines.append(f"- {when} — {d['subject']}")
    else:
        lines.append("Активных дедлайнов на ближайшие три недели нет.")

    hw = await list_homework(10, gid)
    if hw:
        lines.append("Домашние задания (свежие):")
        for h in hw:
            when = f" (к {date.fromisoformat(h['lesson_date']).strftime('%d.%m')})" if h.get("lesson_date") else ""
            lines.append(f"- {h['subject']}{when}: {(h.get('content') or '[файл]')[:200]}")
    return "\n".join(lines)

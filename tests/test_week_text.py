"""Воскресное занятие в текстовой неделе и в списке предметов."""
from datetime import date, datetime
from unittest.mock import AsyncMock

import pytest

from kapibara.features.schedule import parser
from kapibara.features.schedule.parser import get_group_subjects
from kapibara.features.schedule.hidden import HIDE


def _calendar(*rows):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for i, (title, when) in enumerate(rows):
        lines.extend(["BEGIN:VEVENT", f"UID:row-{i}", f"SUMMARY:{title}", when, "END:VEVENT"])
    return "\r\n".join([*lines, "END:VCALENDAR", ""]).encode()


MONDAY = date(2027, 3, 29)
SUNDAY = "DTSTART;TZID=Europe/Moscow:20270404T110000\r\nDTEND;TZID=Europe/Moscow:20270404T123000"
WEEK = "DTSTART;VALUE=DATE:20270329\r\nDTEND;VALUE=DATE:20270405"


@pytest.mark.asyncio
@pytest.mark.parametrize("next_week", [False, True])
async def test_sunday_in_both_week_texts(monkeypatch, next_week):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 3, 28 if next_week else 30, 12, tzinfo=tz)

    raw = _calendar(("Каникулы", WEEK), ("Э Медицинская неделя", SUNDAY))
    load = AsyncMock(return_value=raw)
    monkeypatch.setattr(parser, "_raw", load)
    monkeypatch.setattr(parser, "datetime", Clock)
    get = parser.get_next_week_schedule if next_week else parser.get_week_schedule
    text = await get(17)
    load.assert_awaited_once_with(17)
    assert "29 марта – 4 апреля" in text
    assert text.count("Воскресенье, 4 апреля") == text.count("Медицинская неделя") == 1
    assert "11:00–12:30" in text and "(экз)" in text and "Каникулы" not in text


def test_sunday_without_visible_events_keeps_old_text():
    raw = _calendar(("Сессия", WEEK), ("4 НЕДЕЛЯ", WEEK), ("КОНС Анализ", SUNDAY))
    token = HIDE.set(frozenset({"Анализ"}))
    try:
        text = parser._format_week(raw, MONDAY, "Эта неделя")
    finally:
        HIDE.reset(token)
    assert "29 марта – 3 апреля" in text and "Воскресенье" not in text
    assert text.count("пар нет") == 6 and "Анализ" not in text


def test_dated_sunday_exam_and_overnight_saturday():
    late = "DTSTART;TZID=Europe/Moscow:20270403T233000\r\nDTEND;TZID=Europe/Moscow:20270404T010000"
    raw = _calendar(("КОНС Ночная", late), ("ЗАЧ Математика", "DTSTART;VALUE=DATE:20270404"))
    text = parser._format_week(raw, MONDAY, "Неделя")
    assert text.count("Ночная") == 1 and text.index("Ночная") < text.index("Воскресенье")
    assert "Математика (зач)" in text and "00:00" not in text


@pytest.mark.asyncio
async def test_subjects_distinguish_week_names_from_periods(monkeypatch):
    stamp = datetime.now(parser.TZ).strftime("%Y%m%d")
    day = "DTSTART;VALUE=DATE:" + stamp
    timed = f"DTSTART;TZID=Europe/Moscow:{stamp}T110000"
    raw = _calendar(("4 неделя", day), ("2 НЕДЕЛЯ", day), ("Сессия", day), ("Каникулы", day), ("  ", day),
                    ("Э Медицинская неделя", timed), ("ЛК Алгебра", timed), ("Каникулы", timed))
    monkeypatch.setattr(parser, "_raw", AsyncMock(return_value=raw))
    monkeypatch.setattr(parser, "_subjects_cache", {})
    assert await get_group_subjects() == ["Алгебра", "Каникулы", "Медицинская неделя"]

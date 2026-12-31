"""Границы календаря, реальный разворот ical без сетевых запросов."""
from datetime import date, timedelta

import pytest

from kapibara.features.notifications import weekly_digest
from kapibara.features.schedule.events import lessons_for_date, week_number


SAT = date(2027, 1, 16)
SUN = SAT + timedelta(days=1)


def _calendar(title, start, end, extra=""):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:marker\r\n"
            f"SUMMARY:{title}\r\nDTSTART{start}\r\nDTEND{end}\r\n{extra}"
            "END:VEVENT\r\nEND:VCALENDAR\r\n").encode()


def test_overnight_lesson_counts_only_on_its_start_date():
    raw = _calendar("Э Анализ", ";TZID=Europe/Moscow:20270116T233000", ";TZID=Europe/Moscow:20270117T010000")
    lesson, = lessons_for_date(raw, SAT)
    assert (lesson["start"], lesson["end"]) == ("23:30", "01:00")
    assert lessons_for_date(raw, SUN) == []
    assert weekly_digest.headline(raw, SAT - timedelta(days=5), [], None)[0] == "Следующая неделя: 1 пара"


def test_repeated_lessons_with_one_uid_keep_each_real_start():
    raw = _calendar("ПР Анализ", ";TZID=Europe/Moscow:20270116T233000", ";TZID=Europe/Moscow:20270117T010000",
                    "RRULE:FREQ=DAILY;COUNT=2\r\n")
    for day in (SAT, SUN):
        lesson, = lessons_for_date(raw, day)
        assert lesson["start_iso"].startswith(day.isoformat())
    assert lessons_for_date(raw, SUN + timedelta(days=1)) == []


def test_exam_title_ending_in_week_is_not_a_marker():
    raw = _calendar("Э Медицинская неделя", ";TZID=Europe/Moscow:20270116T100000", ";TZID=Europe/Moscow:20270116T113000")
    lesson, = lessons_for_date(raw, SAT)
    assert (lesson["title"], lesson["kind"], lesson["start"]) == ("Медицинская неделя", "экзамен", "10:00")
    assert week_number(raw, SAT) is None


@pytest.mark.parametrize("title", ["1 НЕДЕЛЯ", "1 неделя"])
def test_numbered_week_has_no_lesson(title):
    raw = _calendar(title, ";VALUE=DATE:20270111", ";VALUE=DATE:20270118")
    assert week_number(raw, SUN) == 1
    assert lessons_for_date(raw, SUN) == []


def test_timed_numbered_week_marker_still_does_not_count():
    raw = _calendar("5 неделя", ":20270116T000000", ":20270116T000100")
    assert not lessons_for_date(raw, SAT)


def test_date_only_multi_day_event_remains_visible():
    raw = _calendar("День открытых дверей", ";VALUE=DATE:20270116", ";VALUE=DATE:20270118")
    assert all(lessons_for_date(raw, d)[0]["title"] == "День открытых дверей" for d in (SAT, SUN))


def test_utc_event_belongs_to_moscow_date():
    raw = _calendar("Э Анализ", ":20270116T213000Z", ":20270116T230000Z")
    assert not lessons_for_date(raw, SAT)
    lesson, = lessons_for_date(raw, SUN)
    assert (lesson["start"], lesson["end"]) == ("00:30", "02:00")

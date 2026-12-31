"""Календарные отметки без пар и настоящее воскресное занятие."""
from datetime import date

import pytest

from kapibara.features.notifications import evening_digest, weekly_digest
from kapibara.features.schedule.events import lessons_for_date, parse_events_for_date
from kapibara.jobs import scheduler


def _calendar(*events):
    rows = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for i, (title, when) in enumerate(events):
        rows.extend(("BEGIN:VEVENT", f"UID:row-{i}", f"SUMMARY:{title}", when, "END:VEVENT"))
    return ("\r\n".join([*rows, "END:VCALENDAR", ""])).encode()


PERIOD = "DTSTART;VALUE=DATE:20270201\r\nDTEND;VALUE=DATE:20270208"
SUNDAY = "DTSTART;TZID=Europe/Moscow:20270207T110000\r\nDTEND;TZID=Europe/Moscow:20270207T123000"
MONDAY = date(2027, 2, 1)


@pytest.mark.parametrize("title", ["Сессия", "Каникулы", " КАНИКУЛЫ "])
def test_period_alone_does_not_trigger_a_weekly_message(title):
    raw = _calendar((title, PERIOD))
    assert not lessons_for_date(raw, MONDAY)
    assert not evening_digest.build(raw, MONDAY, [], None)
    assert weekly_digest.build(raw, MONDAY, [], None) is None
    assert weekly_digest.headline(raw, MONDAY, [], None) is None
    # Срок в свободную неделю сохраняется.
    deadlines = [{"subject": "Практика", "due_date": "2027-02-07"}]
    assert "Практика" in weekly_digest.build(raw, MONDAY, deadlines, None)


def test_exam_in_a_marked_period_belongs_to_one_week_only():
    raw = _calendar(("Каникулы", PERIOD), ("Э Анализ", SUNDAY))
    assert lessons_for_date(raw, date(2027, 2, 7))[0]["kind"] == "экзамен"
    for sent_on in (date(2027, 1, 24), date(2027, 1, 31), date(2027, 2, 7)):
        week = weekly_digest.next_monday(sent_on)
        head = weekly_digest.headline(raw, week, [], None)
        text = weekly_digest.build(raw, week, [], None)
        if week == MONDAY:
            assert head and head[0] == "Следующая неделя: 1 пара"
            assert text and text.count("<b>Вс</b>") == 1 and text.count("11:00") == 1
        else:
            assert text is None and head is None


def test_timed_event_with_the_same_title_is_still_a_lesson():
    raw = _calendar(("Каникулы", SUNDAY))
    assert lessons_for_date(raw, date(2027, 2, 7))[0]["start"] == "11:00"


@pytest.mark.parametrize("event", [
    ("День открытых дверей", "DTSTART;VALUE=DATE:20270207"),
    ("СР Практика", SUNDAY),
    ("СР Практика", SUNDAY.replace("20270207", "20270201")),
])
def test_week_counts_only_scheduled_classes(event):
    raw = _calendar(event)
    assert weekly_digest.build(raw, MONDAY, [], None) is None
    assert weekly_digest.headline(raw, MONDAY, [], None) is None
    # Нет пары, но есть срок. Сводка про него не должна исчезнуть.
    due = [{"subject": "Практика", "due_date": "2027-02-07"}]
    assert weekly_digest.headline(raw, MONDAY, due, None) == ("Следующая неделя: пар нет", "Сдать 1 работу")
    assert "Практика" in weekly_digest.build(raw, MONDAY, due, None)


def test_independent_work_does_not_replace_first_exam_time():
    practice = SUNDAY.replace("110000", "090000").replace("123000", "103000")
    raw = _calendar(("СР Практика", practice), ("Э Анализ", SUNDAY))
    text = weekly_digest.build(raw, MONDAY, [], None)
    assert text and "1 пара, с 11:00" in text and "09:00" not in text


@pytest.mark.parametrize("kind", ["Э", "ЭКЗ", "ЗАЧ", "ЗД", "КОНС"])
def test_assessment_with_date_only_is_not_a_day_off(kind):
    day = date(2027, 2, 7)
    raw = _calendar((kind + " Анализ", "DTSTART;VALUE=DATE:20270207"))
    morning = scheduler.morning_push(parse_events_for_date(raw, day), None, {}, None)
    evening = evening_digest.build(raw, day, [], None)
    week = weekly_digest.build(raw, MONDAY, [], None)
    assert evening and week
    for text in (morning[0], evening[0], week):
        assert "время не указано" in text and "00:00" not in text and "пар нет" not in text
    assert "Анализ" in morning[1] and "Анализ" in evening[1]


def test_dated_exam_does_not_hide_timed_consultation():
    day = date(2027, 2, 7)
    raw = _calendar(("Э Анализ", "DTSTART;VALUE=DATE:20270207"), ("КОНС Курсовая", SUNDAY))
    morning = scheduler.morning_push(parse_events_for_date(raw, day), None, {}, None)
    evening = evening_digest.build(raw, day, [], None)
    week = weekly_digest.build(raw, MONDAY, [], None)
    assert evening and week
    for text in (morning[0], evening[0], week):
        assert "2 пары" in text and "11:00" in text

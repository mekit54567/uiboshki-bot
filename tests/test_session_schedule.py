"""Сессия в расписании: фон и разные виды аттестации."""
from datetime import date, datetime

from kapibara.features.schedule.events import lessons_for_date, week_overview
from kapibara.features.schedule.format import TZ, _split_kind

MONDAY = date(2027, 1, 11)
PRACTICE_DAY = date(2026, 12, 23)
_ICS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:session
SUMMARY:Сессия
DTSTART;VALUE=DATE:20270109
DTEND;VALUE=DATE:20270114
END:VEVENT
BEGIN:VEVENT
UID:december-session
SUMMARY:Сессия
DTSTART;VALUE=DATE:20261222
DTEND;VALUE=DATE:20261225
END:VEVENT
BEGIN:VEVENT
UID:graded-credit
SUMMARY:ЗД Производственная практика
DTSTART;TZID=Europe/Moscow:20261223T124000
DTEND;TZID=Europe/Moscow:20261223T141000
LOCATION:кафедра (В-78)
DESCRIPTION:УИБО-03-24\\nУИБО-04-24
END:VEVENT
BEGIN:VEVENT
UID:consultation
SUMMARY:КОНС Анализ данных
DTSTART;TZID=Europe/Moscow:20270109T124000
DTEND;TZID=Europe/Moscow:20270109T141000
LOCATION:Дистанционно (СДО)
END:VEVENT
BEGIN:VEVENT
UID:exam
SUMMARY:Э Анализ данных
DTSTART;TZID=Europe/Moscow:20270111T180000
DTEND;TZID=Europe/Moscow:20270111T193000
LOCATION:ИВЦ-126 (В-78)
END:VEVENT
BEGIN:VEVENT
UID:credit
SUMMARY:ЗАЧ Синтетический предмет
DTSTART;TZID=Europe/Moscow:20270113T142000
DTEND;TZID=Europe/Moscow:20270113T155000
LOCATION:А-17 (МП-1)
END:VEVENT
BEGIN:VEVENT
UID:ordinary
SUMMARY:ЛК Экономика
DTSTART;TZID=Europe/Moscow:20270114T090000
DTEND;TZID=Europe/Moscow:20270114T103000
LOCATION:А-1
END:VEVENT
BEGIN:VEVENT
UID:all-day-other
SUMMARY:День открытых дверей
DTSTART;VALUE=DATE:20270115
DTEND;VALUE=DATE:20270116
END:VEVENT
END:VCALENDAR
""".replace("\n", "\r\n").encode()


def test_session_marker_does_not_count_as_lesson_or_dot():
    assert lessons_for_date(_ICS, date(2027, 1, 12)) == []
    days = week_overview(_ICS, MONDAY, days=4)["days"]
    assert [day["dots"] for day in days] == [["экзамен"], [], ["зачёт"], ["лекция"]]
    assert lessons_for_date(_ICS, date(2027, 1, 15))[0]["title"] == "День открытых дверей"


def test_session_real_event_labels_keep_times_rooms_and_completed_state():
    exam, = lessons_for_date(_ICS, MONDAY)
    assert (exam["title"], exam["kind"], exam["start"], exam["end"], exam["room"]) == (
        "Анализ данных", "экзамен", "18:00", "19:30", "ИВЦ-126 (В-78)",
    )
    consultation, = lessons_for_date(_ICS, date(2027, 1, 9))
    assert (consultation["kind"], consultation["start"], consultation["room"]) == (
        "консультация", "12:40", "Дистанционно (СДО)",
    )
    ordinary, = lessons_for_date(_ICS, date(2027, 1, 14), now=datetime(2027, 1, 14, 11, 0, tzinfo=TZ))
    assert (ordinary["title"], ordinary["kind"], ordinary["status"]) == ("Экономика", "лекция", "past")
    assert _split_kind("Экономика")[0:2] == ("Экономика", "")
    assert _split_kind("ЭКЗ Экономика")[0:2] == ("Экономика", "экзамен")


def test_graded_credit_keeps_exact_timed_row_and_one_dot():
    lesson, = lessons_for_date(_ICS, PRACTICE_DAY)
    assert (lesson["title"], lesson["kind"], lesson["start"], lesson["end"], lesson["room"], lesson["groups"]) == (
        "Производственная практика", "зачёт с оценкой", "12:40", "14:10",
        "кафедра (В-78)", "УИБО-03-24, УИБО-04-24",
    )
    practice_week = week_overview(_ICS, date(2026, 12, 21), days=5)["days"]
    assert [day["dots"] for day in practice_week] == [[], [], ["зачёт с оценкой"], [], []]
    assert lessons_for_date(_ICS, date(2026, 12, 24)) == []
    assert _split_kind("ЗАЧ Экономика") == ("Экономика", "зачёт", "зач")
    assert _split_kind("Здание университета") == ("Здание университета", "", "")
    assert _split_kind("ЗД") == ("ЗД", "", "")

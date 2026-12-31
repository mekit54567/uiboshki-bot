"""Пауза, пустой день и реальные занятия после выхода из неё."""
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from kapibara.core.utils import TZ
from kapibara.features.deadlines import reminders
from kapibara.features.notifications import study_break
from kapibara.jobs import scheduler


@pytest.mark.asyncio
@pytest.mark.parametrize("date, event, expect", [
    ("20270107", "Э Анализ", False),
    ("20270108", None, False),
    ("20270108", "Сессия", False),
    ("20270108", "День открытых дверей", False),
    ("20270108", "СР Практика", False),
    ("20270109", "КОНС Анализ", True),
    ("20270111", "Э Анализ", True),
    ("20270203", "ЭКЗ Анализ", True),
    ("20270204", "ЛК Анализ", True),
    ("20270205", "", True),
])
async def test_morning_only_when_lessons(db, monkeypatch, date, event, expect):
    now = datetime.strptime(date, "%Y%m%d").replace(hour=7, minute=30, tzinfo=TZ)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    if event in {"День открытых дверей", "Сессия"}:
        when = f"DTSTART;VALUE=DATE:{date}"
    else:
        when = f"DTSTART;TZID=Europe/Moscow:{date}T180000\nDTEND;TZID=Europe/Moscow:{date}T193000"
    ical = (f"BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:entry\nSUMMARY:{event}\n{when}\n"
            "END:VEVENT\nEND:VCALENDAR\n").replace("\n", "\r\n").encode()
    await db.upsert_user(7, "", "Тест")
    await db.set_notify(7, {"skip_empty": True, "weather": False})
    fetch = AsyncMock(return_value=ical) if event is not None else AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(study_break, "now", lambda: now)
    monkeypatch.setattr(scheduler, "fetch_schedule_raw", fetch)
    monkeypatch.setattr(scheduler, "get_today_schedule", AsyncMock(return_value="⚠️ Не удалось загрузить расписание."))
    bot = AsyncMock()
    await scheduler.send_morning_schedule(bot)
    assert bot.send_message.await_count == int(expect)
    if event is None:
        assert fetch.await_count == 2
        scheduler.get_today_schedule.assert_not_awaited()
    if expect:
        assert "18:00" in bot.send_message.await_args.args[1]
        if event:
            assert "Анализ" in bot.send_message.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("zone", [TZ, UTC, timezone(timedelta(hours=10)), None])
async def test_restart_skips_unclaimed_reminder_from_before_the_break(db, monkeypatch, zone):
    now = datetime(2027, 1, 8, 0, 1, tzinfo=TZ)
    monkeypatch.setattr(study_break, "now", lambda: now)
    did = await db.add_deadline("Экзамен", "", "2027-01-11", "18:00", 0)
    old = await db.add_deadline("Ненужное", "", "2027-01-12", "09:00", 0)
    for at in ("2026-12-29 23:59", "2027-01-07 23:59"):
        assert await db.add_deadline_reminder(7, old, at)
    for at in ("2027-01-08 00:01", "2027-01-08 00:02", "2027-01-11 17:00"):
        assert await db.add_deadline_reminder(7, did, at)
    bot = AsyncMock()
    for _ in range(2):
        await reminders.send_due(bot, now.astimezone(zone) if zone else now.replace(tzinfo=None))
    assert bot.send_message.await_count == 1
    assert "Экзамен" in bot.send_message.await_args.args[1]
    assert await db.get_user_deadline_reminders(7) == {did: ["2027-01-08 00:02", "2027-01-11 17:00"]}


@pytest.mark.asyncio
async def test_morning_shares_one_recovery_per_group(db, monkeypatch):
    now = datetime(2027, 1, 11, 7, 30, tzinfo=TZ)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    raw = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:exam\r\nSUMMARY:Э Анализ\r\n"
           "DTSTART;TZID=Europe/Moscow:20270111T090000\r\nDTEND;TZID=Europe/Moscow:20270111T103000\r\n"
           "END:VEVENT\r\nEND:VCALENDAR\r\n").encode()
    for uid in (7, 8):
        await db.upsert_user(uid, "", "Тест")
        await db.set_notify(uid, {"skip_empty": True, "weather": False})
    fetch = AsyncMock(side_effect=[TimeoutError(), raw])
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(study_break, "now", lambda: now)
    monkeypatch.setattr(scheduler, "fetch_schedule_raw", fetch)
    fallback = AsyncMock(return_value="Расписание недоступно")
    monkeypatch.setattr(scheduler, "get_today_schedule", fallback)
    bot = AsyncMock()
    await scheduler.send_morning_schedule(bot)
    assert fetch.await_count == 2
    fallback.assert_not_awaited()
    assert sorted(call.args[0] for call in bot.send_message.await_args_list) == [7, 8]
    assert all("09:00" in call.args[1] for call in bot.send_message.await_args_list)


@pytest.mark.asyncio
async def test_due_reminder_just_before_break_is_still_delivered(db, monkeypatch):
    before = study_break.START - timedelta(minutes=1)
    monkeypatch.setattr(study_break, "now", lambda: before)
    did = await db.add_deadline("Зачёт", "", "2027-01-08", "11:00", 0)
    assert await db.add_deadline_reminder(7, did, "2026-12-29 23:59")
    bot = AsyncMock()
    await reminders.send_due(bot, before.astimezone(UTC))
    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_empty_day_filter_is_personal(db, monkeypatch):
    now = datetime(2027, 1, 11, 7, 30, tzinfo=TZ)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    for uid, enabled in ((7, True), (8, False)):
        await db.upsert_user(uid, "", "Тест")
        await db.set_notify(uid, {"skip_empty": enabled, "weather": False})
    raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(study_break, "now", lambda: now)
    monkeypatch.setattr(scheduler, "fetch_schedule_raw", AsyncMock(return_value=raw))
    bot = AsyncMock()
    await scheduler.send_morning_schedule(bot)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0] == 8

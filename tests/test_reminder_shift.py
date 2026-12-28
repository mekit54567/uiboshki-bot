"""Сдвиг нескольких своих напоминаний после переноса срока в СДО."""

import asyncio
import sqlite3

import pytest

from database._conn import connect


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial", "new_due", "expected"), [
    (("16:00", "17:00"), "19:00", ["17:00", "18:00"]),
    (("17:00", "16:00"), "17:00", ["15:00", "16:00"]),
])
async def test_move_overlapping_slots(db, initial, new_due, expected):
    did = await db.add_deadline("Практика", "", "2099-01-15", "18:00", 0)
    for at in initial:
        await db.add_deadline_reminder(7, did, "2099-01-15 " + at)
    await db.add_deadline_reminder(8, did, "2099-01-15 17:00")
    await db.update_deadline_due(did, "Практика", "2099-01-15", new_due)
    assert await db.get_user_deadline_reminders(7) == {did: ["2099-01-15 " + at for at in expected]}
    assert await db.get_user_deadline_reminders(8) == {did: ["2099-01-15 " + expected[-1]]}


@pytest.mark.asyncio
async def test_sdo_move_respects_personal_deadline(db):
    did = await db.add_deadline("Общий", "", "2099-01-15", "18:00", 0)
    await db.set_deadline_mine(7, did, "Моя дата", "", "2099-01-17", "12:00")
    await db.add_deadline_reminder(7, did, "2099-01-17 11:00")
    await db.add_deadline_reminder(8, did, "2099-01-15 17:00")

    await db.update_deadline_due(did, "Общий", "2099-01-16", "18:00")

    assert await db.get_user_deadline_reminders(7) == {did: ["2099-01-17 11:00"]}
    assert await db.get_user_deadline_reminders(8) == {did: ["2099-01-16 17:00"]}


@pytest.mark.asyncio
async def test_moved_reminder_at_already_sent_time_is_not_delivered_again(db):
    did = await db.add_deadline("Практика", "", "2099-01-15", "18:00", 0)
    await db.add_deadline_reminder(7, did, "2099-01-15 15:00")
    await db.mark_deadline_reminder_sent(7, did, "2099-01-15 15:00")
    await db.add_deadline_reminder(7, did, "2099-01-15 16:00")

    await db.update_deadline_due(did, "Практика", "2099-01-15", "17:00")
    assert await db.get_user_deadline_reminders(7) == {}
    assert not await db.mark_deadline_reminder_sent(7, did, "2099-01-15 15:00")


@pytest.mark.asyncio
async def test_parallel_sdo_updates_use_current_due_date(db):
    did = await db.add_deadline("Экзамен", "", "2098-12-31", None, 0)
    await db.add_deadline_reminder(7, did, "2098-12-31 22:59")
    await asyncio.gather(*(db.update_deadline_due(did, "Новый срок", "2099-01-01", "00:30") for _ in range(2)))
    assert await db.get_user_deadline_reminders(7) == {did: ["2098-12-31 23:30"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", ["manual", "delete", "same_sync"])
async def test_sdo_respects_changes_since_first_read(db, monkeypatch, concurrent):
    from kapibara.features.schedule import parser as schedule
    from kapibara.features.sdo import parser as sdo

    did = await db.add_deadline("Практика", "", "2099-01-15", "18:00", 0, external_id="sdo:73")
    await db.add_deadline_reminder(7, did, "2099-01-15 17:00")
    original = db.update_deadline_due

    async def subjects(**kwargs):
        return []

    async def change_then_sync(*args):
        if concurrent == "manual":
            await db.edit_deadline(did, "Ручной срок", "", "2099-01-15", "19:00")
        elif concurrent == "delete":
            await db.delete_deadline(did)
        else:
            await original(*args)
        return await original(*args)

    monkeypatch.setattr(schedule, "get_group_subjects", subjects)
    monkeypatch.setattr(db, "update_deadline_due", change_then_sync)
    item = {"external_id": "sdo:73", "subject": "Практика", "description": "",
            "due_date": "2099-01-16", "due_time": "18:00"}
    result = await sdo.apply_items([item], allow_removal=False)
    assert (result["updated"], result["skipped"], result["moved"]) == (0, 1, {})
    if concurrent == "manual":
        saved = await db.get_deadline(did)
        assert (saved["subject"], saved["due_time"]) == ("Ручной срок", "19:00")
        assert await db.get_user_deadline_reminders(7) == {did: ["2099-01-15 17:00"]}
    elif concurrent == "delete":
        assert await db.get_deadline(did) is None
        assert await db.get_user_deadline_reminders(7) == {}
    else:
        assert await db.get_user_deadline_reminders(7) == {did: ["2099-01-16 17:00"]}


@pytest.mark.asyncio
async def test_failed_move_preserves_deadline_and_all_rows(db):
    did = await db.add_deadline("Практика", "", "2099-01-15", "18:00", 0)
    times = ["2099-01-15 15:00", "2099-01-15 17:00"]
    for at in times:
        await db.add_deadline_reminder(7, did, at)
    async with connect() as conn:
        for verb in ("INSERT", "UPDATE"):
            await conn.execute(f"""
                CREATE TRIGGER reject_{verb} BEFORE {verb} ON deadline_reminders
                WHEN NEW.remind_at='2099-01-16 17:00'
                BEGIN SELECT RAISE(ABORT, 'сбой переноса'); END
            """)
        await conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="сбой переноса"):
        await db.update_deadline_due(did, "Новый срок", "2099-01-16", "18:00")
    assert (await db.get_deadline(did))["due_date"] == "2099-01-15"
    assert await db.get_user_deadline_reminders(7) == {did: times}

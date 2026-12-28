"""Изменения после сканирования, но до выдачи одной записи отправителю."""

from datetime import datetime

import pytest

from kapibara.core.utils import TZ
from kapibara.features.deadlines import reminders
from kapibara.features.notifications import delivery

AT = "2099-01-03 14:00"
NOW = datetime(2099, 1, 3, 14, tzinfo=TZ)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["group", "done", "cancel", "move", "edit", "mine"])
async def test_changes_just_before_reminder_claim(db, monkeypatch, change):
    from kapibara.core import config

    monkeypatch.setattr(config, "HOME_GROUP_ID", 100)
    await db.upsert_group(101, "Первая")
    await db.upsert_group(102, "Вторая")
    await db.upsert_user(7, "", "Тест")
    await db.set_user_group(7, 101)
    did = await db.add_deadline("Раньше", "Прежний текст", "2099-01-03", "18:00", 0, group_id=101)
    await db.add_deadline_reminder(7, did, AT)
    original = db.mark_deadline_reminder_sent
    sent = []
    calls = []

    async def before_claim(*args, **kwargs):
        calls.append(True)
        if change == "group":
            await db.set_user_group(7, 102)
        elif change == "done":
            await db.set_deadline_done(did, 7, True)
        elif change == "cancel":
            await db.delete_deadline_reminder(7, did, AT)
        elif change == "move":
            await db.update_deadline_due(did, "Перенос", "2099-01-04", "18:00")
        elif change == "edit":
            await db.edit_deadline(did, "Исправлено", "Новая запись", "2099-01-03", "19:00")
        else:
            await db.set_deadline_mine(7, did, "Исправлено", "Новая запись", "2099-01-03", "19:00")
        return await original(*args, **kwargs)

    async def deliver(_bot, uid, text, **kwargs):
        sent.append((uid, text, kwargs["body"]))

    monkeypatch.setattr(db, "mark_deadline_reminder_sent", before_claim)
    monkeypatch.setattr(delivery, "deliver", deliver)
    await reminders.send_due(object(), NOW)
    assert calls == [True]
    if change in ("edit", "mine"):
        assert len(sent) == 1
        uid, text, body = sent[0]
        assert uid == 7 and "Исправлено" in text and "Новая запись" in text and "19:00" in body
        assert "Прежний текст" not in text
    else:
        assert sent == []
    expected = {did: ["2099-01-04 14:00"]} if change == "move" else {}
    assert await db.get_user_deadline_reminders(7) == expected


@pytest.mark.asyncio
async def test_unknown_delivery_result_does_not_repeat_a_claim(db, monkeypatch):
    did = await db.add_deadline("Пример", "", "2099-01-03", "18:00", 7, personal=True)
    await db.add_deadline_reminder(7, did, AT)
    seen = []

    async def uncertain(*args, **kwargs):
        seen.append(True)
        raise TimeoutError("Неизвестно, принято ли сообщение")

    monkeypatch.setattr(delivery, "deliver", uncertain)
    await reminders.send_due(object(), NOW)
    await reminders.send_due(object(), NOW)
    assert seen == [True]
    assert await db.get_user_deadline_reminders(7) == {}

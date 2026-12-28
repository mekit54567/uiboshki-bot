"""Своё напоминание о дедлайне: за день / 3 часа / час / своё время; приходит
один раз; если дедлайн уже отмечен сделанным — не приходит."""
import asyncio
from pathlib import Path
from datetime import datetime

import pytest

from kapibara.features.deadlines import reminders as dr
from kapibara.core.utils import TZ

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=TZ)
D = {"id": 1, "due_date": "2026-10-05", "due_time": "18:00"}


def test_resolve_presets_and_custom():
    assert dr.resolve(D, "1d", None, NOW) == "2026-10-04 18:00"
    assert dr.resolve(D, "3h", None, NOW) == "2026-10-05 15:00"
    assert dr.resolve({**D, "due_time": None}, "1h", None, NOW) == "2026-10-05 22:59"   # без времени — конец дня
    assert dr.resolve(D, None, "2026-10-03T09:30", NOW) == "2026-10-03 09:30"
    for preset, at, why in [("2d", None, "нет такого"), (None, "2026-10-01T10:00", "прошло"),
                            (None, "2026-10-09T10:00", "позже срока"), (None, "завтра", "формате")]:
        with pytest.raises(ValueError, match=why):
            dr.resolve(D, preset, at, NOW)


def test_label():
    assert dr.label("2026-10-02 21:00", NOW) == "сегодня в 21:00"
    assert dr.label("2026-10-03 09:05", NOW) == "завтра в 9:05"
    assert dr.label("2026-10-05 18:00", NOW) == "5 октября в 18:00"


@pytest.mark.asyncio
async def test_send_once_and_skip_done(db):
    a = await db.add_deadline("Курсовая", "", "2026-10-05", "18:00", 0)
    b = await db.add_deadline("Эссе", "", "2026-10-05", "18:00", 0)
    for did in (a, b):
        await db.add_deadline_reminder(7, did, "2026-10-04 18:00")
    await db.set_deadline_done(b, 7, True)
    assert (await db.get_user_deadline_reminders(7)) == {a: ["2026-10-04 18:00"], b: ["2026-10-04 18:00"]}
    sent = []

    class Bot:
        async def send_message(self, uid, text, **kw):
            sent.append((uid, text))

    await dr.send_due(Bot(), datetime(2026, 10, 4, 17, 59, tzinfo=TZ))     # ещё рано
    assert sent == []
    await dr.send_due(Bot(), datetime(2026, 10, 4, 18, 0, tzinfo=TZ))
    await dr.send_due(Bot(), datetime(2026, 10, 4, 18, 1, tzinfo=TZ))      # второй раз — нет
    assert len(sent) == 1 and "Курсовая" in sent[0][1] and sent[0][0] == 7
    assert await db.get_user_deadline_reminders(7) == {}


@pytest.mark.asyncio
async def test_api_remind(db, monkeypatch):
    from fastapi.testclient import TestClient
    import webapp.server as server
    from tests.test_webapp_home import BOT_TOKEN, _make_init_data
    monkeypatch.setattr(server.deps, "BOT_TOKEN", BOT_TOKEN)
    did = await db.add_deadline("Курсовая", "", "2099-10-05", "18:00", 0)
    c = TestClient(server.app)
    h = {"X-Telegram-Init-Data": _make_init_data()}
    r = c.post(f"/api/deadlines/{did}/remind", json={"preset": "1d"}, headers=h)
    assert r.status_code == 200 and r.json()["at"] == "2099-10-04 18:00"
    item = [d for d in c.get("/api/deadlines", headers=h).json()["items"] if d["id"] == did][0]
    assert [x["at"] for x in item["reminders"]] == ["2099-10-04 18:00"]
    assert c.post(f"/api/deadlines/{did}/remind", json={"at": "2000-01-01T10:00"}, headers=h).status_code == 400
    assert c.post("/api/deadlines/99999/remind", json={"preset": "1d"}, headers=h).status_code == 404
    assert c.request("DELETE", f"/api/deadlines/{did}/remind", params={"at": "2099-10-04 18:00"}, headers=h).status_code == 200
    item = [d for d in c.get("/api/deadlines", headers=h).json()["items"] if d["id"] == did][0]
    assert item["reminders"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("second_user, second_time, expected", [
    (7, "11:00", [200, 400]),
    (7, "10:00", [200, 200]),
    (8, "10:00", [200, 200]),
])
async def test_concurrent_reminders(db, monkeypatch, second_user, second_time, expected):
    from fastapi import HTTPException
    from webapp.routes.deadlines import RemindBody, api_deadline_remind

    did = await db.add_deadline("Курсовая", "", "2099-10-05", "18:00", 0)
    initial = [f"2099-10-04 0{hour}:00" for hour in range(6, 10)]
    for uid in {7, second_user}:
        for at in initial:
            await db.add_deadline_reminder(uid, did, at)

    # Оба запроса уже проверили видимость и дошли до записи. SQLite настоящая.
    barrier = asyncio.Barrier(2)
    add = db.add_deadline_reminder

    async def together(*args, **kwargs):
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return await add(*args, **kwargs)

    async def request(uid, time):
        try:
            result = await api_deadline_remind(did, RemindBody(at=f"2099-10-04T{time}"), {"id": uid})
        except HTTPException as exc:
            assert exc.detail == "хватит пяти напоминаний на дедлайн"
            return exc.status_code
        assert result["at"] == f"2099-10-04 {time}"
        return 200

    with monkeypatch.context() as patch:
        patch.setattr(db, "add_deadline_reminder", together)
        codes = await asyncio.gather(request(7, "10:00"), request(second_user, second_time))
    for uid in {7, second_user}:
        times = (await db.get_user_deadline_reminders(uid))[did]
        assert len(times) == 5 and times[:4] == initial
        assert await request(uid, times[-1][-5:]) == 200  # повтор при заполненном лимите
        assert await request(uid, "12:00") == 400
        await db.mark_deadline_reminder_sent(uid, did, initial[0])
        assert await request(uid, "12:00") == 200
        assert (await db.get_user_deadline_reminders(uid))[did] == times[1:] + ["2099-10-04 12:00"]
    assert sorted(codes) == expected


def test_scheduler_runs_every_minute():
    from kapibara.jobs import scheduler
    src = Path(scheduler.__file__).read_text(encoding="utf-8")       # где бы ни лежал (kapibara/jobs/)
    assert "send_deadline_custom_reminders" in src


@pytest.mark.asyncio
async def test_reminder_goes_through_delivery(db, monkeypatch):
    """Своё напоминание — через слой доставки (пуш в приложение), а не только в Telegram."""
    from kapibara.features.notifications import delivery
    a = await db.add_deadline("Практика 2 · Анализ данных", "", "2026-10-05", "18:00", 0)
    await db.add_deadline_reminder(7, a, "2026-10-04 18:00")
    got = []

    async def deliver(bot, uid, html, **kw):
        got.append((uid, kw["title"], kw["body"]))

    monkeypatch.setattr(delivery, "deliver", deliver)
    await dr.send_due(object(), datetime(2026, 10, 4, 18, 0, tzinfo=TZ))
    assert got == [(7, "Напоминание: Практика 2", "Анализ данных · срок завтра до 18:00 МСК")]


@pytest.mark.asyncio
async def test_reminder_not_delivered_after_group_change(db, monkeypatch):
    from kapibara.core import config
    from kapibara.features.notifications import delivery

    monkeypatch.setattr(config, "HOME_GROUP_ID", 100)
    await db.upsert_group(101, "Первая")
    await db.upsert_group(102, "Вторая")
    await db.upsert_user(7, "", "Пример")
    await db.set_user_group(7, 101)
    old = await db.add_deadline("Старая группа", "", "2026-10-05", "18:00", 0, group_id=101)
    own = await db.add_deadline("Личный срок", "", "2026-10-05", "18:00", 7, personal=True)
    for did in (old, own):
        await db.add_deadline_reminder(7, did, "2026-10-04 18:00")
    assert {d["id"] for d in await db.get_active_deadlines(7)} == {old, own}
    await db.set_user_group(7, 102)
    assert {d["id"] for d in await db.get_active_deadlines(7)} == {own}
    delivered = []

    async def deliver(_bot, _uid, text, **_kwargs):
        delivered.append(text)

    monkeypatch.setattr(delivery, "deliver", deliver)
    await dr.send_due(object(), datetime(2026, 10, 4, 18, 0, tzinfo=TZ))
    assert len(delivered) == 1 and "Личный срок" in delivered[0]
    await dr.send_due(object(), datetime(2026, 10, 4, 18, 1, tzinfo=TZ))
    assert len(delivered) == 1


@pytest.mark.asyncio
async def test_two_workers_claim_one_personal_reminder(db, monkeypatch):
    from kapibara.features.notifications import delivery
    did = await db.add_deadline("Личный срок", "", "2026-10-05", "18:00", 7, personal=True)
    await db.add_deadline_reminder(7, did, "2026-10-04 18:00")
    original = db.due_deadline_reminders
    barrier = asyncio.Barrier(2)
    delivered = []

    async def scan(now):
        rows = await original(now)
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return rows

    async def deliver(_bot, _uid, text, **_kwargs):
        delivered.append(text)

    monkeypatch.setattr(db, "due_deadline_reminders", scan)
    monkeypatch.setattr(delivery, "deliver", deliver)
    await asyncio.gather(*(dr.send_due(object(), datetime(2026, 10, 4, 18, 0, tzinfo=TZ)) for _ in range(2)))
    assert len(delivered) == 1


@pytest.mark.asyncio
async def test_reminder_rechecks_done_after_due_scan(db, monkeypatch):
    from kapibara.features.notifications import delivery
    did = await db.add_deadline("Личный срок", "", "2026-10-05", "18:00", 7, personal=True)
    await db.add_deadline_reminder(7, did, "2026-10-04 18:00")
    original = db.due_deadline_reminders
    delivered = []

    async def scan(now):
        rows = await original(now)
        await db.set_deadline_done(did, 7, True)
        return rows

    async def deliver(_bot, _uid, text, **_kwargs):
        delivered.append(text)

    monkeypatch.setattr(db, "due_deadline_reminders", scan)
    monkeypatch.setattr(delivery, "deliver", deliver)
    await dr.send_due(object(), datetime(2026, 10, 4, 18, 0, tzinfo=TZ))
    assert delivered == []


@pytest.mark.asyncio
async def test_reminder_retries_after_visibility_read_fails(db, monkeypatch):
    from kapibara.features.notifications import delivery
    did = await db.add_deadline("Личный срок", "", "2026-10-05", "18:00", 7, personal=True)
    at = "2026-10-04 18:00"
    await db.add_deadline_reminder(7, did, at)
    from database import deadlines
    original = deadlines._reminder_details
    attempts = 0
    delivered = []

    async def read(conn, uid, did):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("временный сбой чтения")
        row = await original(conn, uid, did)
        return {**row, "user_id": 999}

    async def deliver(_bot, uid, text, **_kwargs):
        delivered.append((uid, text))

    monkeypatch.setattr(deadlines, "_reminder_details", read)
    monkeypatch.setattr(delivery, "deliver", deliver)
    now = datetime(2026, 10, 4, 18, 0, tzinfo=TZ)
    with pytest.raises(RuntimeError, match="сбой чтения"):
        await dr.send_due(object(), now)
    assert (await db.get_user_deadline_reminders(7)) == {did: [at]}
    assert delivered == []
    await dr.send_due(object(), now)
    await dr.send_due(object(), now)
    assert len(delivered) == 1 and delivered[0][0] == 7
    assert "Личный срок" in delivered[0][1]
    assert (await db.get_user_deadline_reminders(7)) == {}

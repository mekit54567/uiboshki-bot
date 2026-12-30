"""Календарные границы рассылки. Никаких живых отправок в этих тестах."""
from datetime import datetime, timedelta, UTC

import pytest

from kapibara.core.utils import TZ
from kapibara.features.deadlines import reminders, soon
from kapibara.features.notifications import quiz_alerts

START = datetime(2026, 12, 30, tzinfo=TZ)
RETURN = datetime(2027, 1, 8, tzinfo=TZ)
QUIZ = "https://online-edu.mirea.ru/mod/quiz/view.php?id=501"


class Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, uid, text, **kw):
        self.sent.append((uid, text))


@pytest.mark.asyncio
async def test_restart_after_holidays_claims_old_reminders_but_delivers_only_fresh(db):
    bot = Bot()
    did = await db.add_deadline("Практика", "", "2027-01-11", "16:00", 0)
    # На одно задание можно поставить не больше пяти напоминаний.
    for at in ("2026-12-30 00:00", "2026-12-31 16:00", "2027-01-07 23:59",
               "2027-01-08 00:01", "2027-01-10 14:00"):
        assert await db.add_deadline_reminder(7, did, at)
    for _ in range(2):
        await reminders.send_due(bot, RETURN + timedelta(minutes=1))
    assert len(bot.sent) == 1
    assert await db.get_user_deadline_reminders(7) == {did: ["2027-01-10 14:00"]}


def test_late_jobs_do_not_cross_the_end_of_the_pause():
    old = {"id": 8, "due_date": "2027-01-08", "due_time": "00:59", "description": QUIZ}
    fresh = {**old, "due_time": "01:00"}
    now = RETURN + timedelta(minutes=1)
    assert not soon.is_due(old, 1, now)
    assert soon.is_due(fresh, 1, now)
    assert not quiz_alerts.due_now([old], {501: "2027-01-07 23:59"}, now)
    items = quiz_alerts.due_now([fresh], {501: "2027-01-08 00:00"}, now)
    assert {q[1] for q in items} == {"open", "r60"}


@pytest.fixture
def during(monkeypatch):
    from kapibara.features.notifications import study_break

    clock = [START + timedelta(days=2, hours=12)]
    monkeypatch.setattr(study_break, "now", lambda: clock[0])
    return clock


def test_nine_day_pause_crosses_the_year_in_moscow(during):
    from kapibara.features.notifications import study_break as pause

    before = START.astimezone(UTC) - timedelta(microseconds=1)
    after = RETURN.astimezone(UTC)
    assert not pause.active(before)
    assert pause.active(datetime(2026, 12, 29, 21, tzinfo=UTC))
    assert pause.active(datetime(2026, 12, 31, 21, tzinfo=UTC))
    assert pause.active(after - timedelta(microseconds=1))
    assert pause.active(datetime(2027, 1, 6, 21, tzinfo=UTC))
    assert not pause.active(datetime(2027, 1, 7, 21, tzinfo=UTC))
    assert not pause.active(datetime(2027, 12, 30, tzinfo=TZ))
    assert not pause.active(datetime(2028, 1, 2, tzinfo=TZ))
    assert not pause.active(datetime(2027, 2, 4, tzinfo=TZ))
    assert not pause.active(datetime(2027, 1, 11, tzinfo=TZ))
    assert all(pause.active(datetime(2026, 12, 30) + timedelta(days=i)) for i in range(9))
    during[0] = before
    assert pause.lifetime("lesson", 3600) == 0
    during[0] = START - timedelta(hours=3)
    assert pause.lifetime("lesson", 3600) == 3600
    during[0] = after
    assert pause.lifetime("lesson", 3600) == 3600


@pytest.mark.parametrize("offset", [0, 1, 2, 8])
@pytest.mark.asyncio
async def test_all_study_channels_and_feed_are_quiet_even_for_urgent(db, during, monkeypatch, offset):
    from database import inbox
    from kapibara.features.notifications import delivery, app_push

    during[0] = START + timedelta(days=offset, hours=12)

    async def fail_if_called(*args, **kwargs):
        pytest.fail("Запрос на доставку во время паузы")

    bot = Bot()
    await db.upsert_user(7, "", "Тест")
    await db.set_notify(7, {"tg_copy": True, "quiet": False, "deadline_soon_hours": 6})
    before = await db.get_user(7)
    monkeypatch.setattr(inbox, "add", fail_if_called)
    monkeypatch.setattr(app_push, "push_user", fail_if_called)
    for k in ("morning", "evening", "weekly", "lesson", "lessons", "deadlines", "new_tasks", "quiz", "grades"):
        await delivery.deliver(bot, 7, "Учёба", kind=k, urgent=True, always_tg=True)
        assert not await delivery.push(7, k, "Учёба")
    assert not bot.sent
    after = await db.get_user(7)
    assert before["notify"] == after["notify"] and before["subscribed"] == after["subscribed"]


@pytest.mark.asyncio
async def test_direct_answers_remain_available_and_study_restarts(db, during):
    from kapibara.features.notifications import delivery

    bot = Bot()
    for kind in ("plus", "announce", "ugc"):
        await delivery.deliver(bot, 7, kind, kind=kind)
    assert [t for _, t in bot.sent] == ["plus", "announce", "ugc"]
    during[0] = RETURN
    await delivery.deliver(bot, 7, "Снова занятия", kind="morning")
    assert bot.sent[-1] == (7, "Снова занятия")


@pytest.mark.asyncio
async def test_manual_reminder_in_break_is_consumed_once_and_future_dates_survive(db, during):
    did = await db.add_deadline("Проект", "", "2027-01-11", "16:00", 0)
    await db.add_deadline_reminder(7, did, "2027-01-02 12:45")
    await db.add_deadline_reminder(7, did, "2027-01-10 14:30")
    bot = Bot()
    await reminders.send_due(bot, during[0])
    during[0] = RETURN
    await reminders.send_due(bot, during[0])
    assert not bot.sent
    assert await db.get_user_deadline_reminders(7) == {did: ["2027-01-10 14:30"]}


@pytest.mark.asyncio
async def test_grades_refresh_without_replaying_and_tasks_stay_in_app(db, during, monkeypatch):
    from kapibara.features.notifications import grade_alerts, new_tasks
    from kapibara.features.sdo import grades, history

    monkeypatch.setattr(history, "today_msk", lambda: during[0].date())
    score = 37
    bot = Bot()
    await db.upsert_user(7, "", "Тест")
    await db.save_score_points(7, "2026-12-29", {1: 30.0})

    async def overview(uid, cookie, fresh=False):
        assert fresh
        return {"courses": [{"id": 1, "name": "Проект", "score": score}]}

    monkeypatch.setattr(grades, "overview", overview)
    assert not await grade_alerts.check_user(bot, 7, "example")
    assert await db.get_last_scores(7) == {1: 37.0}
    did = await db.add_deadline("Практика", "", "2099-01-12", "17:00", 0)
    assert await new_tasks.announce(bot, [did]) == 0
    assert (await db.get_deadline(did))["subject"] == "Практика"
    during[0] = RETURN
    assert not await grade_alerts.check_user(bot, 7, "example")
    assert not bot.sent
    score = 42
    assert await grade_alerts.check_user(bot, 7, "example")
    assert len(bot.sent) == 1 and "37" in bot.sent[0][1] and "42" in bot.sent[0][1]


@pytest.mark.asyncio
async def test_periodic_tasks_skip_before_loading_users_or_group_chats(during, monkeypatch):
    from kapibara.features.notifications import evening_digest, weekly_digest
    from kapibara.jobs import scheduler
    from kapibara.core import config

    async def should_not_run(*args, **kwargs):
        pytest.fail("Во время перерыва нельзя начинать рассылку")

    bot = Bot()
    monkeypatch.setattr(config, "design2_on", lambda: True)
    monkeypatch.setattr(scheduler, "get_all_subscribed_users", should_not_run)
    monkeypatch.setattr(scheduler, "_group_raws", should_not_run)
    assert await scheduler.send_group_morning(bot) == "off"
    await scheduler.send_morning_schedule(bot)
    await scheduler.send_deadline_reminders(bot)
    await scheduler.check_lesson_reminders(bot)
    await weekly_digest.send_all(bot, during[0])
    await evening_digest.send_all(bot, during[0])
    assert not await quiz_alerts.send_due(bot, during[0])
    assert not await soon.send_due(bot, during[0])
    assert not bot.sent


@pytest.mark.asyncio
async def test_changes_are_visible_but_no_group_digest_or_replay(db, during, monkeypatch):
    from kapibara.features.schedule import diff

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return during[0]

    async def raw():
        return b""

    item = {"summary": "ЛК Анализ", "time": "09:00–10:30", "location": "101"}
    day = "2027-01-08"
    bot = Bot()
    await db.save_schedule_snapshot(day, [item.copy()])
    item["location"] = "102"
    monkeypatch.setattr(diff, "datetime", Clock)
    monkeypatch.setattr(diff, "GROUP_CHAT_ID", -77)
    monkeypatch.setattr(diff, "fetch_schedule_raw", raw)
    monkeypatch.setattr(diff, "parse_events_for_date", lambda data, d: [item.copy()] if d.isoformat() == day else [])
    during[0] = RETURN - timedelta(hours=5)
    await diff.check_schedule_changes(bot)
    assert await db.get_schedule_snapshot(day) == [item]
    during[0] = RETURN
    await diff.check_schedule_changes(bot)
    assert not bot.sent
    item["location"] = "103"
    await diff.check_schedule_changes(bot)
    assert len(bot.sent) == 1 and bot.sent[0][0] == -77 and "103" in bot.sent[0][1]


@pytest.mark.asyncio
async def test_midnight_while_awaiting_the_first_device(db, during, monkeypatch):
    from database.app_push import save_app_push
    from database.push import save_push_sub
    from kapibara.features.notifications import delivery, app_push, webpush

    during[0] = START - timedelta(seconds=2)
    sent = []
    bot = Bot()
    for i in (1, 2):
        await save_app_push(7, "fcm", f"phone-{i}", "test")
    await save_push_sub(7, "https://push.invalid/1", "test", "test")

    async def first(row, data):
        sent.append(data["tag"])
        during[0] = START
        return app_push.ERROR

    async def no_browser(*args, **kwargs):
        pytest.fail("После полуночи веб-пуш уже не нужен")

    monkeypatch.setattr(app_push, "platforms", lambda: {"fcm": True})
    monkeypatch.setattr(app_push, "send", first)
    monkeypatch.setattr(webpush, "send", no_browser)
    await delivery.deliver(bot, 7, "Практика", kind="lesson", always_tg=True, urgent=True)
    assert sent == ["lesson"] and not bot.sent


@pytest.mark.asyncio
async def test_queue_lifetime_and_web_push_at_midnight(db, during, monkeypatch):
    from database.push import save_push_sub
    from kapibara.features.notifications import delivery, webpush

    during[0] = START - timedelta(minutes=5)
    for i in (1, 2):
        await save_push_sub(7, f"https://push.invalid/{i}", "test", "test")
    lifetimes = []

    async def send(sub, data, ttl=3600):
        lifetimes.append(ttl)
        during[0] = START
        return 201

    monkeypatch.setattr(webpush, "send", send)
    assert await delivery.push(7, "deadlines", "Дедлайн") == 1
    assert lifetimes == [300]
    assert await delivery.push(7, "plus", "Квитанция") == 2
    assert lifetimes == [300, 3600, 3600]


@pytest.mark.asyncio
async def test_native_lifetimes_and_fcm_retry_stopping_at_midnight(during, monkeypatch):
    from types import SimpleNamespace
    from kapibara.features.notifications import app_push

    calls = []

    async def request(url, *, json_body, headers, http2=False):
        if http2:
            calls.append(int(headers["apns-expiration"]))
        else:
            calls.append(json_body["message"]["android"]["ttl"])
        if url.startswith("https://fcm."):
            during[0] = START
            return 401, {}
        return 200, {}

    async def access(account):
        return "mock"

    monkeypatch.setattr(app_push, "time", SimpleNamespace(time=lambda: during[0].timestamp()))
    monkeypatch.setattr(app_push, "_fcm_token", {"value": ""})
    monkeypatch.setattr(app_push, "_fcm_account", lambda: {"project_id": "test"})
    monkeypatch.setattr(app_push, "_fcm_access", access)
    monkeypatch.setattr(app_push, "_apns_ok", lambda: True)
    monkeypatch.setattr(app_push, "apns_jwt", lambda: "mock")
    monkeypatch.setattr(app_push, "_env", lambda key: "test")
    monkeypatch.setattr(app_push, "_request", request)
    during[0] = START - timedelta(minutes=1)
    env = {"v": 1, "e": "example"}
    assert await app_push.send_apns("mock", env, "weekly") == app_push.OK
    assert await app_push.send_rustore("mock", env, "evening") == app_push.OK
    assert await app_push.send_fcm("mock", env, "grades") == "hidden"
    assert await app_push.send_apns("mock", env, "quiz") == "hidden"
    assert await app_push.send_rustore("mock", env, "lessons") == "hidden"
    assert calls == [int(START.timestamp()), "60s", "60s"]


@pytest.mark.asyncio
async def test_11_january_exam_and_next_terms_are_not_muted(db, during):
    bot = Bot()
    did = await db.add_deadline("Экзамен", "", "2027-01-11", "18:00", 0)
    await db.add_deadline_reminder(7, did, "2027-01-11 17:00")
    during[0] = datetime(2027, 1, 11, 17, tzinfo=TZ)
    await reminders.send_due(bot, during[0])
    assert len(bot.sent) == 1 and "Экзамен" in bot.sent[0][1]


@pytest.mark.asyncio
async def test_sync_after_restart_skips_previously_opened_quiz_but_sends_new_items(db, during):
    from kapibara.features.notifications import new_tasks

    during[0] = RETURN + timedelta(minutes=1)
    for uid in (7, 8, 9):
        await db.upsert_user(uid, "", "Тест")
    await db.set_notify(8, {"quiz_open": False})
    await db.set_notify(9, {"new_tasks": False})
    old = await db.add_deadline("Тест А", QUIZ, "2099-01-11", "17:00", 0, external_id="sdo:1")
    fresh = await db.add_deadline("Тест Б", QUIZ.replace("501", "502"), "2099-01-11", "17:00", 0, external_id="sdo:2")
    work = await db.add_deadline("Практика", "", "2099-01-11", "17:00", 0, external_id="sdo:3")
    await quiz_alerts.note_opens([
        {"calendar": True, "description": QUIZ, "opens": "2027-01-07 23:59"},
        {"calendar": True, "description": QUIZ.replace("501", "502"), "opens": "2027-01-08 00:00"},
    ], now=during[0])
    bot = Bot()
    assert await new_tasks.announce(bot, [old]) == 0
    assert await new_tasks.announce(bot, [old, fresh, work]) == 3
    messages = dict(bot.sent)
    assert all("Тест А" not in msg and "Тест Б" in msg for msg in messages.values())
    assert "Открыли тест" in messages[7] and "Практика" in messages[7]
    assert "Открыли тест" not in messages[8] and "Практика" in messages[8]
    assert "Открыли тест" in messages[9] and "Практика" not in messages[9]
    assert (await db.get_deadline(old))["subject"] == "Тест А"
    assert await new_tasks.announce(bot, [old]) == 0


@pytest.mark.asyncio
async def test_future_quiz_is_still_announced_before_the_break(db, during):
    from kapibara.features.notifications import new_tasks

    during[0] = START - timedelta(hours=5)
    await db.upsert_user(7, "", "Тест")
    did = await db.add_deadline("Зимний тест", QUIZ, "2099-01-11", "17:00", 0, external_id="sdo:4")
    await quiz_alerts.note_opens([
        {"calendar": True, "description": QUIZ, "opens": "2027-01-03 14:00"},
    ], now=during[0])
    bot = Bot()
    assert await new_tasks.announce(bot, [did]) == 1
    assert "Зимний тест" in bot.sent[0][1] and "Открыли тест" not in bot.sent[0][1]


@pytest.mark.asyncio
async def test_no_late_lesson_reminder_from_the_last_minute_of_the_break(db, during, monkeypatch):
    from kapibara.features.notifications import prefs
    from kapibara.jobs import scheduler

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return RETURN

    async def group_raws():
        async def raw_of(group):
            return b"schedule", None
        return raw_of

    await db.upsert_user(7, "", "Тест")
    events = [{"summary": "Пара " + name, "time_start": RETURN + timedelta(minutes=m),
               "time": label, "location": "101"}
              for name, m, label in (("А", 59, "00:59"), ("Б", 60, "01:00"))]
    during[0] = RETURN
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(scheduler, "_sent_reminders", set())
    monkeypatch.setattr(scheduler, "_group_raws", group_raws)
    monkeypatch.setattr(scheduler, "parse_events_for_date", lambda *a: events)
    monkeypatch.setattr(prefs, "plan_reminders", lambda events, settings: [(e, 60, "remind_first") for e in events])
    bot = Bot()
    await scheduler.check_lesson_reminders(bot)
    assert len(bot.sent) == 1 and "Пара Б" in bot.sent[0][1]

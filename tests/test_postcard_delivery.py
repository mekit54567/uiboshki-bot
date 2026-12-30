"""Новогодняя открытка. Часы, получатели и сервисы доставки в тестах искусственные."""
import asyncio
from datetime import datetime, timedelta, UTC
from unittest.mock import AsyncMock

import pytest

from database import inbox
from database.app_push import save_app_push
from database.identities import LOCAL_BASE
from database.privacy import request_erase
from database.push import save_push_sub
from kapibara.core.utils import TZ
from kapibara.features.notifications import app_push, delivery, postcard, prefs, study_break, webpush
from kapibara.jobs import scheduler

START = datetime(2026, 12, 31, 12, tzinfo=TZ)
URL = "https://www.uiboshki.ru/site/new-year-2027.html"
TITLE = "Спасибо за этот год 🧡"
BODY = "Мне очень приятно, что вы пользуетесь «Капибарой». Надеюсь, с ней учиться стало чуть легче. С наступающим!"


@pytest.fixture
def clock(monkeypatch):
    stamp = [START]
    monkeypatch.setattr(study_break, "now", lambda: stamp[0])
    monkeypatch.setattr(delivery, "_now", lambda: stamp[0])
    return stamp


@pytest.fixture
def channels(monkeypatch):
    fake = AsyncMock()
    fake.mobile.return_value = app_push.OK
    fake.web.return_value = 201
    monkeypatch.setattr(app_push, "platforms", lambda: {"fcm": True, "apns": True, "rustore": True})
    monkeypatch.setattr(app_push, "send", fake.mobile)
    monkeypatch.setattr(webpush, "send", fake.web)
    monkeypatch.setattr(scheduler, "pace", AsyncMock())
    return fake


async def register(db, uid, **settings):
    await db.upsert_user(uid, "", "Тест")
    if settings:
        await db.set_notify(uid, settings)


async def issue(bot, uid):
    return await delivery.deliver(bot, uid, postcard.MESSAGE, kind=postcard.KIND)


def test_notification_and_both_clients_reference_the_same_static_card():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    html = (root / "webapp/static" / postcard.PATH.lstrip("/")).read_text("utf-8").replace("&nbsp;", " ")
    assert postcard.PATH == "/site/new-year-2027.html"
    assert TITLE == postcard.TITLE and BODY == postcard.BODY
    assert "Спасибо за этот год" in html and "🧡" in html
    assert "Мне очень приятно" in html and "С наступающим!" in html
    settings = (root / "webapp/static/app-html/js/screens/settings.js").read_text("utf-8")
    assert postcard.KIND in settings and postcard.PATH in settings
    assert postcard.KIND in (root / "app/lib/app_push.dart").read_text("utf-8")
    assert URL in (root / "app/lib/screens/shell.dart").read_text("utf-8")


def test_one_window_in_moscow(clock):
    assert postcard.due()
    for delta, expected in ((-1, False), (0, True), (1799, True), (1800, False), (86400, False), (365 * 86400, False)):
        clock[0] = (START + timedelta(seconds=delta)).astimezone(UTC)
        assert postcard.due() is expected
    assert len(BODY) < 180


@pytest.mark.asyncio
async def test_midday_and_repeated_ticks_are_one_delivery(db, clock, channels, monkeypatch):
    await register(db, 10)
    await register(db, 11)
    await register(db, LOCAL_BASE - 4)
    monkeypatch.setattr(scheduler, "_group_raws", AsyncMock(side_effect=AssertionError))
    clock[0] = START - timedelta(minutes=1)
    await scheduler.check_lesson_reminders(channels)
    channels.send_message.assert_not_called()
    clock[0] = START
    await scheduler.check_lesson_reminders(channels)
    clock[0] += timedelta(minutes=1)
    await scheduler.check_lesson_reminders(channels)
    assert sorted(c.args[0] for c in channels.send_message.await_args_list) == [10, 11]
    for call in channels.send_message.await_args_list:
        assert call.args[1] == f"<b>{TITLE}</b>\n\n{BODY}"
        key, = call.kwargs["reply_markup"].inline_keyboard[0]
        assert key.url == URL
    for uid in (10, 11, LOCAL_BASE - 4):
        msg, = await inbox.items(uid)
        assert (msg["title"], msg["body"], msg["tab"], msg["kind"]) == (TITLE, BODY, "newyear27", "newyear27")
    assert await inbox.once_done(postcard.KIND)
    # Даже повтор после завершения всего обхода не создаёт вторую запись.
    await issue(channels, 10)
    assert len(await inbox.items(10)) == 1
    assert channels.send_message.await_count == 2


@pytest.mark.asyncio
async def test_one_clickable_route_instead_of_duplicate_devices(db, clock, channels):
    await register(db, 10)
    for i in range(3):
        await save_push_sub(10, f"https://push.invalid/{i}", "test", "test")
        await save_app_push(10, "fcm", f"a{i}", "test")
    await issue(channels, 10)
    channels.web.assert_awaited_once()
    sub, data = channels.web.await_args.args
    assert sub["endpoint"] == "https://push.invalid/2"
    assert data == {"title": TITLE, "body": BODY, "tag": "newyear27", "url": "/site/new-year-2027.html"}
    channels.send_message.assert_not_called()
    channels.mobile.assert_not_called()
    assert await inbox.unread(10) == 1


@pytest.mark.asyncio
async def test_phone_only_choice_preserves_full_text_and_action(db, clock, channels):
    for uid in (10, LOCAL_BASE - 1):
        await register(db, uid, tg_copy=False)
        await save_app_push(uid, "fcm", f"old{uid}", "test")
        await save_app_push(uid, "apns", f"new{uid}", "test")
        await issue(channels, uid)
    assert channels.mobile.await_count == 2
    for c in channels.mobile.await_args_list:
        assert c.args[0]["platform"] == "apns"
        assert c.args[1] == {"title": TITLE, "body": BODY, "tab": "newyear27", "tag": "newyear27"}
    channels.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_telegram_button_preferred_when_copies_allowed(db, clock, channels):
    await register(db, 10, tg_copy=True)
    await save_app_push(10, "apns", "one", "test")
    await issue(channels, 10)
    channels.send_message.assert_awaited_once()
    channels.mobile.assert_not_called()


@pytest.mark.asyncio
async def test_race_and_interrupted_run_do_not_repeat_first_person(db, clock, channels):
    await register(db, 10)
    await register(db, 11)
    await asyncio.gather(*(issue(channels, 10) for _ in range(6)))
    channels.send_message.assert_awaited_once()
    await inbox.mark_read(10)
    await scheduler.check_lesson_reminders(channels)
    assert [a.args[0] for a in channels.send_message.await_args_list] == [10, 11]
    assert len(await inbox.items(10)) == 1
    assert not await inbox.unread(10)


@pytest.mark.asyncio
async def test_does_not_send_without_consent_or_when_muted(db, clock, channels, monkeypatch):
    from kapibara.features.privacy import privacy

    for uid in range(20, 25):
        await register(db, uid)
        await save_app_push(uid, "apns", f"old{uid}", "test")
    await db.set_subscription(20, 0)
    await request_erase(21, "2027-01-05")
    await db.set_notify(22, prefs.PROFILES["important"])
    await db.set_notify(23, {k: False for k, v in prefs.DEFAULTS.items() if isinstance(v, bool)})
    monkeypatch.setattr(privacy, "blocked", AsyncMock(side_effect=lambda uid: uid == 24))
    await scheduler.check_lesson_reminders(channels)
    for uid in range(20, 25):
        assert await inbox.unread(uid) == 0
    channels.send_message.assert_not_called()
    channels.mobile.assert_not_called()


@pytest.mark.asyncio
async def test_no_duplicates_on_uncertain_status_or_timeout(db, clock, channels):
    for uid in (10, 11):
        await register(db, uid)
        await save_push_sub(uid, f"https://push.invalid/{uid}", "test", "test")
    channels.web.side_effect = [TimeoutError(), 502]
    for _ in range(2):
        await scheduler.check_lesson_reminders(channels)
    assert channels.web.await_count == 2
    channels.send_message.assert_not_called()
    assert await inbox.unread(10) == await inbox.unread(11) == 1


@pytest.mark.asyncio
async def test_rejected_device_is_removed_and_live_route_can_be_used(db, clock, channels):
    from database.push import get_push_subs

    await register(db, 10)
    await save_push_sub(10, "https://push.invalid/10", "test", "test")
    channels.web.return_value = 410
    await issue(channels, 10)
    assert not await get_push_subs(10)
    assert channels.send_message.await_count == channels.web.await_count == 1


@pytest.mark.asyncio
async def test_subscriber_or_device_can_change_during_lookup(db, clock, channels, monkeypatch):
    from database import app_push as phones

    await register(db, 10, tg_copy=False)
    await save_app_push(10, "apns", "device", "test")
    original = phones.get_app_pushes

    async def moved(uid):
        items = await original(uid)
        await save_app_push(11, "apns", "device", "different")
        return items

    monkeypatch.setattr(phones, "get_app_pushes", moved)
    await issue(channels, 10)
    channels.mobile.assert_not_called()
    channels.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_window_closing_during_lookup_cannot_send_late(db, clock, channels, monkeypatch):
    from database import push

    await register(db, 10)

    async def late(uid):
        clock[0] += timedelta(hours=1)
        return []

    monkeypatch.setattr(push, "get_push_subs", late)
    await issue(channels, 10)
    channels.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_stale_settings_can_never_reserve_or_leave_a_receipt(db, clock):
    from database.privacy import erase_user

    await register(db, 10)
    old = (await db.get_user(10))["notify"]
    await db.set_notify(10, prefs.PROFILES["important"])
    assert not await inbox.claim_once(10, old, postcard.KIND, TITLE, BODY, START.isoformat())
    assert await inbox.unread(10) == 0
    current = (await db.get_user(10))["notify"]
    assert await inbox.claim_once(10, current, postcard.KIND, TITLE, BODY, START.isoformat())
    await erase_user(10)
    assert await inbox.unread(10) == 0
    await register(db, 10)
    assert await inbox.claim_once(10, (await db.get_user(10))["notify"], postcard.KIND, TITLE, BODY, START.isoformat())


@pytest.mark.asyncio
async def test_unknown_receipt_never_causes_retry_but_failed_lookup_does(db, clock, channels, monkeypatch):
    from database import app_push

    await register(db, 10)
    await register(db, 11)
    original = app_push.get_app_pushes
    failing = True

    async def once(uid):
        if uid == 10 and failing:
            raise OSError("test read")
        return await original(uid)

    monkeypatch.setattr(app_push, "get_app_pushes", once)
    await scheduler.check_lesson_reminders(channels)
    assert not await inbox.once_done(postcard.KIND)
    assert await inbox.unread(10) == 0
    assert await inbox.unread(11) == 1
    failing = False
    clock[0] += timedelta(minutes=1)
    await scheduler.check_lesson_reminders(channels)
    assert await inbox.once_done(postcard.KIND)
    assert sorted(a.args[0] for a in channels.send_message.await_args_list) == [10, 11]


@pytest.mark.asyncio
async def test_unsubscribe_after_check_stops_delivery(db, clock, channels, monkeypatch):
    from kapibara.features.privacy import privacy

    await register(db, 10)

    async def unsubscribe(uid):
        await db.set_subscription(uid, 0)
        return None

    monkeypatch.setattr(privacy, "erasing", unsubscribe)
    await issue(channels, 10)
    channels.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_only_confirmed_gone_allows_trying_another_device(db, clock, channels):
    await register(db, 10, tg_copy=False)
    for i in range(2):
        await save_app_push(10, "fcm", f"a{i}", "test")
        await save_push_sub(10, f"https://push.invalid/{i}", "test", "test")
    channels.mobile.return_value = app_push.GONE
    channels.web.side_effect = [410, 201]
    await issue(channels, 10)
    assert [a.args[0]["token"] for a in channels.mobile.await_args_list] == ["a1", "a0"]
    assert [a.args[0]["endpoint"][-1] for a in channels.web.await_args_list] == ["1", "0"]
    assert all(a.kwargs["ttl"] == 1800 for a in channels.web.await_args_list)
    channels.send_message.assert_not_called()
    assert await inbox.unread(10) == 1


@pytest.mark.asyncio
async def test_timing_of_reauthorization_cannot_postpone_the_greeting(clock, monkeypatch):
    monkeypatch.setattr(app_push, "_fcm_account", lambda: {"project_id": "test"})
    request = AsyncMock()
    monkeypatch.setattr(app_push, "_request", request)

    async def fake_refresh(account):
        clock[0] = postcard.END
        return "example"

    monkeypatch.setattr(app_push, "_fcm_access", fake_refresh)
    clock[0] = postcard.END - timedelta(seconds=5)
    assert study_break.lifetime(postcard.KIND, 3600) == 5
    assert await app_push.send_fcm("dummy", {"v": 1, "e": "example"}, postcard.KIND) == "hidden"
    request.assert_not_called()


@pytest.mark.asyncio
async def test_dispose_markers_after_restart_without_contacting_users(db, clock, channels):
    await register(db, 10)
    await issue(channels, 10)
    await postcard.finish_interrupted()
    assert not await inbox.once_done(postcard.KIND)
    marker = f"inbox-once:10:{postcard.KIND}"
    assert await db.get_setting(marker) == postcard.KIND
    clock[0] = postcard.END
    await postcard.finish_interrupted()
    await postcard.finish_interrupted()
    assert not await db.get_setting(marker)
    assert await inbox.once_done(postcard.KIND)
    channels.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_repeated_invocation_after_inbox_eviction_still_does_not_send(db, clock, channels, monkeypatch):
    monkeypatch.setattr(inbox, "KEEP_ITEMS", 1)
    await register(db, 10)
    await issue(channels, 10)
    await inbox.add(10, "other", "Другое сообщение", "", None, START.isoformat())
    await issue(channels, 10)
    channels.send_message.assert_awaited_once()
    assert (await inbox.items(10))[0]["kind"] == "other"


@pytest.mark.asyncio
async def test_no_other_scheduled_social_offers_during_break(db, clock, channels, monkeypatch):
    from database import billing as records
    from kapibara.features.billing import billing, referrals
    from kapibara.features.social import group_award, rating_offer, xp
    from kapibara.core import config

    monkeypatch.setattr(xp, "board", AsyncMock(side_effect=AssertionError))
    assert not await rating_offer.send_events(channels)
    monkeypatch.setattr(records, "open_referrals", AsyncMock(return_value=[{"friend_id": 10}]))
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(referrals, "check", check)
    assert await referrals.check_all(channels) == 1
    check.assert_awaited_once_with(10, None)

    clock[0] = datetime(2027, 1, 1, 12, 5, tzinfo=TZ)
    winner = {"name": "Тест", "id": 8, "people": 3, "avg": 14}
    monkeypatch.setattr(config, "STAROSTA_ID", 0)
    monkeypatch.setattr(group_award, "standings", AsyncMock(return_value=[winner]))
    monkeypatch.setattr(group_award, "members", AsyncMock(return_value=[10, 11, 12]))
    grant = AsyncMock(return_value="2027-01-08")
    notice = AsyncMock()
    monkeypatch.setattr(billing, "grant", grant)
    monkeypatch.setattr(billing, "notify", notice)
    assert (await group_award.award(channels, "2026-12"))["granted"] == 3
    assert grant.await_count == 3
    notice.assert_not_called()
    channels.send_message.assert_not_called()
    assert await group_award.award(channels, "2026-12") is None
    clock[0] = datetime(2027, 1, 8, 12, tzinfo=TZ)
    await referrals.check_all(channels)
    check.assert_awaited_with(10, channels)


@pytest.mark.asyncio
@pytest.mark.consent_real
async def test_real_consent_and_erasure_are_checked_even_after_cache(db, clock, channels):
    from database.privacy import give_consent
    from kapibara.features.privacy import privacy

    for uid in (201, 202, 203):
        await register(db, uid)
    for uid in (202, 203):
        await give_consent(uid, "pd", privacy.VERSION, "bot")
        assert not await privacy.blocked(uid)
    await request_erase(203, "2027-01-05")
    for uid in (201, 202, 203):
        await issue(channels, uid)
    channels.send_message.assert_awaited_once()
    assert channels.send_message.await_args.args[0] == 202
    assert await inbox.unread(201) == await inbox.unread(203) == 0


@pytest.mark.asyncio
async def test_web_subscription_moved_after_reservation(db, clock, channels, monkeypatch):
    from database import push

    await register(db, 10)
    await register(db, 11)
    endpoint = "https://push.invalid/1"
    await save_push_sub(10, endpoint, "first", "test")
    claim = inbox.claim_once

    async def rebind(*args, **kwargs):
        result = await claim(*args, **kwargs)
        await save_push_sub(11, endpoint, "second", "test")
        return result

    monkeypatch.setattr(inbox, "claim_once", rebind)
    await issue(channels, 10)
    channels.web.assert_not_called()
    channels.send_message.assert_not_called()
    registrations = await push.get_push_subs(11)
    assert len(registrations) == 1 and registrations[0]["p256dh"] == "second"


@pytest.mark.asyncio
async def test_blocked_bot_permits_one_confirmed_mobile_channel(db, clock, channels):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    await register(db, 10)
    await save_app_push(10, "apns", "one", "test")
    channels.send_message.side_effect = TelegramForbiddenError(
        method=SendMessage(chat_id=10, text="Тест"), message="test")
    await issue(channels, 10)
    await issue(channels, 10)
    channels.send_message.assert_awaited_once()
    channels.mobile.assert_awaited_once()
    assert await inbox.unread(10) == 1


@pytest.mark.asyncio
async def test_quiet_preference_and_expired_window_are_not_overridden(db, clock, channels, monkeypatch):
    await register(db, 10)
    monkeypatch.setattr(prefs, "quiet_now", lambda conf, at: True)
    await delivery.deliver(channels, 10, postcard.MESSAGE, kind=postcard.KIND, urgent=True, always_tg=True)
    assert await inbox.unread(10) == 0
    monkeypatch.setattr(prefs, "quiet_now", lambda conf, at: False)
    for when in (START - timedelta(seconds=1), postcard.END, datetime(2027, 12, 31, 12, tzinfo=TZ)):
        clock[0] = when
        await issue(channels, 10)
        assert not study_break.lifetime(postcard.KIND, 3600)
    assert await inbox.unread(10) == 0
    channels.send_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_401", [False, True], ids=["initial", "refresh"])
@pytest.mark.parametrize("change", ["unsubscribe", "reregister", "important", "expired", "unchanged"])
async def test_postcard_rechecks_fcm_target_after_oauth(db, clock, monkeypatch, after_401, change):
    from database.app_push import get_app_pushes
    from kapibara.core import crypto

    await register(db, 10, tg_copy=False)
    key = crypto.encrypt(app_push._b64u(bytes(range(32))))
    assert await save_app_push(10, "fcm", "device", key)
    original, = await get_app_pushes(10)
    await save_push_sub(10, "https://push.invalid/10", "test", "test")
    bot = AsyncMock()
    web = AsyncMock(return_value=201)
    monkeypatch.setattr(webpush, "send", web)
    monkeypatch.setattr(app_push, "_fcm_account", lambda: {"project_id": "test"})
    monkeypatch.setattr(app_push, "_fcm_token", {"value": "", "until": 0.0, "email": ""})
    request = AsyncMock(side_effect=[(401, {}), (200, {})] if after_401 else [(200, {})])
    monkeypatch.setattr(app_push, "_request", request)

    async def authorize(account):
        if after_401 and not request.await_count:
            return "expired"
        if change == "unsubscribe":
            await db.set_subscription(10, 0)
        elif change == "reregister":
            # Тот же человек и токен. Новая регистрация отменяет прежнюю.
            assert await save_app_push(10, "fcm", "device", key)
        elif change == "important":
            await db.set_notify(10, prefs.PROFILES["important"])
        elif change == "expired":
            clock[0] = postcard.END
        return "fresh"

    access = AsyncMock(side_effect=authorize)
    monkeypatch.setattr(app_push, "_fcm_access", access)
    assert await issue(bot, 10) == ("app" if change == "unchanged" else "inbox")
    assert await issue(bot, 10) == "skip"
    assert access.await_count == (2 if after_401 else 1)
    expected = ["Bearer expired"] if after_401 else []
    if change == "unchanged":
        expected.append("Bearer fresh")
    assert [c.kwargs["headers"]["Authorization"] for c in request.await_args_list] == expected
    current, = await get_app_pushes(10)
    assert (current["id"] != original["id"]) == (change == "reregister")
    web.assert_not_called()
    bot.send_message.assert_not_called()
    assert await inbox.unread(10) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("message", "outcome"), [
    ("Bad Request: chat not found", "app"),
    ("CHAT NOT FOUND", "app"),
    ("Bad Request: chat not found in results", "unknown"),
    ("Bad Request: can't parse entities", "unknown"),
])
async def test_postcard_telegram_bad_request_fallback(db, clock, channels, message, outcome):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    await register(db, 10, tg_copy=True)
    assert await save_app_push(10, "apns", "one", "test")
    channels.send_message.side_effect = TelegramBadRequest(
        method=SendMessage(chat_id=10, text=postcard.MESSAGE), message=message)
    assert await issue(channels, 10) == outcome
    assert await issue(channels, 10) == "skip"
    channels.send_message.assert_awaited_once()
    if outcome == "app":
        channels.mobile.assert_awaited_once()
        assert channels.mobile.await_args.args[0]["token"] == "one"
    else:
        channels.mobile.assert_not_called()
    channels.web.assert_not_called()
    assert await inbox.unread(10) == 1

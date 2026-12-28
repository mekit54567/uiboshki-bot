"""Подписка телефона или браузера может смениться во время доставки."""
import pytest

from database import sessions
from database.app_push import get_app_pushes, save_app_push
from database.push import get_push_subs, save_push_sub
from kapibara.features.notifications import app_push, delivery, webpush


async def login(uid):
    token = await sessions.create_session(uid, "Тестовое устройство")
    return (await sessions.session_lookup(token))[0]


async def subscribe(channel, uid, sid, number=1, key="first"):
    if channel == "app":
        await save_app_push(uid, "fcm", f"device-{number}", key, session_id=sid)
    else:
        await save_push_sub(uid, f"https://push.invalid/{number}", key, "auth", session_id=sid)


async def active(channel, uid):
    return await (get_app_pushes(uid) if channel == "app" else get_push_subs(uid))


async def push(channel, monkeypatch, callback):
    if channel == "app":
        monkeypatch.setattr(app_push, "platforms", lambda: {"fcm": True})
        monkeypatch.setattr(app_push, "send", callback)
        return await app_push.push_user(7, {"tag": "lesson"})
    monkeypatch.setattr(webpush, "send", callback)
    return await delivery.push(7, "lesson", "Синтетическое уведомление")


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["app", "web"])
@pytest.mark.parametrize("change", ["account", "session", "key", "refresh"])
async def test_late_provider_rejection_does_not_remove_new_registration(db, monkeypatch, channel, change):
    sid = await login(7)
    await subscribe(channel, 7, sid)
    uid = 8 if change == "account" else 7
    fresh = await login(uid) if change in ("account", "session") else sid
    key = "second" if change == "key" else "first"

    async def delayed(row, data):
        await subscribe(channel, uid, fresh, key=key)
        return app_push.GONE if channel == "app" else 410

    assert await push(channel, monkeypatch, delayed) == 0
    rows = await active(channel, uid)
    assert len(rows) == 1 and rows[0]["session_id"] == fresh
    assert rows[0]["key_enc" if channel == "app" else "p256dh"] == key


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["app", "web"])
@pytest.mark.parametrize("change", ["revoke", "rebind"])
async def test_changed_device_is_not_contacted_while_first_is_pending(db, monkeypatch, channel, change):
    ids = {n: await login(7) for n in (1, 2)}
    for number, sid in ids.items():
        await subscribe(channel, 7, sid, number)
    calls = []

    async def send(row, data):
        calls.append(row["session_id"])
        if len(calls) == 1:
            other = next(n for n, sid in ids.items() if sid != calls[0])
            if change == "revoke":
                await sessions.revoke_session(7, session_id=ids[other])
            else:
                await subscribe(channel, 8, await login(8), other)
        return app_push.OK if channel == "app" else 201

    assert await push(channel, monkeypatch, send) == 1
    assert len(calls) == 1
    assert len(await active(channel, 8 if change == "rebind" else 7)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["app", "web"])
@pytest.mark.parametrize("change", ["revoke", "foreign", "expired"])
async def test_stale_registration_does_not_take_device_from_current_account(db, channel, change):
    from database._conn import connect

    sid = await login(7)
    current = await login(8)
    if change == "revoke":
        await sessions.revoke_session(7, session_id=sid)
    elif change == "expired":
        async with connect() as conn:
            await conn.execute("UPDATE sessions SET expires_at='2000-01-01' WHERE id=?", (sid,))
            await conn.commit()
    else:
        sid = current
    await subscribe(channel, 8, current)
    await subscribe(channel, 7, sid)
    assert len(await active(channel, 8)) == 1
    assert await active(channel, 7) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["app", "web"])
async def test_legacy_registration_can_still_be_pruned(db, monkeypatch, channel):
    await subscribe(channel, 7, None)

    async def gone(row, data):
        return app_push.GONE if channel == "app" else 404

    assert await push(channel, monkeypatch, gone) == 0
    assert await active(channel, 7) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["app", "web"])
async def test_stale_session_is_rejected_by_subscribe_api(db, channel):
    import base64

    from fastapi import HTTPException, Request
    from webapp.routes import push as api

    sid = await login(7)
    user = {"id": 7, "session_id": sid}
    request = Request({"type": "http", "headers": []})
    await sessions.revoke_session(7, session_id=sid)
    with pytest.raises(HTTPException) as problem:
        if channel == "app":
            body = api.AppPushSub(platform="fcm", token="synthetic-push-device", key=base64.b64encode(b"a" * 32).decode())
            await api.app_push_subscribe(body, request, user)
        else:
            body = api.PushSub(endpoint="https://fcm.googleapis.com/fcm/send/fixture",
                               keys=api.PushKeys(p256dh="fixture", auth="fixture"))
            await api.push_subscribe(body, request, user)
    assert problem.value.status_code == 401
    assert await active(channel, 7) == []

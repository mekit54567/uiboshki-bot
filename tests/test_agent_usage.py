"""На временной базе проверяем подсказку и агрегаты без запросов к моделям."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from database import ai_usage, ai_connections, identities
from database.sessions import create_session
from database._conn import connect
from database.privacy import erase_user
from kapibara.features.privacy import privacy
from webapp.routes import ai_connect, chat_schedule
from webapp.server import app


@pytest.fixture
async def student(db, monkeypatch):
    await db.upsert_user(222, "student", "Учебный пример")
    await privacy.give(222, "pd", "test")
    monkeypatch.delenv("PERSONAL_AI_REVIEWERS", raising=False)
    monkeypatch.setenv("PERSONAL_AI_PROMO_END_AT", "4099680000")
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({
        "claude": {"manual": True, "manual_ready": True, "redirects": [ai_connect.CLAUDE_CALLBACK]},
    }))
    return {"Authorization": "Bearer " + await create_session(222, "browser")}


async def counters():
    async with connect() as db:
        rows = await (await db.execute("SELECT key,value FROM settings WHERE key GLOB 'ai_usage:*'")).fetchall()
    return {key.split(":")[-1]: int(value) for key, value in rows}


@pytest.mark.parametrize("provider", ["telegram", "apple", "vk", "yandex"])
async def test_useful_chat_answer_and_hint_are_available_for_any_login(student, provider, monkeypatch):
    from tests.test_webapp_auth import BOT_TOKEN, _make_init_data

    if provider == "telegram":
        monkeypatch.setattr(ai_connect.deps, "BOT_TOKEN", BOT_TOKEN)
        headers = {"X-Telegram-Init-Data": _make_init_data()}
        uid = 222
    else:
        uid = await identities.new_local_user("Учебный пример")
        await identities.link(provider, "fixture", uid)
        await privacy.give(uid, "pd", "test")
        headers = {"Authorization": "Bearer " + await create_session(uid, "browser")}

    async def timetable(*args):
        return "Локальный ответ"

    monkeypatch.setattr(chat_schedule, "answer", timetable)
    question = {"history": [{"role": "user", "content": "Какие пары завтра?"}]}
    with TestClient(app) as c:
        response = c.post("/api/v1/chat", headers=headers, json=question)
        assert response.is_success and response.json()["agent_hint"]
        assert c.post("/api/v1/my-ai/hint", headers=headers, json={"event": "show"}).json()["ok"]
        assert c.get("/api/v1/my-ai", headers=headers).json()["eligible"]
        response = c.post("/api/v1/chat", headers=headers, json=question)
        assert response.is_success and "agent_hint" not in response.json()
    assert await counters() == {"chat_answer": 2, "hint_shown": 1}


async def test_one_hint_per_account_and_one_transition(student):
    assert await ai_connect.offer_hint(222)
    with TestClient(app) as c:
        def event(action):
            return c.post("/api/v1/my-ai/hint", headers=student, json={"event": action})

        assert event("arbitrary-text").status_code == 422
        assert c.post("/api/v1/my-ai/hint", headers=student, json={"event": "show", "text": "нет"}).status_code == 422
        assert event("open").json() == {"ok": False}
        assert event("show").json() == {"ok": True}
        assert event("show").json() == {"ok": False}
        assert event("open").json() == {"ok": True}
        assert event("open").json() == {"ok": False}
        assert c.get("/api/v1/my-ai", headers=student).is_success
    assert not await ai_connect.offer_hint(222)
    assert await counters() == {"hint_shown": 1, "hint_opened": 1}
    await erase_user(222)
    async with connect() as db:
        assert not await (await db.execute("SELECT key FROM settings WHERE key GLOB 'ai_agent:222:*'")).fetchall()


async def test_hint_blocked_by_visit_or_no_ready_service(student, monkeypatch):
    with TestClient(app) as c:
        assert c.get("/api/v1/my-ai", headers=student).is_success
        assert not await ai_connect.offer_hint(222)
        assert not c.post("/api/v1/my-ai/hint", headers=student, json={"event": "show"}).json()["ok"]
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", '{"claude":{"manual":true}}')
    assert not await ai_connect.offer_hint(223)
    assert await counters() == {}


async def test_one_concurrent_claim_and_testers_excluded(student, monkeypatch):
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", "111,222")
    results = await asyncio.gather(*(ai_usage.hint(222, "show", count=False) for _ in range(3)))
    assert results.count(True) == 1
    with TestClient(app) as c:
        assert c.post("/api/v1/my-ai/hint", headers=student, json={"event": "open"}).json()["ok"]
    assert await counters() == {}


@pytest.mark.parametrize("offset,expected", [(1, 1), (7, 1), (8, 0)])
async def test_mcp_activity_counts_only_real_connections_and_second_day(student, offset, expected):
    code = await ai_connections.issue(222, "claude", "callback", "challenge", "study.read")
    token = await ai_connections.exchange("claude", code, "callback", "challenge", excluded=frozenset())
    grant = await ai_connections.grant(token=token["access_token"])
    assert not await ai_connect.offer_hint(222)
    for day in [20, 20, 20 + offset, 21 + offset]:
        await ai_usage.tool_success(grant, day=day)
    with TestClient(app) as c:
        for _ in range(2):
            assert c.delete("/api/v1/my-ai/claude", headers=student).is_success
    totals = await counters()
    assert totals.pop("repeat_week", 0) == expected
    assert totals == {"connected": 1, "first_tool": 1, "revoked": 1}
    assert not await ai_connect.offer_hint(222)
    await ai_usage.tool_success(grant, day=23)
    assert (await counters())["first_tool"] == 1

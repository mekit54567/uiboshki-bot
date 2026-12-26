"""Изолированное ревью: доставка ДЗ, статус СДО и синтетическая нагрузка."""
import asyncio

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import SendDocument
from fastapi import FastAPI


@pytest.mark.asyncio
@pytest.mark.parametrize("case,expected", [
    ("ok", 200), ("missing", 404), ("chat", 403), ("blocked", 403),
    ("bad_file", 502), ("network", 502), ("photo", 200), ("local", 400),
])
async def test_homework_send_boundary(monkeypatch, case, expected):
    from kapibara.core import ratelimit
    from kapibara.features.groups import context
    from webapp import deps
    from webapp.routes.deadlines import router

    item = {"id": 7, "subject": "Тест", "content": "", "file_id": "synthetic",
            "file_type": "photo" if case == "photo" else "document"}

    async def homework(_limit):
        return [] if case == "missing" else [item]

    class FakeBot:
        async def send_photo(self, *args, **kwargs):
            return True

        async def send_document(self, *args, **kwargs):
            method = SendDocument(chat_id=222, document="synthetic")
            if case == "chat":
                raise TelegramBadRequest(method, "Bad Request: chat not found")
            if case == "blocked":
                raise TelegramForbiddenError(method, "Forbidden: bot was blocked by the user")
            if case == "bad_file":
                raise TelegramBadRequest(method, "Bad Request: wrong file identifier")
            if case == "network":
                raise TelegramNetworkError(method, "network failure")
            return True

    monkeypatch.setattr(context, "list_homework", homework)
    monkeypatch.setattr(deps, "tg_bot", lambda: FakeBot())
    monkeypatch.setattr(ratelimit, "allow", lambda *_: True)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[deps.get_current_user] = lambda: {"id": -10_000_000_000 if case == "local" else 222}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/homework/7/send")
    assert response.status_code == expected
    if expected == 200:
        assert response.json() == {"ok": True}
    else:
        assert response.json()["detail"] and "synthetic" not in response.text


@pytest.mark.asyncio
async def test_cookie_status_does_not_claim_alive_on_failure(db, monkeypatch):
    from kapibara.core import config
    from kapibara.ops import health
    monkeypatch.setattr(config, "SDO_SESSION_COOKIE", "test")
    assert "Кука жива" not in await health.report()
    for reason in ("СДО не ответил — про куку не знаю", "СДО не пустил — кука протухла"):
        await health.note("sdo_cookie", False, reason)
        report = await health.report()
        assert "⚠️ Проверка куки СДО" in report and reason in report
        assert "Кука жива" not in report
    await health.note("sdo_cookie", True)
    assert "✅ Кука жива" in await health.report()


@pytest.mark.asyncio
async def test_bot_synthetic_concurrency(monkeypatch):
    from aiogram import Bot, Dispatcher
    from aiogram.types import Chat, Message, Update, User
    from handlers import start
    from tests.test_deadlines_routing import FakeSession
    monkeypatch.setattr(start, "webapp_keyboard", lambda: None)
    bot = Bot(token="123456:TEST-TOKEN-NOT-REAL-AAAAAAAAAAAAAAAAAAA", session=FakeSession())
    dp = Dispatcher()
    dp.include_router(start.router)
    updates = [Update(update_id=i, message=Message(message_id=i + 1, date=0,
               chat=Chat(id=1000 + i, type="private"),
               from_user=User(id=1000 + i, is_bot=False, first_name="Тест"), text="/app"))
               for i in range(120)]
    try:
        await asyncio.wait_for(asyncio.gather(*(dp.feed_update(bot, update) for update in updates)), 30)
        assert len(bot.session.sent_texts) == 120
        assert len({chat for chat, _ in bot.session.sent_texts}) == 120
    finally:
        start.router._parent_router = None
        await bot.session.close()


@pytest.mark.asyncio
async def test_lecture_search_synthetic_concurrency(db, monkeypatch):
    from kapibara.features.ai import semantic_index as si, semantic_search as ss
    monkeypatch.setattr(si, "VEC_OK", False)  # без внешних моделей и сети, проверка FTS
    total = 0
    for i in range(10):
        fid = await db.add_file(f"Учебная лекция {i}", "Анализ данных", f"fake-{i}", f"{i}.txt", 1)
        text = "\n\n".join(f"Регрессия и коэффициенты. {'Текст модели. ' * 70} Фрагмент {j}." for j in range(30))
        total += await si.index_file(fid, file_name=f"{i}.txt", text=text)
    assert total >= 200
    results = await asyncio.wait_for(asyncio.gather(*(ss.search("регрессия коэффициенты") for _ in range(24))), 90)
    assert all(result and all(hit["subject"] == "Анализ данных" for hit in result) for result in results)


@pytest.mark.asyncio
async def test_morning_broadcast_continues_after_telegram_refusals(monkeypatch):
    from aiogram.methods import SendMessage
    import database
    from database import inbox
    from kapibara.features.groups import optional_subjects
    from kapibara.features.notifications import delivery, prefs
    from kapibara.jobs import scheduler

    async def nothing(*_args, **_kwargs):
        return None

    async def all_users():
        return list(range(1000, 1028))

    async def raw_of(_gid):
        return None, None

    async def group_raws():
        return raw_of

    async def preferences(_uid):
        return {**prefs.merge(None), "weather": False, "campus": False, "skip_empty": False}

    async def schedule(_gid):
        return "Синтетическое расписание"

    async def get_user(_uid):
        return None

    async def push(*_args, **_kwargs):
        return 0

    paced = []

    async def pace():
        paced.append(True)

    class FakeBot:
        def __init__(self):
            self.attempted = []
            self.delivered = []

        async def send_message(self, uid, *_args, **_kwargs):
            self.attempted.append(uid)
            method = SendMessage(chat_id=uid, text="test")
            if uid < 1021:
                raise TelegramForbiddenError(method, "blocked")
            if uid < 1027:
                raise TelegramBadRequest(method, "chat not found")
            self.delivered.append(uid)

    monkeypatch.setattr(scheduler, "get_all_subscribed_users", all_users)
    monkeypatch.setattr(scheduler, "_group_raws", group_raws)
    monkeypatch.setattr(scheduler, "get_today_schedule", schedule)
    monkeypatch.setattr(scheduler, "pace", pace)
    monkeypatch.setattr(database, "get_user_group", nothing)
    monkeypatch.setattr(database, "get_user", get_user)
    monkeypatch.setattr(inbox, "add", nothing)
    monkeypatch.setattr(optional_subjects, "apply_for", nothing)
    monkeypatch.setattr(prefs, "get", preferences)
    monkeypatch.setattr(prefs, "allowed", lambda *_: True)
    monkeypatch.setattr(prefs, "quiet_now", lambda *_: False)
    monkeypatch.setattr(delivery, "push", push)
    bot = FakeBot()
    await scheduler.send_morning_schedule(bot)
    assert bot.attempted == list(range(1000, 1028))
    assert bot.delivered == [1027]
    assert len(paced) == len(bot.attempted)

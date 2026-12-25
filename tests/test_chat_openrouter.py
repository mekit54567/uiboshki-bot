"""Восемь запросов к /api/v1/chat через временную SQLite и штатные лимиты."""
import asyncio
import base64
import io
import json
import os
import math
import time
from dataclasses import dataclass
import re

import httpx
from PIL import Image, ImageDraw
import pytest

from kapibara.features.ai import gemini, solver
from tests.test_builtin_chat_qa import ICS, OOP, OPD, user
from tests.test_chat_file_memory import _client


def attachment(name, mime, data):
    return {"name": name, "mime": mime, "data": base64.b64encode(data).decode()}


@dataclass
class Run:
    size: int
    live: bool
    api: int = 0
    provider: int = 0
    stopped: int = 0
    marker: str = ""
    expected: str = ""

    stages: tuple[str, ...] = ()
    completed: int = 0

    def finish(self):
        assert not self.stopped and self.completed == len(self.stages)

    def begin(self, expected, marker, *, stages=("generate",)):
        self.finish()
        assert stages in ((), ("generate",), ("classify",), ("classify", "generate"))
        self.stages, self.completed = stages, 0
        assert not self.stopped and self.api < self.size
        if self.live and self.api:
            time.sleep(5)
        self.api += 1
        self.expected, self.marker = expected, marker
        print(f"chat_api={self.api} model_calls={self.provider} live={self.live}", flush=True)

    async def request(self, request):
        assert not self.stopped and self.completed < len(self.stages), "повторная отправка заблокирована"
        assert str(request.url) == gemini.OPENROUTER_URL
        payload = json.loads(request.content)
        # Условие теста известно заранее: среди восьми разных запросов только одно фото.
        assert payload["model"] == (gemini.AI_VISION_MODEL if self.marker == "data:image/png;base64,"
                                    else gemini.AI_SPARE_MODEL)
        from kapibara.features.ai.intent import SYSTEM_PROMPT
        messages = payload["messages"]
        stage = "classify" if any(isinstance(m, dict) and m.get("role") == "system" and
                                  m.get("content") == SYSTEM_PROMPT for m in messages) else "generate"
        assert stage == self.stages[self.completed], f"Неожиданный этап {stage}"
        assert self.marker in json.dumps(messages, ensure_ascii=False)
        if self.live and self.completed:
            await asyncio.sleep(5)
        self.completed += 1
        self.provider += 1
        print(f"chat_api={self.api} model_calls={self.provider} live={self.live}", flush=True)

    async def response(self, response):
        if response.status_code in (401, 429):
            self.stopped = response.status_code
            raise AssertionError(f"OpenRouter HTTP {self.stopped}: прогон остановлен")
        if self.live and response.is_success:
            await response.aread()
            body = response.json()
            print(json.dumps({"chat_api": self.api, "model_call": self.provider,
                              "generation_id": body.get("id"), "provider": body.get("provider"),
                              "cost_usd": (body.get("usage") or {}).get("cost")}), flush=True)


async def verify_credit(client, key):
    response = await client.get("https://openrouter.ai/api/v1/key",
                                headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 200, f"Проверка лимита ключа: HTTP {response.status_code}"
    metadata = response.json()["data"]
    for field in ("limit", "limit_remaining"):
        amount = metadata.get(field)
        assert type(amount) in (int, float) and math.isfinite(amount) and amount > 0, (
            f"Для тестового ключа нужен положительный конечный {field}")


async def prepare(db, monkeypatch, *, live, size):
    key = os.getenv("CAPY_QA_OPENROUTER_KEY") if live else "synthetic"
    if not key:
        pytest.fail("Для живой проверки нужен CAPY_QA_OPENROUTER_KEY тестового проекта")
    monkeypatch.setattr(gemini, "OPENROUTER_API_KEY", key)
    from kapibara.core.config import openrouter_models
    text_model, vision_model = openrouter_models()
    monkeypatch.setattr(gemini, "AI_SPARE_MODEL", text_model)
    monkeypatch.setattr(gemini, "AI_VISION_MODEL", vision_model)
    monkeypatch.setattr(gemini, "GEMINI_API_KEY", "")
    monkeypatch.setattr(solver, "DEEPSEEK_API_KEY", "synthetic")
    monkeypatch.setenv("EMBED_PROVIDER", "rubert-mini-frida")
    from kapibara.core.utils import today_msk
    from kapibara.features.schedule import parser

    async def calendar(_user_id):
        return ICS

    monkeypatch.setattr(parser, "raw_for_user", calendar)
    await db.set_subscription_until(222, today_msk().isoformat(), source="qa")
    from kapibara.features.ai import quota
    allowance = await quota.left(222)
    assert allowance and allowance["left"] >= size, "Недостаточно тестовой квоты чата"
    make_client = gemini.net.client
    if live:
        async with make_client(timeout=15, follow_redirects=False) as check:
            await verify_credit(check, key)
    run = Run(size, live)

    def make_transport(**kw):
        kw["event_hooks"] = {"request": [run.request], "response": [run.response]}
        if not live:
            def reply(request):
                return httpx.Response(200, json={"choices": [{"message": {"content": run.expected}}]})
            kw["transport"] = httpx.MockTransport(reply)
        return make_client(**kw)

    monkeypatch.setattr(gemini.net, "client", make_transport)
    return run


async def exercise(db, monkeypatch, live=False):
    run = await prepare(db, monkeypatch, live=live, size=8)
    client, headers = _client(monkeypatch)

    def ask(prompt, expected, marker, *, history=(), **kwargs):
        run.begin(expected, marker)
        response = client.post("/api/v1/chat", headers=headers, json={
            "history": [*history, user(prompt)], **kwargs,
        })
        assert response.status_code == 200, response.text
        result = response.json()
        run.finish()
        assert re.search(rf"(?<!\w){re.escape(expected)}(?!\w)", result["content"], re.I), result
        return result

    ask("Сколько будет 13 умножить на 17? Ответь числом.", "221", "13")
    ask("Какое слово я только что назвал?", "Василёк", "Василёк",
        history=[user("Запомни слово Василёк."), {"role": "assistant", "content": "Запомнил."}])
    txt = attachment("box.txt", "text/plain", b"Box ID is PINE-813.")
    doc = ask("Какой ID у ящика?", "PINE-813", "PINE-813", attachment=txt)
    ask("Повтори только номер из ID.", "813", "PINE-813", history=[
        user(doc["file_text"]), {"role": "assistant", "content": doc["content"]}])
    canvas = Image.new("RGB", (400, 140), "white")
    ImageDraw.Draw(canvas).text((24, 30), "5729", font_size=64, fill="black")
    png = io.BytesIO()
    canvas.save(png, format="PNG")
    ask("Назови четыре цифры на картинке.", "5729", "data:image/png;base64,",
        attachment=attachment("card.png", "image/png", png.getvalue()))
    ask("Вычисли остаток от деления 53 на 7. Ответь одной цифрой.", "4", "53")
    for course, word in ((OOP, "OLIVE-47"), (OPD, "COBALT-35")):
        fid = await db.add_file("Лекция 8. Материал", course, word, "8.pdf", 1)
        await db.save_file_text(fid, "Код примера в этой лекции: " + word)
    for course, stale, word in ((OOP, OPD, "OLIVE-47"), (OPD, OOP, "COBALT-35")):
        ask(f"Какой код примера в лекции 8 по предмету {course}? Приведи код и ссылку [1].",
            word, word, subject=stale)


@pytest.mark.asyncio
async def test_chat_openrouter_only(db, monkeypatch):
    await exercise(db, monkeypatch)
    from kapibara.features.ai import quota
    # Семь текстовых обращений и фото расходуют восемь вопросов одной квоты.
    remaining = await quota.left(222)
    assert remaining and remaining["limit"] - remaining["left"] == 8

@pytest.mark.asyncio
async def test_lecture_solver_and_intent_without_gemini(monkeypatch):
    from kapibara.features.ai.intent import classify_intent

    monkeypatch.setattr(gemini, "GEMINI_API_KEY", "")
    monkeypatch.setattr(gemini, "OPENROUTER_API_KEY", "synthetic")
    monkeypatch.setattr(gemini, "AI_SPARE_MODEL", "test/model")
    requests = []

    def respond(request):
        assert str(request.url) == gemini.OPENROUTER_URL
        payload = json.loads(request.content)
        assert payload["model"] == "test/model"
        requests.append(payload["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "schedule_today"}}]})

    monkeypatch.setattr(gemini.net, "client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kw))
    await gemini.solve_with_lecture_context("Поясни термин", OOP, "QA-LECTURE")
    assert "QA-LECTURE" in str(requests[0])
    assert await classify_intent("Какие пары сегодня?") == "schedule_today"
    assert len(requests) == 2


@pytest.mark.parametrize("status", [401, 429])
@pytest.mark.asyncio
async def test_live_runner_stops_after_provider_rejection(status):
    run = Run(size=8, live=True)
    run.begin("answer", "question")
    request = httpx.Request("POST", gemini.OPENROUTER_URL,
                            json={"model": gemini.AI_SPARE_MODEL, "messages": ["question"]})
    await run.request(request)
    with pytest.raises(AssertionError, match=str(status)):
        await run.response(httpx.Response(status))
    with pytest.raises(AssertionError):
        await run.request(request)
    with pytest.raises(AssertionError):
        run.begin("next", "question")
    assert run.api == run.provider == 1


def test_live_runner_spaces_requests(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    run = Run(size=2, live=True)
    run.begin("one", "1", stages=())
    run.begin("two", "2")
    assert sleeps == [5]


@pytest.mark.parametrize("remaining", [None, 0, -1, "1", float("inf")])
@pytest.mark.asyncio
async def test_preflight_refuses_missing_or_empty_limit(remaining):
    def metadata(request):
        assert request.method == "GET" and request.url.path == "/api/v1/key"
        data = {"limit": 1, "limit_remaining": remaining}
        return httpx.Response(200, content=json.dumps({"data": data}).encode())
    async with httpx.AsyncClient(transport=httpx.MockTransport(metadata)) as client:
        with pytest.raises(AssertionError, match="limit_remaining"):
            await verify_credit(client, "synthetic")


@pytest.mark.asyncio
async def test_local_and_two_stage_requests_have_independent_counts():
    from kapibara.features.ai.intent import SYSTEM_PROMPT

    run = Run(size=2, live=False)
    run.begin("локальное расписание", "", stages=())
    run.finish()
    run.begin("ответ", "вопрос", stages=("classify", "generate"))
    for prompt in (SYSTEM_PROMPT, "Ты помогаешь студенту."):
        request = httpx.Request("POST", gemini.OPENROUTER_URL, json={
            "model": gemini.AI_SPARE_MODEL,
            "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": "вопрос"}],
        })
        await run.request(request)
        if prompt == SYSTEM_PROMPT:
            with pytest.raises(AssertionError):
                await run.request(request)
    run.finish()
    assert run.api == 2 and run.provider == 2

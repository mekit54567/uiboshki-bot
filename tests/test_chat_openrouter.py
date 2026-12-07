"""Восемь запросов к /api/v1/chat через временную SQLite и штатные лимиты."""
import base64
import io
import json
import os
import re

import httpx
from PIL import Image, ImageDraw
import pytest

from kapibara.features.ai import gemini, solver
from tests.test_builtin_chat_qa import ICS, OOP, OPD, user
from tests.test_chat_file_memory import _client


def attachment(name, mime, data):
    return {"name": name, "mime": mime, "data": base64.b64encode(data).decode()}


async def exercise(db, monkeypatch, live=False):
    key = os.getenv("CAPY_QA_OPENROUTER_KEY") if live else "synthetic"
    if not key:
        pytest.fail("Для живой проверки нужен CAPY_QA_OPENROUTER_KEY тестового проекта")
    monkeypatch.setattr(gemini, "OPENROUTER_API_KEY", key)
    monkeypatch.setattr(gemini, "AI_SPARE_MODEL", os.getenv("AI_SPARE_MODEL") or "inclusionai/ling-3.0-flash-vl")
    monkeypatch.setattr(gemini, "GEMINI_API_KEY", "")
    monkeypatch.setattr(solver, "DEEPSEEK_API_KEY", "synthetic")
    monkeypatch.setenv("EMBED_PROVIDER", "rubert-mini-frida")
    from kapibara.core.utils import today_msk
    from kapibara.features.schedule import parser

    async def calendar(_user_id):
        return ICS

    monkeypatch.setattr(parser, "raw_for_user", calendar)
    await db.set_subscription_until(222, today_msk().isoformat(), source="qa")
    client, headers = _client(monkeypatch)
    current = {}
    observed = []
    make_client = gemini.net.client

    async def check_request(request):
        assert str(request.url) == gemini.OPENROUTER_URL
        payload = json.loads(request.content)
        assert payload["model"] == gemini.AI_SPARE_MODEL
        messages = json.dumps(payload["messages"], ensure_ascii=False)
        assert current["marker"] in messages
        observed.append(payload["model"])

    def make_transport(**kw):
        kw["event_hooks"] = {"request": [check_request]}
        if not live:
            def reply(request):
                return httpx.Response(200, json={"choices": [{"message": {"content": current["answer"]}}]})
            kw["transport"] = httpx.MockTransport(reply)
        return make_client(**kw)

    monkeypatch.setattr(gemini.net, "client", make_transport)
    def ask(prompt, expected, marker, *, history=(), **kwargs):
        current.update(answer=expected, marker=marker)
        observed.clear()
        response = client.post("/api/v1/chat", headers=headers, json={
            "history": [*history, user(prompt)], **kwargs,
        })
        assert response.status_code == 200, response.text
        result = response.json()
        assert observed and re.search(rf"(?<!\w){re.escape(expected)}(?!\w)", result["content"], re.I), result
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

import logging
import traceback

import httpx
import pytest

from kapibara.features.ai import gemini


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "embed"])
async def test_provider_error_body_is_not_diagnostic(monkeypatch, caplog, operation):
    marker = "SYNTHETIC_QUESTION_PHOTO_KEY"
    def respond(request):
        return httpx.Response(400, json={"error": {"message": marker}})
    monkeypatch.setattr(gemini.net, "client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(gemini, "GEMINI_API_KEY", "synthetic-key")
    with caplog.at_level(logging.WARNING), pytest.raises(gemini.GeminiError) as exc:
        if operation == "generate":
            await gemini._generate_once("model", {"contents": []}, 1, True)
        else:
            await gemini.embed(["synthetic query"])
    assert marker not in caplog.text
    assert marker not in str(exc.value)
    assert "HTTP 400" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    {"promptFeedback": {"reason": "SYNTHETIC_PRIVATE"}},
    {"candidates": [{"content": {"parts": []}, "finishReason": "SYNTHETIC_PRIVATE"}]},
])
async def test_empty_provider_answer_does_not_expose_untrusted_fields(monkeypatch, response):
    monkeypatch.setattr(gemini.net, "client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=response)), **kw))
    with pytest.raises(gemini.GeminiError) as exc:
        await gemini._generate_once("model", {"contents": []}, 1, True)
    assert "SYNTHETIC_PRIVATE" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "embed", "openrouter"])
async def test_transport_exception_is_not_in_traceback(monkeypatch, operation):
    def respond(request):
        raise httpx.ConnectError("SYNTHETIC_PRIVATE", request=request)
    monkeypatch.setattr(gemini.net, "client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(gemini, "GEMINI_API_KEY", "synthetic-key")
    with pytest.raises(gemini.GeminiError) as exc:
        if operation == "generate":
            await gemini._generate_once("model", {"contents": []}, 1, True)
        elif operation == "embed":
            await gemini.embed(["synthetic query"])
        else:
            await gemini._openrouter_once([], None, {}, 1, True, model="model")
    assert "SYNTHETIC_PRIVATE" not in "".join(traceback.format_exception(exc.value))


@pytest.mark.asyncio
async def test_long_lecture_question_reaches_text_model(monkeypatch):
    import json

    seen = []
    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ответ"}}]})
    async def ling_first():
        return True
    monkeypatch.setattr(gemini.net, "client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(gemini, "ling_first", ling_first)
    monkeypatch.setattr(gemini, "GEMINI_API_KEY", "synthetic")
    monkeypatch.setattr(gemini, "OPENROUTER_API_KEY", "synthetic")
    monkeypatch.setattr(gemini, "AI_SPARE_MODEL", "test/text")
    question = "Синтетическое задание. " * 5000
    assert await gemini.solve_with_lecture_context(question, "Предмет", "Текст лекции") == "ответ"
    assert seen[0]["model"] == "test/text"
    assert question in seen[0]["messages"][-1]["content"]
    assert "Текст лекции" in seen[0]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_retry_after_transport_failure(monkeypatch):
    from kapibara.features.ai import solver

    calls = []
    def respond(request):
        calls.append(request.url.host)
        if len(calls) == 1:
            raise httpx.ReadTimeout("synthetic", request=request)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "готово"}]}}]})
    monkeypatch.setattr(gemini.net, "client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(gemini, "GEMINI_API_KEY", "synthetic")
    monkeypatch.setattr(gemini, "OPENROUTER_API_KEY", "")
    monkeypatch.setattr(gemini, "AI_SPARE_MODEL", "")
    monkeypatch.setattr(gemini, "GEMINI_FALLBACK_MODELS", [])
    monkeypatch.setattr(solver, "RETRY_DELAY", 0)
    assert await solver.solve_text("Сколько будет два плюс два?") == "готово"
    assert len(calls) == 2

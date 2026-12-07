"""Отдельный прогон с весами RuBERT: python -m pytest -s tests/local_frida_chat.py."""
from collections import OrderedDict

import pytest

from kapibara.features.ai import embedder, semantic_index as index, semantic_search as search, solver
from kapibara.features.schedule import parser
from tests.test_builtin_chat_qa import ICS, ask
from tests.test_chat_file_memory import _client
from tests.test_semantic_search import pptx_bytes


@pytest.mark.asyncio
async def test_paraphrase_returns_cited_slide(db, monkeypatch):
    course = "Финансы"
    title = "Семинар А"
    query = "Как привести завтрашние доходы к сегодняшним ценам?"
    monkeypatch.setenv("EMBED_PROVIDER", "rubert-mini-frida")
    monkeypatch.setattr(search, "_qcache", OrderedDict())
    docs = [
        (course, title, "Дисконтирование денежных потоков определяет текущую стоимость будущих поступлений."),
        (course, "Семинар Б", "Капитализация процентов увеличивает будущую сумму вклада за счёт начисления процентов на проценты."),
        ("Другой курс", title, "Дисконтирование денежных потоков определяет текущую стоимость будущих поступлений."),
    ]
    ids = []
    for i, (subject, name, body) in enumerate(docs):
        fid = await db.add_file(name, subject, f"qa-{i}", f"{i}.pptx", 1)
        await db.save_file_text(fid, body)
        await index.index_file(fid, pptx_bytes([body]), f"{i}.pptx")
        ids.append(fid)
    assert await search.search(query, course) == []  # FTS без векторов
    assert embedder.provider() == "rubert-mini-frida"
    assert await index.embed_pending() == 3

    # Запросный вектор впервые вычисляет сам обработчик чата.
    original = search.search
    ranked = []
    async def observe(text, subject):
        assert subject == course
        hits = await original(text, subject)
        assert text == query
        ranked.extend(hits)
        return hits

    async def cite(history, subject="", extra_system="", lectures=""):
        assert subject == course and f"[1] {course}: {title}" in lectures
        assert "Другой курс" not in lectures
        return {"content": "Дисконтирование [1].", "reasoning": ""}

    async def calendar(_):
        return ICS

    monkeypatch.setattr(parser, "raw_for_user", calendar)
    monkeypatch.setattr(search, "search", observe)
    monkeypatch.setattr(solver, "chat_with_reasoning", cite)
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, query, course)
    print([(h["title"], h["sem"], h["lex"], h["sim"]) for h in ranked])
    assert ranked[0]["file_id"] == ids[0] and ranked[0]["sem"] == 1
    assert all(h["subject"] == course and h["lex"] is None for h in ranked)
    assert [(s["id"], s["title"], s["kind"], s["page"]) for s in answer["sources"]] == [
        (ids[0], title, "слайд", 1)]

    # Дополнительная диагностика полноты поиска: улучшение модели не должно ломать тест.
    harder = "Сколько сегодня стоит рубль, который я получу через год?"
    more = await original(harder, course)
    print("Рубль через год: найденные источники", [(h["title"], h["sim"]) for h in more])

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


@pytest.mark.asyncio
async def test_discount_retrieval_with_and_without_worked_example(db, monkeypatch):
    """Сравнение двух версий одного слайда с тем же названием и теми же конкурентами."""
    from kapibara.features.lectures.picker import search_query

    monkeypatch.setenv("EMBED_PROVIDER", "rubert-mini-frida")
    monkeypatch.setattr(search, "_qcache", OrderedDict())
    course = "Финансы"
    definition = "Дисконтирование денежных потоков определяет текущую стоимость будущих поступлений."
    example = " Например, при ставке 10 процентов платёж 110 рублей спустя год эквивалентен 100 рублям сейчас: PV = FV / (1 + r)."
    docs = [
        (course, "Семинар А", definition),
        (course, "Семинар Б", "Капитализация процентов увеличивает будущую сумму вклада за счёт начисления процентов на проценты."),
        ("Валютные операции", "Семинар В", "Обмен валют. Чтобы перевести доллары в рубли, сумму умножают на курс обмена."),
    ]
    ids = []
    async def save(fid, text):
        await db.save_file_text(fid, text)
        await index.index_file(fid, pptx_bytes([text]), "qa.pptx")

    for i, (subject, title, body) in enumerate(docs):
        fid = await db.add_file(title, subject, f"qa-case-{i}", "qa.pptx", 1)
        ids.append(fid)
        await save(fid, body)

    questions = [
        "Сколько сегодня стоит рубль, который я получу через год?",
        "Как привести завтрашние доходы к сегодняшним ценам?",
        "Как пересчитать завтрашний доход в сегодняшние деньги?",
        "Как оценить деньги, которые я получу только через десять лет?",
        "Как узнать пароль от вайфая?", "Пойдёт ли завтра снег?",
        "Сколько рублей дадут за доллар сегодня?", "Сколько сейчас стоит билет на электричку?",
        "Почему проценты по вкладу сами начинают приносить проценты?",
    ]

    for with_example in (False, True):
        if with_example:
            await save(ids[0], definition + example)
        assert await index.embed_pending() == (1 if with_example else 3)
        text = definition + example if with_example else definition
        doc_vec, = await embedder.embed([text], titles=[docs[0][1]])
        query_vecs = await embedder.embed(questions, query=True)
        results = []
        for question, vector in zip(questions, query_vecs, strict=True):
            query = search_query([{"role": "user", "content": question}])
            assert query == question
            hits = await search.search(query, course)
            assert all(h["subject"] == course and h["file_id"] != ids[2] for h in hits)
            results.append([h["file_id"] for h in hits])
            cosine = sum(a*b for a, b in zip(vector, doc_vec, strict=True))
            print("с примером" if with_example else "определение", question, round(cosine, 3),
                  [(h["title"], h["sim"]) for h in hits])
        assert results[1][0] == results[2][0] == ids[0]
        assert results[4] == results[5] == []
        assert results[8][0] == ids[1]
        if with_example:
            assert results[0][0] == results[3][0] == ids[0]
        currency = await search.search(questions[6], "Валютные операции")
        assert [h["file_id"] for h in currency] == [ids[2]]

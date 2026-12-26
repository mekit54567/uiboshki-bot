"""Проверки реальных таблиц sqlite-vec и FTS на синтетических векторах без сети."""
from collections import OrderedDict
from contextvars import ContextVar

import pytest

from database import groups
from database._conn import connect
from kapibara.core import config
from kapibara.features.ai import embedder
from kapibara.features.ai import semantic_index as si
from kapibara.features.ai import semantic_search as ss

HOME, OTHER = 7301, 7302
SUBJECT = "Финансы"
LOCAL = "rubert-mini-frida"
QUERY = "окупаемость"


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(config, "HOME_GROUP_ID", HOME)
    monkeypatch.setattr(config, "GEMINI_EMBED_DIMS", 8)
    monkeypatch.setattr(ss, "_qcache", OrderedDict())
    monkeypatch.setenv("EMBED_PROVIDER", LOCAL)
    monkeypatch.delenv("EMBED_PRECOMPUTE", raising=False)
    monkeypatch.setattr(groups, "current_group", ContextVar("test_group", default=HOME))
    queries = []

    async def embed(texts, *, query=False, titles=None, p):
        if query:
            queries.extend(texts)
        # Вопрос ближе к отвлекающим фрагментам (1.0), чем к ответу (0.8).
        rest = [0.0] * (embedder.dims(p) - 2)
        return [[1.0, 0.0, *rest] if query or "помеха" in text else [0.8, 0.6, *rest] for text in texts]

    monkeypatch.setattr(embedder, "embed", embed)
    return queries


async def _lecture(db, *, group=HOME, subject=SUBJECT, distractors=0, source=None):
    text = "помеха" if distractors else "Дисконтирование потоков"
    fid = await db.add_file(text, subject, "synthetic", "lesson.pdf", 1, group_id=group, source=source)
    pages = [part for n in range(distractors or 1) for part in (f"{text} {n}", "")]
    assert await si.index_file(fid, pdf_pages=pages) == (distractors or 1)
    assert await si.embed_pending(max_batches=100, pause=0) == (distractors or 1)
    return fid


async def test_question_text_does_not_enter_search_log(db, model, caplog):
    fid = await _lecture(db)
    with caplog.at_level("INFO", logger=ss.logger.name):
        hits = await ss.search(QUERY)
    assert [row["file_id"] for row in hits] == [fid]
    assert any("лучший косинус" in row.message for row in caplog.records)
    assert QUERY not in caplog.text


async def _expect_semantic_result(fid, subject=""):
    hits = await ss.search(QUERY, subject)
    assert [row["file_id"] for row in hits] == [fid]
    assert hits[0]["sem"] == 1 and hits[0]["lex"] is None
    assert hits[0]["sim"] == pytest.approx(0.8)
    context, sources = ss.build_context(hits)
    assert "помеха" not in context and [s["id"] for s in sources] == [fid]


@pytest.mark.parametrize("provider", [LOCAL, embedder.GEMINI])
@pytest.mark.parametrize("subject", ["", SUBJECT])
async def test_other_groups_cannot_displace_the_only_relevant_lecture(db, model, monkeypatch, provider, subject):
    monkeypatch.setenv("EMBED_PROVIDER", provider)
    fid = await _lecture(db)
    await _expect_semantic_result(fid, subject)
    await _lecture(db, group=OTHER, distractors=200)
    await _expect_semantic_result(fid, subject)
    assert model == [QUERY]  # ограничение по группе не требует повторно считать вектор


async def test_other_subject_cannot_fill_the_candidate_pool(db, model):
    fid = await _lecture(db)
    await _lecture(db, subject="Статистика", distractors=200)
    await _expect_semantic_result(fid, SUBJECT)


async def test_restricted_materials_are_visible_only_when_enabled(db, model):
    fid = await _lecture(db)
    hidden = await _lecture(db, source=f"sdo:group:{HOME}:20:sdo:30", distractors=200)
    await _expect_semantic_result(fid)
    hits = await ss.search(QUERY, include_sdo=True)
    assert hits and {row["file_id"] for row in hits} == {hidden}
    groups.current_group.set(OTHER)
    assert not await ss.search(QUERY, include_sdo=True)


async def test_same_question_respects_grant_and_revocation_without_reindex(db, model):
    fid = await _lecture(db, group=OTHER)
    assert not await ss.search(QUERY)
    async with connect() as db_conn:
        await db_conn.execute("INSERT INTO file_groups (file_id, group_id) VALUES (?, ?)", (fid, HOME))
        await db_conn.commit()
        await _expect_semantic_result(fid)
        await db_conn.execute("DELETE FROM file_groups WHERE file_id=? AND group_id=?", (fid, HOME))
        await db_conn.commit()
    assert not await ss.search(QUERY)
    groups.current_group.set(OTHER)
    await _expect_semantic_result(fid)
    assert model == [QUERY]


async def test_network_failure_falls_back_to_permitted_text_then_retries(db, model, monkeypatch):
    fid = await _lecture(db)
    await _lecture(db, group=OTHER)
    real = embedder.embed

    async def unavailable(*args, **kwargs):
        raise embedder.EmbedError("network")

    monkeypatch.setattr(embedder, "embed", unavailable)
    hits = await ss.search("дисконтирование")
    assert [row["file_id"] for row in hits] == [fid] and hits[0]["sem"] is None
    assert not await ss.search(QUERY)
    monkeypatch.setattr(embedder, "embed", real)
    await _expect_semantic_result(fid)
    assert model == [QUERY]


async def test_api_uses_current_group_across_vector_blocks_and_deletion(db, model, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.test_webapp_home import BOT_TOKEN, _make_init_data
    from webapp import server

    monkeypatch.setattr(server.deps, "BOT_TOKEN", BOT_TOKEN)
    await db.upsert_user(222, "", "")
    await db.set_user_group(222, HOME)
    # Вектор нужной лекции за первой тысячей строк. Ищем без общих слов.
    other = await _lecture(db, group=OTHER, distractors=1200)
    own = await _lecture(db, source=f"sdo:group:{HOME}:20:sdo:30")
    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data(user={"id": 222, "first_name": "Тест"})}

    def lookup():
        response = client.get("/api/v1/lecture-search", params={"q": QUERY}, headers=headers)
        assert response.status_code == 200 and response.json()["ready"]
        return response.json()["items"]

    hits = lookup()
    assert [row["file_id"] for row in hits] == [own]
    assert hits[0]["page"] == 1 and "Дисконтирование" in hits[0]["snippet"]
    await db.set_user_group(222, OTHER)
    assert {row["file_id"] for row in lookup()} == {other}
    await db.delete_file(other)  # в индексе фрагменты ещё остались
    assert lookup() == []
    await db.set_user_group(222, HOME)
    assert [row["file_id"] for row in lookup()] == [own]
    assert model == [QUERY]


async def test_without_vector_extension_search_uses_group_filtered_fts(db, model, monkeypatch):
    monkeypatch.setattr(si, "VEC_OK", False)
    for gid in (HOME, OTHER):
        fid = await db.add_file("Практика", SUBJECT, "synthetic", "notes.txt", 1, group_id=gid)
        assert await si.index_file(fid, text="Потоки платежей") == 1
    groups.current_group.set(OTHER)
    hits = await ss.search("платежей")
    assert [row["file_id"] for row in hits] == [fid]
    assert hits[0]["lex"] == 1 and hits[0]["sem"] is None
    assert not model

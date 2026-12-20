"""Импорт PDF и одновременная работа напоминаний без сети."""
import asyncio
import io
import json
import logging
import subprocess
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from reportlab.pdfgen.canvas import Canvas

from database import groups, sdo_materials
from kapibara.features.ai import semantic_index as si
from kapibara.features.lectures import extract, pdf_text, storage
from kapibara.features.lectures.text import extract_and_save
from kapibara.features.schedule.hidden import HIDE
from kapibara.features.sdo import materials
from tests.test_sdo_group_materials import COURSE, GROUP, GROUP_NAME, _student


def _spaced_pdf():
    out = io.BytesIO()
    doc = Canvas(out, invariant=True)
    for line in ("", "Alpha", "", "Beta", ""):
        if line:
            doc.drawString(20, 150, line)
        doc.showPage()
    doc.save()
    return out.getvalue()


async def test_page_numbers_survive_index_rebuild_without_pdf(db, monkeypatch):
    """Файл СДО после синхронизации больше не требуется для первой нарезки или её повтора."""
    await groups.upsert_group(GROUP, GROUP_NAME)
    await _student(db, 101, connected=True)
    generation = (await db.get_sdo_session(101))["link_generation"]
    await sdo_materials.grant_course_proof(101, GROUP, generation, COURSE)
    monkeypatch.setattr(materials, "_download", AsyncMock(return_value=(_spaced_pdf(), "test.pdf")))
    item = SimpleNamespace(course_id=COURSE, title="Лекция", subject="Курс", category="lecture")
    assert await materials._save(None, item, 101, GROUP, generation, "sdo:group:4321:41:sdo:22",
                                 asyncio.get_running_loop().time() + 15)
    await groups.enter(101)
    fid = (await db.get_files())[0]["id"]
    assert await db.get_file_text(fid) == "\nAlpha\n\nBeta\n"
    monkeypatch.setattr(si, "embed_pending", AsyncMock(return_value=0))
    read = AsyncMock(side_effect=AssertionError("лишнее чтение"))
    monkeypatch.setattr(storage, "read", read)
    monkeypatch.setattr(pdf_text, "read", read)
    await si.index_pending(None, max_batches=0)
    read.assert_not_called()
    async with si.open_index() as idx:
        rows = await (await idx.execute("SELECT page_from, page_to, text FROM chunks WHERE file_id=? ORDER BY id",
                                        (fid,))).fetchall()
    assert rows == [(2, 2, "Alpha"), (4, 4, "Beta")]
    await db.save_file_text(fid, "Другая редакция")
    assert not await si._saved_pages(fid)


async def test_telegram_upload_only_parses_once(db, monkeypatch):
    fid = await db.add_file("Лекция", "Курс", "telegram", "test.PDF", 1)
    bot = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(file_path="test.PDF")),
                          download_file=AsyncMock(return_value=io.BytesIO(_spaced_pdf())))
    parser = AsyncMock(wraps=pdf_text.read)
    monkeypatch.setattr(pdf_text, "read", parser)
    assert await extract_and_save(bot, fid, "telegram", "test.PDF")
    assert parser.await_count == 1
    assert (await si._saved_pages(fid)) == ["", "Alpha", "", "Beta", ""]


async def test_legacy_pdf_download_still_works(db, monkeypatch):
    """Старые строки без меток страниц можно доиндексировать по исходнику."""
    ref = await storage.save(_spaced_pdf())
    fid = await db.add_file("Лекция", "Курс", ref, "old.pdf", 1)
    await db.save_file_text(fid, "Alpha Beta")
    monkeypatch.setattr(si, "embed_pending", AsyncMock(return_value=0))
    await si.index_pending(None, max_batches=0)
    async with si.open_index() as idx:
        spans = await (await idx.execute("SELECT page_from FROM chunks WHERE file_id=? ORDER BY id", (fid,))).fetchall()
    assert spans == [(2,), (4,)]


def test_bad_page_offsets_fall_back():
    for value in (None, "", "bad", "null", "[100]", "[-1]", "[false]", "[1, 1]", "[0,2]", '{"n":3}'):
        assert extract.Document("abc", value).pages() == []
    assert extract.Document("a\nb", "[1,1]").pages() == ["a", "b"]


def test_broken_font_cannot_interrupt_sqlite():
    assert pdf_text._clean("А\ud800Б\udc00В\x00Г") == "А\ufffdБ\ufffdВ\ufffdГ"
    assert pdf_text._clean("\ud83d\udcda") == "📚"


def test_repeated_cmap_has_one_safe_record_per_file(monkeypatch, caplog):
    """Пример и число сохраняются, журнал бота не заполняется одним документом."""
    record = logging.LogRecord("pypdf._cmap", logging.ERROR, "", 0,
                               "Advanced encoding /SymbolSetEncoding not implemented yet", (), None)
    counter = pdf_text._EncodingCount()
    for _ in range(711 * 3):
        counter.emit(record)
    assert counter.symbol and counter.total == 2133

    def execute(args, **kw):
        assert kw["env"] == {} and kw["timeout"] == pdf_text.TIMEOUT
        assert "-IB" in args and "lecture text" not in str(args)
        return SimpleNamespace(stdout=json.dumps([["lecture text"], counter.total, counter.symbol]).encode())

    monkeypatch.setattr(pdf_text.subprocess, "run", execute)
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            assert pdf_text.pages_of(b"lecture text") == ["lecture text"]
    assert caplog.text.count("SymbolSetEncoding") == caplog.text.count("2133") == 2
    assert "lecture text" not in caplog.text


def test_empty_page_gets_second_chance(monkeypatch):
    def run(data, missing, seconds):
        if missing is None:
            return ["Alpha", "", "", "Beta"]
        assert missing == [1, 2] and 0 < seconds <= 5
        return ["Recovered", ""]

    monkeypatch.setattr(pdf_text, "_run", run)
    assert pdf_text.pages_of(b"test") == ["Alpha", "Recovered", "", "Beta"]


def test_partial_results_survive_fallback_failure(monkeypatch):
    def run(data, missing, seconds):
        if missing is None:
            return ["Alpha", "", "Beta"]
        raise subprocess.TimeoutExpired("test", 5)

    monkeypatch.setattr(pdf_text, "_run", run)
    assert pdf_text.pages_of(b"test") == ["Alpha", "", "Beta"]


async def test_busy_worker_defers_group_import(monkeypatch):
    monkeypatch.setattr(pdf_text, "_slots", threading.BoundedSemaphore(0))
    with pytest.raises(TimeoutError):
        await extract.read_document(b"test", "example.pdf", retry_busy=True)
    assert await pdf_text.read(b"test") == []


def test_timeout_leaves_no_text(monkeypatch, caplog):
    def expire(*args, **kw):
        raise subprocess.TimeoutExpired("private", 1)

    monkeypatch.setattr(pdf_text.subprocess, "run", expire)
    assert pdf_text.pages_of(b"test") == []
    assert "TimeoutExpired" in caplog.text and "private" not in caplog.text


async def test_reminders_keep_subject_filter_off_loop(monkeypatch):
    import database
    from kapibara.core import config
    from kapibara.jobs import scheduler

    seen = []
    caller = threading.get_ident()

    def parse(raw, day):
        seen.append((threading.get_ident(), HIDE.get()))
        return [{"time_start": datetime.now(scheduler.TZ) + timedelta(minutes=10)}]

    monkeypatch.setattr(scheduler, "parse_events_for_date", parse)
    monkeypatch.setattr(scheduler, "fetch_schedule_raw", AsyncMock(return_value=b"ical"))
    monkeypatch.setattr(config, "OPTIONAL_SUBJECTS", ("Скрытый",))
    monkeypatch.setattr(database, "get_all_optional_answers", AsyncMock(return_value={}))
    monkeypatch.setattr(database, "get_reminder_users", AsyncMock(return_value=[{"user_id": 1}]))
    monkeypatch.setattr(scheduler, "_sent_reminders", set())
    from kapibara.features.notifications import prefs
    monkeypatch.setattr(prefs, "allowed", lambda *args: True)
    monkeypatch.setattr(prefs, "plan_reminders", lambda *args: [])
    token = HIDE.set(frozenset({"Свой"}))
    try:
        await scheduler.check_lesson_reminders(None)
        assert [hide for _, hide in seen] == [frozenset(), frozenset({"Скрытый"})]
        assert all(t != caller for t, _ in seen)
        assert HIDE.get() == {"Свой"}
    finally:
        HIDE.reset(token)

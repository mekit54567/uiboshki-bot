"""Независимость календаря от очереди PDF и продолжение импорта без сети."""
import asyncio
import io
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from reportlab.pdfgen.canvas import Canvas

from database import groups, sdo_materials
from kapibara.core import config
from kapibara.features.ai import semantic_index, semantic_search
from kapibara.features.lectures import pdf_text
from kapibara.features.sdo import files, materials, membership, parser
from tests.test_sdo_calendar import _event
from tests.test_sdo_group_materials import COURSE, GROUP, GROUP_NAME, OTHER_GROUP, _student


async def test_busy_pdfs_do_not_block_deadlines_or_cross_groups(db, monkeypatch):
    monkeypatch.setattr(config, "HOME_GROUP_ID", GROUP)
    monkeypatch.setattr(semantic_index, "embed_pending", AsyncMock(return_value=0))
    monkeypatch.setattr(semantic_index, "has_vectors", AsyncMock(return_value=False))
    await _student(db, 101, connected=True)
    await _student(db, 102, OTHER_GROUP)
    generation = (await db.get_sdo_session(101))["link_generation"]
    assert await sdo_materials.grant_course_proof(101, GROUP, generation, COURSE)
    known = {}
    for gid in (GROUP, OTHER_GROUP):
        fid = await db.add_file("Анализ", "Практика", "test", "test.txt", 0, group_id=gid)
        await db.save_file_text(fid, "parallellecture initial")
        known[gid] = fid
    await semantic_index.index_pending(None, max_batches=0)

    async def search(uid, gid):
        await groups.enter(uid)
        hits = await semantic_search.search("parallellecture")
        assert {hit["file_id"] for hit in hits} == {known[gid]}

    async def searches():
        await asyncio.gather(*(search(uid, gid) for _ in range(4) for uid, gid in [(101, GROUP), (102, OTHER_GROUP)]))

    await searches()  # контроль до запуска импорта
    out = io.BytesIO()
    doc = Canvas(out, invariant=True)
    for page in range(16):
        for line in range(20):
            doc.drawString(10, 20 + line * 24, f"parallellecture restrictedterm {page} {line}")
        doc.showPage()
    doc.save()
    monkeypatch.setattr(materials, "_download", AsyncMock(return_value=(out.getvalue(), "test.pdf")))
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    read = pdf_text.pages_of

    def hold(data):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(15)
        return read(data)

    monkeypatch.setattr(pdf_text, "pages_of", hold)
    monkeypatch.setattr(parser, "home_cookie", AsyncMock(return_value=("synthetic", 101)))
    monkeypatch.setattr(parser, "fetch_deadline_items", AsyncMock(
        return_value=parser.parse_calendar_events([_event(93, "Практика", "mod_assign", "due", 2)])))
    item = SimpleNamespace(course_id=COURSE, title="Лекция", subject="Курс", category="lecture")
    jobs = asyncio.gather(*(materials._save(None, item, 101, GROUP, generation,
                                           f"sdo:group:{GROUP}:{COURSE}:sdo:{mid}", loop.time() + 40)
                            for mid in range(101, 104)))
    try:
        async with asyncio.timeout(10):
            await started.wait()
            result, _ = await asyncio.gather(parser.sync_deadlines(), searches())
            assert result["added"] == 1
            assert await db.get_deadline_by_external_id("sdo:93")
            assert not jobs.done()
    finally:
        release.set()
        saved = await jobs
    assert saved == [True] * 3

    stats = await semantic_index.index_pending(None, max_files=2, max_batches=0)
    assert (stats["new_files"], stats["waiting"]) == (2, 1)
    stats = await semantic_index.index_pending(None, max_files=2, max_batches=0)
    assert (stats["new_files"], stats["waiting"]) == (1, 0)
    await searches()
    await groups.enter(102)
    assert not await semantic_search.search("restrictedterm", include_sdo=True)
    await groups.enter(101)
    hits = await semantic_search.search("restrictedterm", include_sdo=True)
    assert hits and all(1 <= hit["page_from"] <= 16 for hit in hits)
    assert not await semantic_search.search("restrictedterm")


async def test_course_rotation_skips_blocked_file_then_retries_once(db, monkeypatch):
    await groups.upsert_group(GROUP, GROUP_NAME)
    await _student(db, 101)
    await db.save_sdo_session(101, "synthetic", group={"id": GROUP, "name": GROUP_NAME})
    monkeypatch.setattr(materials, "MAX_COURSES", 1)
    monkeypatch.setattr(materials, "_next_course", {})
    monkeypatch.setattr(materials, "_retry_at", {})
    clock = [1000]
    monkeypatch.setattr(materials, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(materials.accounts, "decrypt", lambda _: "synthetic")
    monkeypatch.setattr(materials.accounts, "client_for", lambda _: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(503))))
    monkeypatch.setattr(membership, "current_user_id", AsyncMock(return_value=701))
    monkeypatch.setattr(membership, "course_group_matches", AsyncMock(return_value=True))
    courses = [{"id": n, "name": "Алгоритмы"} for n in (41, 42, 43)]
    monkeypatch.setattr(files, "list_courses", AsyncMock(return_value=courses))
    attempts = []

    async def scan(client, course, subject, approved, **kw):
        cid = course["id"]
        item = files.SdoFile(cid, subject, f"Лекция {cid}", "lecture", f"sdo:{cid}", "/unused")
        return files.SdoCourse(cid, "Курс", subject, [item]), {cid}

    async def download(client, item):
        attempts.append(item.course_id)
        if len(attempts) == 1:
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
        return b"Lecture", "lecture.txt"

    monkeypatch.setattr(materials, "_course_files", scan)
    monkeypatch.setattr(materials, "_download", download)
    assert [await materials.sync_user(101, import_files=True) for _ in range(4)] == [0, 1, 1, 0]
    assert attempts == [41, 42, 43]
    clock[0] += 1801
    assert [await materials.sync_user(101, import_files=True) for _ in range(6)] == [0, 0, 1, 0, 0, 0]
    assert attempts == [41, 42, 43, 41]
    assert len(await db.get_files(group_id=GROUP)) == 3
    assert not await db.get_files(group_id=OTHER_GROUP)

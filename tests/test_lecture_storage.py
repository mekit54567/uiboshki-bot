import io
import re
import stat

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen.canvas import Canvas

from kapibara.features.ai import semantic_index
from kapibara.features.lectures import storage
from tests.test_webapp_home import BOT_TOKEN, _make_init_data
from webapp import deps, server
from webapp.routes.files import pdf_source


def _pdf():
    out = io.BytesIO()
    doc = Canvas(out, invariant=True)
    doc.drawString(20, 150, "Materials from Moodle")
    doc.showPage()
    doc.drawString(20, 150, "This is the second page")
    doc.save()
    return out.getvalue()


@pytest.mark.asyncio
async def test_local_storage_uses_closed_directory_and_validated_names(db, tmp_path):
    data = b"group materials"
    ref = await storage.save(data)
    assert re.fullmatch(r"local:[0-9a-f]{64}", ref)
    directory = tmp_path / storage.DIRECTORY
    name = ref.removeprefix("local:")
    assert [entry.name for entry in directory.iterdir()] == [name]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / name).stat().st_mode) == 0o600
    assert await storage.read(ref) == data
    with pytest.raises(storage.TooBig):
        await storage.read(ref, limit=1)
    with pytest.raises(FileNotFoundError):
        storage.open_file("local:../test.db")

    await storage.remove(ref)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside storage")
    (directory / name).symlink_to(outside)
    with pytest.raises(OSError):
        await storage.read(ref)
    await storage.remove(ref)
    assert outside.read_bytes() == b"outside storage"
    directory.rmdir()
    directory.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        await storage.save(data)


@pytest.mark.asyncio
async def test_local_file_download_and_preview_use_existing_links_and_index(db, monkeypatch):
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(deps, "WEBAPP_URL", "https://app.example")
    monkeypatch.setattr(deps, "tg_bot", lambda: None)

    async def no_external_embeddings(*args, **kwargs):
        return 0

    monkeypatch.setattr(semantic_index, "embed_pending", no_external_embeddings)
    data = _pdf()
    ref = await storage.save(data)
    fid = await db.add_file("Материалы курса", "Алгоритмы", ref, "course.pdf", 222)
    await db.save_file_text(fid, "Текст на случай недоступности оригинала")
    await semantic_index.index_pending(None)
    async with (
        semantic_index.open_index() as index,
        index.execute("SELECT mode FROM indexed_files WHERE file_id=?", (fid,)) as cursor,
    ):
        assert (await cursor.fetchone())[0] == "pages"

    assert await pdf_source({"file_id": ref}) == data
    client, headers = TestClient(server.app), {"X-Telegram-Init-Data": _make_init_data()}
    link = client.post(f"/api/v1/files/{fid}/link", headers=headers)
    assert link.status_code == 200 and link.json()["file_name"] == "course.pdf"
    path = link.json()["url"].removeprefix("https://app.example")
    download = client.get(path.replace("course.pdf", "injected.html"))
    assert download.status_code == 200 and download.content == data
    assert download.headers["content-type"] == "application/pdf"
    assert download.headers["content-length"] == str(len(data))
    assert download.headers["content-disposition"] == "attachment; filename*=UTF-8''course.pdf"
    assert download.headers["cache-control"] == "no-store"
    assert client.get(path + "&view=1").headers["content-disposition"].startswith("inline")
    assert client.get(path.replace("sig=", "sig=0")).status_code == 403

    page = client.get(f"/api/v1/files/{fid}/page/1", headers=headers)
    assert page.status_code == 200 and "Materials from Moodle" in page.json()["text"]
    preview = client.get(page.json()["image"].removeprefix("https://app.example"))
    assert preview.status_code == 200 and preview.headers["content-type"] == "image/jpeg"
    assert preview.content.startswith(b"\xff\xd8")

    await storage.remove(ref)
    assert client.get(path).status_code == 404


@pytest.mark.asyncio
async def test_local_document_streams_in_chunks_to_requested_chat(db):
    from handlers.start import send_stored_file

    data = b"A" * (storage.CHUNK_SIZE * 2 + 5)
    ref = await storage.save(data)

    class Bot:
        async def send_document(self, chat_id, document, *, caption, protect_content):
            assert chat_id == 222 and caption == "Материалы курса"
            assert protect_content is True
            assert document.filename == "course.pdf"
            chunks = [chunk async for chunk in document.read(self)]
            assert [len(chunk) for chunk in chunks] == [storage.CHUNK_SIZE, storage.CHUNK_SIZE, 5]
            assert b"".join(chunks) == data
            return True

    assert await send_stored_file(Bot(), 222, {"file_id": ref, "file_name": "course.pdf"}, "Материалы курса")


@pytest.mark.asyncio
async def test_group_import_is_embedded_locally_and_skipped_by_gemini(db, monkeypatch):
    from kapibara.features.ai import embedder

    local = "rubert-mini-frida"
    monkeypatch.setenv("EMBED_PROVIDER", local)
    monkeypatch.setenv("EMBED_PRECOMPUTE", embedder.GEMINI)
    ref = await storage.save(b"Private material from Moodle")
    private = await db.add_file("Материал Moodle", "Курс", ref, "course.pdf", 0,
                                source="sdo:group:5001:203", group_id=5001)
    shared = await db.add_file("Обычная лекция", "Курс", "telegram-id", "shared.pdf", 0)
    await semantic_index.index_file(private, text="Private material from Moodle")
    await semantic_index.index_file(shared, text="Other lecture content")
    captured = {}

    async def fake_embed(texts, *, titles, p):
        captured[p] = texts
        return [[1.0] + [0.0] * (embedder.dims(p) - 1) for _ in texts]

    monkeypatch.setattr(embedder, "embed", fake_embed)
    assert await semantic_index.embed_pending(p=embedder.GEMINI, pause=0) == 1
    assert await semantic_index.embed_pending(p=local, pause=0) == 2
    assert captured[embedder.GEMINI] == ["Other lecture content"]
    assert captured[local] == ["Private material from Moodle", "Other lecture content"]

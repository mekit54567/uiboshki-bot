"""Физические страницы PDF через OAuth и /mcp, только локальное хранилище."""
import base64
import hashlib
import io
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageChops, ImageDraw, ImageStat
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from database.groups import upsert_group
from database.sessions import create_session
from kapibara.features.ai import semantic_index
from kapibara.features.lectures import pdf_page
from kapibara.features.privacy import privacy
from tests.test_personal_ai import CALLBACK, rpc
from webapp import deps
from webapp.server import app

pytestmark = pytest.mark.consent_real


def synthetic_pdf():
    buff = io.BytesIO()
    doc = Canvas(buff, pagesize=(320, 200), invariant=True)
    formula = Image.new("RGB", (320, 100), "white")
    ImageDraw.Draw(formula).text((10, 10), "Q = (x - y)^2 / 7; df = 7", fill="black", font_size=20)
    doc.drawString(12, 175, "Page A")
    doc.drawImage(ImageReader(formula), 0, 0, width=320, height=100)
    doc.showPage()
    doc.drawString(12, 175, "Condition B: paired samples")
    doc.showPage()
    doc.drawString(12, 175, "Condition C: independent samples")
    doc.showPage()
    scan = Image.new("RGB", (320, 200), "#cce8d8")
    ImageDraw.Draw(scan).text((20, 30), "D: scanned page only", fill="black", font_size=24)
    doc.drawImage(ImageReader(scan), 0, 0, width=320, height=200)
    doc.showPage()
    doc.save()
    return buff.getvalue(), formula, scan


async def authorize(c, db, uid, scopes):
    await db.upsert_user(uid, "", "Синтетический читатель")
    await privacy.give(uid, "pd", "test")
    headers = {"Authorization": "Bearer " + await create_session(uid, "local")}
    verifier = "k" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {"client_id": "qwen", "redirect_uri": CALLBACK, "response_type": "code", "code_challenge_method": "S256",
              "code_challenge": challenge, "scope": " ".join(scopes)}
    consent = c.post("/api/v1/my-ai/consent", headers=headers, json={"params": params, "scopes": scopes})
    assert consent.status_code == 200
    reply = c.post("/ai/token", data={
        "client_id": "qwen", "redirect_uri": CALLBACK, "grant_type": "authorization_code",
        "code": parse_qs(urlsplit(consent.json()["redirect"]).query)["code"][0], "code_verifier": verifier,
    })
    assert reply.status_code == 200 and set(reply.json()["scope"].split()) == set(scopes)
    return headers, reply.json()


@pytest.fixture
async def lecture(db, monkeypatch):
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({"qwen": {"redirects": [CALLBACK]}}))
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", "222,333")
    monkeypatch.setattr(deps, "WEBAPP_URL", "https://fixture.invalid/app")
    raw, formula, scan = synthetic_pdf()
    source = SimpleNamespace(data=raw, size=len(raw), downloads=0, on_download=None)

    class Storage:
        async def get_file(self, key):
            assert key == "synthetic-blob"
            return SimpleNamespace(file_path="fixture.pdf", file_size=source.size)

        async def download_file(self, path, *, destination, timeout):
            assert path == "fixture.pdf"
            source.downloads += 1
            destination.write(source.data)
            if source.on_download:
                await source.on_download()

    monkeypatch.setattr(deps, "tg_bot", Storage)
    with TestClient(app) as c:
        headers, token = await authorize(c, db, 222, ["study.read", "files.read"])
        fid = await db.add_file("Lecture", "Course", "synthetic-blob", "fixture.PDF", 222)
        yield c, headers, token, fid, source, formula, scan


def page(c, token, fid, num, **args):
    return rpc(c, token, "tools/call", {"name": "lecture_page", "arguments": {"file_id": fid, "page": num, **args}})


def denied(response, reason):
    assert response.status_code == 200
    result = response.json()["result"]
    assert result == {"isError": True, "content": [{"type": "text", "text": reason}]}


async def test_physical_text_and_standard_image(lecture):
    c, _, token, fid, source, formula, scan = lecture
    # Обычный индекс соединяет 1–3 и теряет хвостовой скан. MCP читает оригинал.
    assert await semantic_index.index_file(fid, source.data, "fixture.pdf") == 1
    hashes = []
    for num, expected in enumerate(("Page A", "Condition B: paired samples", "Condition C: independent samples", ""), 1):
        response = page(c, token, fid, num).json()["result"]
        assert [p["type"] for p in response["content"]] == ["text"]
        meta = json.loads(response["content"][0]["text"])
        assert (meta["page"], meta["pages"], meta["text"]) == (num, 4, expected)
        assert meta["text_status"] == ("available" if expected else "no_text_layer")
        if not expected:
            assert meta["detail"] == "На этой странице нет извлекаемого текста."
        out = page(c, token, fid, num, mode="visual").json()["result"]["content"]
        assert [p["type"] for p in out] == ["text", "image"] and json.loads(out[0]["text"]) == meta
        assert set(out[1]) == {"type", "mimeType", "data"} and out[1]["mimeType"] == "image/jpeg"
        assert "url" not in meta and "image" not in meta and "/pg/" not in out[0]["text"]
        data = base64.b64decode(out[1]["data"], validate=True)
        hashes.append(hashlib.sha256(data).digest())
        with Image.open(io.BytesIO(data)) as image:
            assert image.format == "JPEG" and image.size == (512, 320)
            rendered = image.resize((320, 200), Image.Resampling.LANCZOS).convert("RGB")
        if num in (1, 4):
            reference = formula if num == 1 else scan
            pixels = rendered.crop((0, 100, 320, 200)) if num == 1 else rendered
            assert max(ImageStat.Stat(ImageChops.difference(pixels, reference)).mean) < 2
    assert len(set(hashes)) == 4


@pytest.mark.parametrize("mode", ["text", "visual"])
async def test_page_bounds_and_errors(lecture, mode):
    c, _, token, fid, source, *_ = lecture
    denied(page(c, token, fid, 0, mode=mode), "Номер страницы должен быть не меньше 1.")
    assert source.downloads == 0
    denied(page(c, token, fid, 5, mode=mode), "В PDF 4 стр. Запроси страницу от 1 до 4.")
    source.data = b"%PDF-invalid"
    denied(page(c, token, fid, 1, mode=mode), "Не удалось прочитать страницу PDF.")
    source.size = pdf_page.MAX_SOURCE + 1
    before = source.downloads
    denied(page(c, token, fid, 1, mode=mode), "PDF превышает лимит 20 МБ.")
    assert source.downloads == before
    for invalid in (True, 1.5, "2"):
        assert page(c, token, fid, invalid, mode=mode).json()["error"]["code"] == -32602
    assert source.downloads == before


async def test_visibility_and_revocation(lecture, db):
    c, headers, token, fid, source, *_ = lecture
    _, study_only = await authorize(c, db, 333, ["study.read"])
    denied(page(c, study_only, fid, 1, mode="visual"), "Разрешение не выдано")
    _, other_token = await authorize(c, db, 333, ["files.read"])
    await upsert_group(876, "Тестовая группа")
    await db.set_user_group(333, 876)
    denied(page(c, other_token, fid, 1, mode="visual"), "Файл не найден")
    assert source.downloads == 0
    assert c.delete("/api/v1/my-ai/qwen?remove_scope=files.read", headers=headers).is_success
    denied(page(c, token, fid, 1, mode="visual"), "Разрешение не выдано")
    assert c.delete("/api/v1/my-ai/qwen", headers=headers).is_success
    assert page(c, token, fid, 1, mode="visual").status_code == 401
    assert source.downloads == 0


@pytest.mark.parametrize("change", ["scope", "group"])
async def test_recheck_during_download(lecture, db, change):
    from database import ai_connections

    c, _, token, fid, source, *_ = lecture
    await upsert_group(876, "Тестовая группа")

    async def change_access():
        if change == "scope":
            await ai_connections.restrict(222, "qwen", "files.read")
        else:
            await db.set_user_group(222, 876)

    source.on_download = change_access
    reason = "Разрешение не выдано" if change == "scope" else "Файл не найден"
    denied(page(c, token, fid, 1, mode="visual"), reason)
    assert source.downloads == 1


async def test_other_materials_keep_index_and_no_visual_fallback(lecture, db):
    c, _, token, _, source, *_ = lecture
    fid = await db.add_file("Notes", "Course", "text-blob", "notes.txt", 222)
    await semantic_index.index_file(fid, text="Indexed notes")
    out = page(c, token, fid, 1).json()["result"]["content"]
    assert json.loads(out[0]["text"])["text"] == "Indexed notes"
    denied(page(c, token, fid, 1, mode="visual"), "Визуальный просмотр доступен для PDF.")
    assert source.downloads == 0


async def test_limited_render_stream_size_and_timeout(lecture, monkeypatch):
    c, _, token, fid, source, *_ = lecture
    raw = io.BytesIO()
    doc = Canvas(raw, pagesize=(4000, 1000), invariant=True)
    doc.drawString(30, 300, "Wide PDF")
    doc.showPage()
    doc.save()
    source.data = raw.getvalue()
    source.size = None
    image = page(c, token, fid, 1, mode="visual").json()["result"]["content"][1]
    with Image.open(io.BytesIO(base64.b64decode(image["data"]))) as im:
        assert im.size == (pdf_page.MAX_SIDE, 400)
    with monkeypatch.context() as patch:
        patch.setattr(pdf_page, "MAX_SOURCE", len(source.data) - 1)
        denied(page(c, token, fid, 1, mode="visual"), "PDF превышает лимит 20 МБ.")
    with monkeypatch.context() as patch:
        patch.setattr(pdf_page, "WORKER_SECONDS", 0)
        denied(page(c, token, fid, 1, mode="visual"), "Превышено время обработки страницы PDF.")
    assert len(page(c, token, fid, 1, mode="visual").json()["result"]["content"]) == 2

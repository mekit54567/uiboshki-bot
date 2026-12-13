"""Файлы курсов: список по предметам и типам, «В чат», подписанные ссылки
/dl для «📥 Скачать», удаление и правка."""

import asyncio
import io
import logging
import mimetypes
import os
import re
import threading
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote, urljoin

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from kapibara.core.config import is_starosta
from kapibara.features.lectures import pdf_page, storage
from webapp import deps
from webapp.deps import CurrentUser

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiohttp import ClientError

from kapibara.core.errors import NETWORK, log_failure

logger = logging.getLogger(__name__)

router = APIRouter()


# ── Файлы ────────────────────────────────────────────────────────────────────

@router.get("/api/files")
async def api_files(subject: str = "", q: str = "", user: dict = CurrentUser):
    from database import get_files, search_files
    from kapibara.features.sdo import materials

    await materials.verify_for_view(user["id"])
    if q.strip():
        items = await search_files(q.strip())
    else:
        items = await get_files(subject or None)
    from kapibara.features.social import ugc
    items = ugc.without_hidden(items, await ugc.hidden(user["id"]), "uploaded_by")
    # file_id намеренно не отдаём наружу как "ссылку на скачивание" — Telegram
    # file_id не резолвится в прямой URL без похода через getFile от лица
    # бота, а светить его в браузерном JS не хочется. Вместо этого фронт
    # открывает диплинк на сам бот (t.me/<bot>?start=file_<id>), который уже
    # шлёт документ — см. handlers/start.py: cmd_start_deeplink.
    from database import get_file_ids_with_summary, get_file_ids_with_text
    from kapibara.core.categories import CATEGORIES, LABELS, category_of
    from kapibara.features.lectures.names import split_title
    from database import is_editor
    with_text = await get_file_ids_with_text()
    with_summary = await get_file_ids_with_summary()
    editor = await is_editor(user["id"])
    out = []
    for f in items:
        cat = category_of(f)
        # «Лекция 8. Тема» — номер заголовком, тема строкой под ним (владелец, 09.10);
        # «Презентация» не тема: PDF и слайды одной лекции — одна строка в приложении
        head, topic = split_title(f["title"])
        out.append({
            "id": f["id"], "title": f["title"], "subject": f.get("subject") or "",
            "head": head or f["title"], "topic": "" if topic == "Презентация" else topic,
            "file_name": f.get("file_name") or "", "has_text": f["id"] in with_text,
            "has_summary": f["id"] in with_summary,
            "category": cat, "category_label": LABELS[cat],
            # как /delfile в боте: тот, кто загрузил, или староста/зам
            "can_edit": editor or f.get("uploaded_by") == user["id"],
        })
    return {"items": out, "categories": [{"key": k, "label": v} for k, v in CATEGORIES],
            "can_delete": is_starosta(user["id"])}


@router.post("/api/files/{file_id}/send")
async def api_send_file(file_id: int, user: dict = CurrentUser):
    """Кнопка «Открыть»: бот шлёт файл в личку. Раньше фронт открывал
    диплинк t.me/<бот>?start=file_<id>, и в чате копились «/start file_…»."""
    from handlers.start import send_file_to
    from kapibara.core import ratelimit
    from database.identities import is_local
    if is_local(user["id"]):
        raise HTTPException(400, "Telegram не подключён — скачай файл кнопкой «Скачать»")
    if not ratelimit.allow("send", user["id"]):
        raise HTTPException(429, "Много файлов подряд — подожди минутку")
    if not await send_file_to(deps.tg_bot(), user["id"], file_id):
        raise HTTPException(404, "Файл не найден")
    return {"ok": True}


# «📥 Скачать»: Telegram.WebApp.downloadFile качает по обычной ссылке без
# initData, поэтому ссылка подписана (HMAC от токена бота) и живёт 10 минут.
# Сам файл бот берёт у Telegram по file_id — Bot API отдаёт до 20 МБ, файлы
# больше фронт отправляет в чат, как «В чат».
DL_TTL = 600


def _dl_sig(file_id: int, exp: int, viewer: int = 0) -> str:
    import hashlib
    import hmac
    payload = f"dl:{file_id}:{exp}" + (f":{viewer}" if viewer else "")
    return hmac.new(deps.bot_token().encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]


def _download_name(f: dict, file_path: str = "") -> str:
    name = (f.get("file_name") or "").strip()
    if name:
        return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name)
    ext = Path(file_path).suffix if file_path else ""
    return re.sub(r'[\\/:*?"<>|]+', " ", f.get("title") or "file").strip()[:100] + ext


async def _visible_file(file_id: int, user: dict) -> dict:
    """Файл по номеру — только если виден группе человека. Раньше ссылка на
    скачивание, страница и конспект отдавались по любому номеру: перебором
    выкачивались файлы всех групп (ревью безопасности 09.10)."""
    from database import get_file_by_id
    from database.files import file_visible
    from database.groups import viewer_group
    f = await get_file_by_id(file_id)
    if not f or not await file_visible(file_id, await viewer_group(user["id"]), viewer_id=user["id"]):
        raise HTTPException(404, "Файл не найден")
    return f


def _signed_viewer(material: dict, user: dict) -> int:
    return user["id"] if (material.get("source") or "").startswith("sdo:group:") else 0


async def _check_signed_viewer(material: dict, viewer: int) -> None:
    if (material.get("source") or "").startswith("sdo:group:"):
        from kapibara.features.privacy.privacy import blocked, erasing

        if not viewer or await erasing(viewer) or await blocked(viewer):
            raise HTTPException(404, "Файл не найден")
        await _visible_file(material["id"], {"id": viewer})


async def _telegram_file(bot, f: dict):
    try:
        tf = await bot.get_file(f["file_id"])
    except TelegramBadRequest as e:
        if "file is too big" in e.message.lower():
            raise HTTPException(413, "Файл слишком большой для скачивания — отправлю в чат") from e
        raise HTTPException(502, "Telegram не отдал файл лекции") from e
    except (TelegramAPIError, *NETWORK) as e:
        raise HTTPException(502, "Telegram сейчас недоступен — попробуй ещё раз") from e
    if not tf.file_path:
        raise HTTPException(502, "Telegram не прислал путь к файлу")
    return tf


async def _open_local(ref: str) -> BinaryIO:
    try:
        return await asyncio.to_thread(storage.open_file, ref)
    except FileNotFoundError as e:
        raise HTTPException(404, "Файл не найден") from e
    except OSError as e:
        raise HTTPException(502, "Не удалось открыть сохранённый файл.") from e


async def _local_preview(ref: str) -> bytes:
    try:
        return await storage.read(ref, limit=pdf_page.MAX_SOURCE)
    except storage.TooBig as e:
        raise HTTPException(413, "Файл превышает лимит просмотра 20 МБ.") from e
    except FileNotFoundError as e:
        raise HTTPException(404, "Файл не найден") from e
    except OSError as e:
        raise HTTPException(502, "Не удалось открыть сохранённый файл.") from e


class _LocalDownload(StreamingResponse):
    def __init__(self, source: BinaryIO, media_type: str, headers):
        self._source = source
        super().__init__(iter(lambda: source.read(storage.CHUNK_SIZE), b""), media_type=media_type, headers=headers)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._source.close()


class _LimitedPdfBuffer(io.BytesIO):
    def write(self, data, /):
        if self.tell() + len(data) > pdf_page.MAX_SOURCE:
            raise HTTPException(413, "PDF превышает лимит 20 МБ.")
        return super().write(data)


async def pdf_source(material: dict) -> bytes:
    if storage.is_local(material["file_id"]):
        return await _local_preview(material["file_id"])
    bot = deps.tg_bot()
    tf = await _telegram_file(bot, material)
    if tf.file_size is not None and tf.file_size > pdf_page.MAX_SOURCE:
        raise HTTPException(413, "PDF превышает лимит 20 МБ.")
    try:
        with _LimitedPdfBuffer() as destination:
            await bot.download_file(tf.file_path, destination=destination, timeout=15)
            return destination.getvalue()
    except (TelegramAPIError, ClientError, *NETWORK) as e:
        raise HTTPException(502, "Не удалось загрузить оригинал PDF.") from e


@router.post("/api/files/{file_id}/link")
async def api_file_link(file_id: int, request: Request, user: dict = CurrentUser):
    import time
    f = await _visible_file(file_id, user)
    if storage.is_local(f["file_id"]):
        with await _open_local(f["file_id"]):
            name = _download_name(f)
    else:
        tf = await _telegram_file(deps.tg_bot(), f)
        name = _download_name(f, tf.file_path or "")
    exp = int(time.time()) + DL_TTL
    viewer = _signed_viewer(f, user)
    path = f"/dl/{file_id}/{quote(name, safe='')}?exp={exp}&sig={_dl_sig(file_id, exp, viewer)}"
    if viewer:
        path += f"&viewer={viewer}"
    return {"url": urljoin(deps.WEBAPP_URL or str(request.base_url), path), "file_name": name}


# «Просмотр» в браузере (?view=1) — только типы, которые браузер не исполнит:
# PDF, картинки, офисные файлы (Safari на iPhone их листает); остальное — загрузкой
_VIEW_TYPES = {"application/pdf", "image/png", "image/jpeg", "text/plain",
               "application/vnd.openxmlformats-officedocument.presentationml.presentation",
               "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
               "application/vnd.ms-powerpoint", "application/msword", "application/vnd.ms-excel"}
_PRESENTATIONS = {".pptx", ".ppt"}


def _download_headers(name: str, mime: str, view: int) -> dict[str, str]:
    how = "inline" if view and mime in _VIEW_TYPES else "attachment"
    return {"Content-Disposition": f"{how}; filename*=UTF-8''{quote(name, safe='')}"}


# Сервис LibreOffice в закрытой сети Compose, без базы и токена бота.
_PRESENTATION_CONVERTER = "http://lecture-preview:3000/forms/libreoffice/convert"


async def _presentation_pdf(data: bytes, suffix: str) -> bytes:
    async with httpx.AsyncClient(timeout=45, trust_env=False) as client:
        reply = await client.post(_PRESENTATION_CONVERTER, files={"files": ("slides" + suffix, data)})
        reply.raise_for_status()
    if not reply.content.startswith(b"%PDF-"):
        raise ValueError("Конвертер не вернул PDF")
    return reply.content


@router.get("/dl/{file_id}/{name}")
async def download_file(file_id: int, name: str, exp: int, sig: str, view: int = 0, viewer: int = 0):
    import hmac
    import time
    from database import get_file_by_id
    if exp < time.time() or not hmac.compare_digest(sig, _dl_sig(file_id, exp, viewer)):
        raise HTTPException(403, "Ссылка устарела — нажми «Скачать» ещё раз")
    f = await get_file_by_id(file_id)
    if not f:
        raise HTTPException(404, "Файл не найден")
    await _check_signed_viewer(f, viewer)
    # Имя в пути — только для красоты ссылки: подпись его не покрывает, так
    # что имя и Content-Type берём из базы (иначе подменой пути .pdf
    # превращается в .html с типом text/html).
    local = storage.is_local(f["file_id"])
    if local:
        name = _download_name(f)
        if not (view and Path(name).suffix.lower() in _PRESENTATIONS):
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            source = await _open_local(f["file_id"])
            headers = _download_headers(name, mime, view)
            headers["Content-Length"] = str(os.fstat(source.fileno()).st_size)
            headers["Cache-Control"] = "private, no-store"
            return _LocalDownload(source, media_type=mime, headers=headers)
        content = await _local_preview(f["file_id"])
    else:
        bot = deps.tg_bot()
        tf = await _telegram_file(bot, f)
        try:
            data = await bot.download_file(tf.file_path)
        except (TelegramAPIError, ClientError, *NETWORK) as e:
            raise HTTPException(502, "Скачивание из Telegram прервалось — попробуй ещё раз") from e
        name = _download_name(f, tf.file_path or "")
        content = data.getvalue()
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    suffix = Path(name).suffix.lower()
    if view and suffix in _PRESENTATIONS:
        try:
            content = await _presentation_pdf(content, suffix)
        except (httpx.HTTPError, ValueError) as e:
            logger.warning("Просмотр презентации %s: %s", file_id, type(e).__name__)
            return Response("Не удалось открыть презентацию. Вернись в приложение и нажми «Скачать».",
                            status_code=502, media_type="text/plain")
        name = str(Path(name).with_suffix(".pdf"))
        mime = "application/pdf"
    headers = _download_headers(name, mime, view)
    if local:
        headers["Cache-Control"] = "private, no-store"
    return Response(content, media_type=mime, headers=headers)



class FileIds(BaseModel):
    ids: list[int]


@router.post("/api/files/delete")
async def api_files_delete(body: FileIds, user: dict = CurrentUser):
    """Удалить файл или сразу папку/раздел (лишнее из выгрузки СДО) — у
    всей группы. Как /delfile в боте: только староста."""
    from database import delete_files, get_files
    if not is_starosta(user["id"]):
        raise HTTPException(status_code=403, detail="удалять файлы может только староста")
    ids = sorted(set(body.ids))
    if not ids or len(ids) > 1000:
        raise HTTPException(status_code=400, detail="от 1 до 1000 файлов за раз")
    by_id = {f["id"]: f for f in await get_files()}
    files = [by_id[i] for i in ids if i in by_id]
    if not files:
        raise HTTPException(status_code=404, detail="файлы не найдены")
    return {"ok": True, "deleted": await delete_files([f["id"] for f in files])}


class FileMeta(BaseModel):
    title: str
    subject: str = ""
    category: str


@router.patch("/api/files/{file_id}")
async def api_file_edit(file_id: int, body: FileMeta, user: dict = CurrentUser):
    """Поправить название, предмет и тип файла (например, если тип по
    названию угадан неверно). Предмет меняется вместе с контекстом ИИ:
    текст лекции привязан к файлу, а не к предмету."""
    from database import get_files, update_file_meta
    from kapibara.core.categories import LABELS
    from database import is_editor
    f = next((x for x in await get_files() if x["id"] == file_id), None)
    if not f:
        raise HTTPException(status_code=404, detail="файл не найден")
    from database.groups import row_group
    # староста — группы самого файла: файл своей группы, общий с чужой, её староста не правит
    if f.get("uploaded_by") != user["id"] and not await is_editor(user["id"], row_group(f.get("group_id"))):
        raise HTTPException(status_code=403, detail="править файл может тот, кто его загрузил, или староста")
    title, subject = body.title.strip(), body.subject.strip()
    if not title or len(title) > 120:
        raise HTTPException(status_code=400, detail="название — от 1 до 120 символов")
    if len(subject) > 80:
        raise HTTPException(status_code=400, detail="предмет — до 80 символов")
    if body.category not in LABELS:
        raise HTTPException(status_code=400, detail="неизвестный тип файла")
    await update_file_meta(file_id, title, subject, body.category)
    return {"ok": True, "id": file_id}


# ── Конспект лекции (lecture_summary.py) ─────────────────────────────────────
# Свой путь /api/summary, а не /api/files/{id}/…: stats.kind_for считает
# любой POST на /api/files/ скачиванием.

async def _summary_view(f: dict, s: dict | None = None) -> dict:
    """s — только что сделанный конспект: неполный (запасной ИИ) в базу не
    пишется, поэтому показываем его отсюда, а не из базы."""
    from kapibara.features.lectures import summary as lecture_summary
    from database import get_file_summary, get_file_text
    from database.files import SDO_GROUP_SOURCE_PREFIX
    from kapibara.core.categories import LABELS, category_of
    protected = (f.get("source") or "").startswith(SDO_GROUP_SOURCE_PREFIX)
    if not protected:
        s = s or await get_file_summary(f["id"])
    return {
        "id": f["id"], "title": f["title"], "subject": f.get("subject") or "",
        "category_label": LABELS[category_of(f)],
        "has_text": not protected and bool(s or await get_file_text(f["id"], include_sdo=False)),
        "summary": lecture_summary.to_html(s["content"]) if s else None,
        "created_at": (s["created_at"] or "")[:10] if s else None,
    }


@router.get("/api/summary/{file_id}")
async def api_summary(file_id: int, user: dict = CurrentUser):
    """Конспект файла, если его уже кто-то сделал (иначе summary: null)."""
    return await _summary_view(await _visible_file(file_id, user))


@router.post("/api/summary/{file_id}")
async def api_summary_make(file_id: int, user: dict = CurrentUser):
    """«Сделать конспект»: первый нажавший ждёт ИИ, дальше конспект у всех."""
    from kapibara.features.lectures import summary as lecture_summary
    from database import get_file_summary
    from database.files import SDO_GROUP_SOURCE_PREFIX
    f = await _visible_file(file_id, user)
    if (f.get("source") or "").startswith(SDO_GROUP_SOURCE_PREFIX):
        raise HTTPException(422, "Для закрытого материала СДО конспект недоступен. Можно открыть сам файл.")
    from kapibara.features.ai import quota as ai_quota
    why = None if await get_file_summary(file_id) else await ai_quota.gate(user["id"], kind="summary")
    if why:
        raise HTTPException(429, ai_quota.text(why, capital=True))
    try:
        made = await lecture_summary.make(file_id, f["title"], f.get("subject") or "", user["id"])
    except lecture_summary.NoText:
        raise HTTPException(422, "В файле нет текста — конспект делать не из чего") from None
    except Exception as e:
        log_failure(logger, f"конспект файла {file_id}", e)
        raise HTTPException(502, "ИИ сейчас не ответил — попробуй через минуту") from e
    return await _summary_view(f, made)



# ── Поиск внутри лекций (вкладка «Файлы») ────────────────────────────────────
# Поиск по названиям не находит «где было про NPV»: это внутри лекций. Тот же
# гибридный поиск, что у ИИ-чата (semantic_search), только без ответа ИИ —
# сразу места: «Лекция 5 · слайд 12» и отрывок; нажал — открылась страница.

def _snippet(text: str, query: str, width: int = 180) -> str:
    """Отрывок вокруг первого слова запроса (по началу слова, без окончаний)."""
    import re
    flat = re.sub(r"\s+", " ", text or "").strip()
    low = flat.lower()
    stems = [w[:5] for w in re.findall(r"[\wё]+", (query or "").lower()) if len(w) >= 3]
    pos = min((i for i in (low.find(s) for s in stems) if i >= 0), default=-1)
    if pos < 0:
        return flat[:width] + ("…" if len(flat) > width else "")
    start = max(0, pos - 60)
    piece = flat[start:start + width]
    return ("…" if start else "") + piece + ("…" if start + width < len(flat) else "")


@router.get("/api/lecture-search")
async def api_lecture_search(q: str = "", subject: str = "", user: dict = CurrentUser):
    from kapibara.core import ratelimit
    from kapibara.features.ai import semantic_search
    q = q.strip()[:120]
    if len(q) < 3:
        return {"items": [], "ready": True}
    if not ratelimit.allow("lsearch", user["id"]):
        raise HTTPException(429, "Слишком часто — подожди минуту")
    if not await semantic_search.ready():
        return {"items": [], "ready": False}
    try:
        hits = await semantic_search.search(q, subject=subject, k=8, include_sdo=True)
    except Exception as e:
        log_failure(logger, "поиск в лекциях", e)
        raise HTTPException(502, "Поиск в лекциях сейчас не работает") from e
    return {"ready": True, "items": [{
        "file_id": h["file_id"], "title": h["title"], "subject": h["subject"],
        "place": semantic_search.place(h), "page": h["page_from"], "snippet": _snippet(h["text"], q),
    } for h in hits]}


# ── Страница лекции по ссылке из ответа ИИ («Лекция 5 · слайд 12») ─────────
# Текст страницы — из индекса поиска (semantic_index), а у PDF — ещё и сама
# страница картинкой: pypdfium2 рисует её на сервере. Картинку Telegram-
# браузер грузит обычным <img> без initData, поэтому ссылка подписана, как /dl.

_pdf_cache: dict[tuple[int, str], bytes] = {}
_page_cache: dict[tuple[int, str, int], bytes] = {}


def _pg_sig(file_id: int, page: int, exp: int, viewer: int = 0) -> str:
    import hashlib
    import hmac
    payload = f"pg:{file_id}:{page}:{exp}" + (f":{viewer}" if viewer else "")
    return hmac.new(deps.bot_token().encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]


@router.get("/api/files/{file_id}/page/{page}")
async def api_file_page(file_id: int, page: int, request: Request, user: dict = CurrentUser):
    import time
    from kapibara.features.ai.semantic_index import open_index
    f = await _visible_file(file_id, user)
    async with open_index() as db:
        rows = await (await db.execute(
            "SELECT page_from, page_to, kind, text FROM chunks WHERE file_id=? ORDER BY page_from, id", (file_id,))).fetchall()
    if not rows:
        raise HTTPException(404, "Файл ещё не разобран по страницам")
    last = max(r[1] for r in rows)
    page = max(1, min(page, last))
    text = "\n\n".join(r[3] for r in rows if r[0] <= page <= r[1])
    kind = rows[0][2]
    out = {"id": file_id, "title": f["title"], "page": page, "pages": last, "kind": kind, "text": text, "image": None}
    if (f.get("file_name") or "").lower().endswith(".pdf"):
        exp = int(time.time()) + 600
        viewer = _signed_viewer(f, user)
        path = f"/pg/{file_id}/{page}.jpg?exp={exp}&sig={_pg_sig(file_id, page, exp, viewer)}"
        if viewer:
            path += f"&viewer={viewer}"
        out["image"] = urljoin(deps.WEBAPP_URL or str(request.base_url), path)
    return out


# PDFium не потокобезопасен: две страницы, которые рисуются в to_thread
# одновременно, давали сотни «Data format error» (и могут портить память).
# Вся работа с pypdfium2 — строго под одним замком.
_pdfium_lock = threading.Lock()


def _render_pdf_page(data: bytes, page: int) -> bytes:
    import io
    import pypdfium2 as pdfium
    with _pdfium_lock:
        pdf = pdfium.PdfDocument(data)
        try:
            img = pdf[page - 1].render(scale=1.6).to_pil().convert("RGB")
        finally:
            pdf.close()
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82, optimize=True)
    return buf.getvalue()


@router.get("/pg/{file_id}/{page}.jpg")
async def file_page_image(file_id: int, page: int, exp: int, sig: str, viewer: int = 0):
    import hmac
    import time
    from database import get_file_by_id
    if exp < time.time() or not hmac.compare_digest(sig, _pg_sig(file_id, page, exp, viewer)):
        raise HTTPException(403, "Ссылка устарела")
    f = await get_file_by_id(file_id)
    if not f:
        raise HTTPException(404, "Файл не найден")
    await _check_signed_viewer(f, viewer)
    pdf_key = (file_id, f["file_id"])
    key = (*pdf_key, page)
    if key not in _page_cache:
        data = _pdf_cache.get(pdf_key)
        if data is None:
            if storage.is_local(f["file_id"]):
                data = await _local_preview(f["file_id"])
            else:
                try:
                    bot = deps.tg_bot()
                    tf = await bot.get_file(f["file_id"])
                    data = (await bot.download_file(tf.file_path)).read()
                except (TelegramAPIError, *NETWORK, OSError) as e:
                    logger.info(f"страница {file_id}/{page}: файл не скачался: {e}")
                    raise HTTPException(413, "Файл слишком большой — открой его целиком") from e
            _pdf_cache[pdf_key] = data
            while len(_pdf_cache) > 4:
                _pdf_cache.pop(next(iter(_pdf_cache)))
        try:
            _page_cache[key] = await asyncio.to_thread(_render_pdf_page, data, page)
        except (RuntimeError, IndexError, ValueError, OSError) as e:      # PdfiumError — RuntimeError; нет такой страницы — IndexError
            logger.info(f"страница {file_id}/{page}: не нарисовалась: {e}")
            raise HTTPException(422, "Страница не нарисовалась") from e
        while len(_page_cache) > 60:
            _page_cache.pop(next(iter(_page_cache)))
    cache = "private, no-store" if viewer else "private, max-age=600"
    return Response(_page_cache[key], media_type="image/jpeg", headers={"Cache-Control": cache})

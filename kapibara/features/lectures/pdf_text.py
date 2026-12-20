"""Чтение PDF вне процесса бота. Один документ за раз, без файлов на диске.

Первый выбор тот же PDFium, что и у просмотра страницы. Даже в отдельном
потоке старый разбор pypdf конкурировал за GIL с расписанием и aiosqlite.
Ни имя файла, ни его текст, ни исключения библиотек в журнал не передаём.
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

logger = logging.getLogger(__name__)
MAX_BYTES = 45 * 1024 * 1024
MAX_PAGES = 4096
MAX_CHARS = 6_000_000
TIMEOUT = 50
# В очереди вместе с выполняемым документом не больше трёх файлов.
_slots = threading.BoundedSemaphore(3)
# Не занимаем обычный пул asyncio ожидающими PDF. Отмена ожидающего не
# запускает второй процесс, пока первый не завершится или не истечёт лимит.
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lecture_pdf")


def _limits():
    if sys.platform.startswith("linux"):
        import resource

        os.nice(10)
        for key, limit in ((resource.RLIMIT_AS, 384 * 1024 * 1024),
                           (resource.RLIMIT_CPU, 40), (resource.RLIMIT_CORE, 0)):
            soft, hard = resource.getrlimit(key)
            resource.setrlimit(key, (limit if soft == resource.RLIM_INFINITY else min(soft, limit), hard))


def _clean(text: str) -> str:
    # Не даём одиночным суррогатам из таблиц шрифтов сорвать запись
    # в SQLite и прервать синхронизацию остальных материалов.
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").replace("\x00", "\ufffd")


def _primary(data: bytes) -> list[str]:
    import pypdfium2 as pdfium

    pages: list[str] = []
    total = 0
    with pdfium.PdfDocument(data) as doc:
        if len(doc) > MAX_PAGES:
            raise OverflowError
        for number in range(len(doc)):
            with closing(doc[number]) as page, closing(page.get_textpage()) as layer:
                total += layer.count_chars()
                if total > MAX_CHARS:
                    raise OverflowError
                text = layer.get_text_bounded(errors="replace").replace("\r\n", "\n").strip()
                if not text and layer.count_chars():
                    text = layer.get_text_range(errors="replace").replace("\r\n", "\n").strip()
                pages.append(_clean(text))
    return pages


class _EncodingCount(logging.Handler):
    """Только в одноразовом процессе. Учитываем повтор на каждой странице."""

    def __init__(self):
        super().__init__()
        self.total = 0
        self.symbol = False

    def emit(self, record):
        message = record.getMessage()
        if message.startswith("Advanced encoding "):
            if not self.total:
                self.symbol = "/SymbolSetEncoding " in message
            self.total += 1


def _fallback(data: bytes, missing: list[int]) -> list[str]:
    import io
    from pypdf import PdfReader

    doc = PdfReader(io.BytesIO(data))
    if len(doc.pages) > MAX_PAGES:
        raise OverflowError
    pages: list[str] = []
    total = 0
    for i in missing or range(len(doc.pages)):
        text = _clean(doc.pages[i].extract_text() or "")
        total += len(text)
        if total > MAX_CHARS:
            raise OverflowError
        pages.append(text)
    return pages


def _worker():
    _limits()
    missing = json.loads(sys.stdin.buffer.readline(32768))
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise ValueError
    count = _EncodingCount()
    logging.getLogger("pypdf._cmap").addHandler(count)
    pages = _primary(data) if missing is None else _fallback(data, missing)
    if sum(map(len, pages)) > MAX_CHARS:
        raise OverflowError
    sys.stdout.buffer.write(json.dumps((pages, count.total, count.symbol), ensure_ascii=False).encode("utf-8"))


def _run(data: bytes, missing: list[int] | None, seconds: float) -> list[str]:
    proc = subprocess.run(
        [sys.executable, "-IB", __file__], env={}, input=json.dumps(missing).encode() + b"\n" + data,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=seconds,
    )
    pages, count, symbol = json.loads(proc.stdout)
    if count:
        logger.warning("PDF: неизвестная кодировка, первая %s, сообщений за документ %d",
                       "/SymbolSetEncoding" if symbol else "другая", count)
    return pages


def pages_of(data: bytes) -> list[str]:
    if not data or len(data) > MAX_BYTES:
        return []
    started = time.monotonic()
    pages: list[str] = []
    try:
        try:
            pages = _run(data, None, TIMEOUT)
        except subprocess.CalledProcessError:
            # Если PDFium не открыл файл или не запустился, пробуем прежний
            # парсер в новом процессе, в пределах общего времени.
            logger.info("PDFium недоступен для этого документа")
        missing = [i for i, text in enumerate(pages) if not text.strip()]
        left = TIMEOUT - (time.monotonic() - started)
        if (not pages or missing) and left > 0:
            limit = min(5.0, left) if pages else left
            extra = _run(data, missing, limit)
            if not pages:
                pages = extra
            elif len(extra) == len(missing) and sum(map(len, extra)) + sum(map(len, pages)) <= MAX_CHARS:
                for i, text in zip(missing, extra, strict=True):
                    pages[i] = text
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        # При ошибке дозаполнения не выбрасываем уже прочитанные страницы.
        logger.warning("PDF: %s, прочитано страниц с текстом %d", type(error).__name__, sum(bool(s) for s in pages))
    elapsed = time.monotonic() - started
    if elapsed > 1:
        logger.info("PDF: страниц %d, %.1f с", len(pages), elapsed)
    return pages


async def read(data: bytes, *, retry_busy: bool = False) -> list[str]:
    if _slots.acquire(blocking=False):
        try:
            future = _pool.submit(pages_of, data)
        except RuntimeError:
            _slots.release()
            raise
        # Даже после отмены ожидания слот держит сам процесс. Очередь
        # не накапливает PDF, если пользователь закрыл приложение.
        future.add_done_callback(lambda _: _slots.release())
        try:
            return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), timeout=TIMEOUT + 10)
        except TimeoutError:
            logger.warning("PDF: превышено время ожидания разбора")
    else:
        logger.warning("PDF: очередь занята")
    if retry_busy:
        raise TimeoutError("PDF занят")
    return []


if __name__ == "__main__":
    _worker()

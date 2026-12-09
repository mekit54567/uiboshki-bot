"""Одна физическая страница PDF. Отдельный процесс ограничивает память и время PDFium."""
import asyncio
import base64
import io
import json
import math
import sys
from contextlib import closing, suppress

MAX_SOURCE = 20 * 1024 * 1024
MAX_SIDE = 1600
MAX_JPEG = 2 * 1024 * 1024
MAX_CHARS = 65536
WORKER_SECONDS = 12


class PageError(ValueError):
    """Страница недоступна или превышает лимит. Можно показать пользователю."""


def _page(data: bytes, number: int, visual: bool) -> dict:
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(data) as doc:
        count = len(doc)
        if not 1 <= number <= count:
            raise PageError(f"В PDF {count} стр. Запроси страницу от 1 до {count}.")
        with closing(doc[number - 1]) as page, closing(page.get_textpage()) as layer:
            if layer.count_chars() > MAX_CHARS:
                raise PageError("Текст страницы превышает лимит просмотра.")
            text = layer.get_text_bounded().replace("\r\n", "\n").strip()
            result = {"page": number, "pages": count, "kind": "стр.", "text": text,
                      "text_status": "available" if text else "no_text_layer"}
            if not text:
                result["detail"] = "На этой странице нет извлекаемого текста."
            if visual:
                width, height = page.get_size()
                if not all(math.isfinite(side) and side > 0 for side in (width, height)):
                    raise PageError("Не удалось определить размер страницы PDF.")
                scale = min(1.6, MAX_SIDE / max(width, height))
                out = io.BytesIO()
                with closing(page.render(scale=scale)) as bitmap:
                    bitmap.to_pil().convert("RGB").save(out, "JPEG", quality=82)
                if out.tell() > MAX_JPEG:
                    raise PageError("Изображение страницы превышает лимит просмотра.")
                result["jpeg"] = base64.b64encode(out.getvalue()).decode("ascii")
            return result


def _worker():
    if sys.platform.startswith("linux"):
        import resource
        for key, limit in ((resource.RLIMIT_AS, 384 * 1024 * 1024), (resource.RLIMIT_CPU, 8), (resource.RLIMIT_CORE, 0)):
            soft, hard = resource.getrlimit(key)
            resource.setrlimit(key, (limit if soft == resource.RLIM_INFINITY else min(soft, limit), hard))
    import pypdfium2 as pdfium

    try:
        data = sys.stdin.buffer.read(MAX_SOURCE + 1)
        if len(data) > MAX_SOURCE:
            raise PageError("PDF превышает лимит 20 МБ.")
        result = _page(data, int(sys.argv[1]), sys.argv[2] == "visual")
    except PageError as e:
        result = {"error": str(e)}
    except (pdfium.PdfiumError, ValueError, OSError, MemoryError, OverflowError):
        result = {"error": "Не удалось прочитать страницу PDF."}
    print(json.dumps(result))


async def read(data: bytes, number: int, visual: bool) -> dict:
    """Один процесс на запрос, без переменных окружения приложения и без файлов на диске."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", __file__, str(number), "visual" if visual else "text", env={},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(WORKER_SECONDS):
            output, _ = await proc.communicate(data)
    except TimeoutError:
        raise PageError("Превышено время обработки страницы PDF.") from None
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()
    if proc.returncode:
        raise PageError("Не удалось обработать страницу PDF в пределах лимитов.")
    result = json.loads(output)
    if "error" in result:
        raise PageError(result["error"])
    return result


if __name__ == "__main__":
    _worker()

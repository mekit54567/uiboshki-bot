"""Текст из файлов лекций (PDF/DOCX/PPTX/TXT) — чистый разбор байтов, без
сети, базы и Telegram. Без текстового слоя (скан) — пустая строка, OCR нет.

Жило в lectures/text (03.11): им пользуются поиск по смыслу (ai/
semantic_index) и файлы курсов СДО (sdo/files), а lectures/text после
сохранения текста сам зовёт индекс поиска — выходил клубок импортов.
"""
import asyncio
import io
import json
import logging
from typing import NamedTuple

from kapibara.features.lectures import pdf_text

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = (".pdf", ".docx", ".pptx", ".txt")


class Document(NamedTuple):
    text: str
    pdf_lengths: str | None = None

    def pages(self) -> list[str]:
        """Номера страниц, включая пустые, без повторного чтения файла."""
        if not self.pdf_lengths:
            return []
        try:
            lengths = json.loads(self.pdf_lengths)
        except ValueError:
            return []
        if not isinstance(lengths, list) or not 1 <= len(lengths) <= pdf_text.MAX_PAGES:
            return []
        result: list[str] = []
        start = 0
        for n in lengths:
            if type(n) is not int or n < 0:
                return []
            end = start + n
            if result and self.text[start - 1:start] != "\n":
                return []
            result.append(self.text[start:end])
            start = end + 1
        return result if start == len(self.text) + 1 else []


def _document(pages: list[str]) -> Document:
    if not any(page.strip() for page in pages):
        return Document("")
    return Document("\n".join(pages), json.dumps([len(page) for page in pages]))


async def read_document(data: bytes, file_name: str, *, retry_busy: bool = False) -> Document:
    if (file_name or "").lower().endswith(".pdf"):
        pages = await pdf_text.read(data, retry_busy=retry_busy)
        return await asyncio.to_thread(_document, pages)
    return Document(await asyncio.to_thread(extract_text, data, file_name))


def _extract_docx(data: bytes) -> str:
    from docx import Document
    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    parts += [" | ".join(cell.text for cell in row.cells) for table in doc.tables for row in table.rows]
    return "\n".join(parts)


def _extract_pptx(data: bytes) -> str:
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))
    parts = [shape.text_frame.text.strip() for slide in prs.slides for shape in slide.shapes
             if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip()]
    return "\n".join(parts)


def extract_text(data: bytes, file_name: str) -> str:
    """Возвращает текст файла, либо '' если формат не поддержан или парсинг
    не удался (битый файл, скан без текстового слоя и т.д.)."""
    name = (file_name or "").lower()
    try:
        if name.endswith(".pdf"):
            return "\n".join(pdf_text.pages_of(data))
        if name.endswith(".docx"):
            return _extract_docx(data)
        if name.endswith(".pptx"):
            return _extract_pptx(data)
        if name.endswith(".txt"):
            # Многие .txt лекций сохранены в Windows-1251 (стандартный Notepad
            # на русской Windows), а не UTF-8 — если строгий UTF-8 не читается,
            # это почти наверняка cp1251, пробуем его перед тем, как сдаваться
            # на errors="ignore" (который на 1251-файле съел бы всю кириллицу).
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    return data.decode("cp1251")
                except UnicodeDecodeError:
                    return data.decode("utf-8", errors="ignore")
    except Exception as e:
        logger.warning(f"Не смог распарсить {file_name}: {e}")
        return ""
    return ""

"""Автоматический импорт общих материалов курсов из СДО."""

import asyncio
import logging
import os
import re
import sqlite3
import time
from functools import lru_cache

import httpx

from database import get_file_sources, get_group, get_sdo_session
from database import sdo_materials as db
from kapibara.core.config import SDO_BASE_URL
from kapibara.core.tasks import spawn
from kapibara.features.lectures import storage
from kapibara.features.sdo import accounts, courses, files, membership
from kapibara.features.sdo.net import SdoSessionExpired

logger = logging.getLogger(__name__)
MAX_COURSES = 30
MAX_FILES = 20
MAX_ATTEMPTS = 40
SYNC_BATCH_USERS = 8
SYNC_TIMEOUT = 120
_BEFORE_FIRST_USER = -(2**63)
_PLUGIN = re.compile(r"/pluginfile\.php/[0-9]+/mod_(?:resource|folder)/content/.+")
_MATERIAL_SOURCE = re.compile(r"sdo:([1-9][0-9]{0,17})(?::.+)?")
_running: set[int] = set()
_pending_import: set[int] = set()
_retry_at: dict[str, float] = {}
_next_course: dict[int, int] = {}
_public_retry_at: dict[int, float] = {}
_slots = asyncio.Semaphore(2)
_sync_cursor = _BEFORE_FIRST_USER


def enabled() -> bool:
    return os.getenv("SDO_GROUP_MATERIALS", "1").strip().lower() in ("1", "true", "yes")


@lru_cache(maxsize=4)
def _approved_sources(value: str) -> dict[int, dict[int, set[int]]]:
    """Допущенные общие модули в формате group:course:module."""
    result: dict[int, dict[int, set[int]]] = {}
    for item in value.split(","):
        match = re.fullmatch(r"([0-9]{1,10}):([0-9]{1,10}):([0-9]{1,10})", item.strip())
        if match:
            group, course, module = match.groups()
            if int(group) > 0 and int(course) > 1 and int(module) > 0:
                result.setdefault(int(group), {}).setdefault(int(course), set()).add(int(module))
    return result


def approved_sources() -> dict[int, dict[int, set[int]]]:
    return _approved_sources(os.getenv("SDO_GROUP_MATERIAL_SOURCES", ""))


def normalize_group(name: str) -> str:
    return name.strip().upper().replace("–", "-").replace("—", "-")


async def status(user_id: int) -> dict:
    from database import get_user_group

    if not enabled():
        return {}
    if not await get_user_group(user_id):
        return {"materials_available": False}
    verified = await db.connection(user_id, require_group=True) is not None
    return {"materials_available": True, "materials_verified": verified}


def request(user_id: int, *, import_files: bool = False) -> None:
    if not enabled():
        return
    if user_id in _running:
        if import_files:
            _pending_import.add(user_id)
        return
    _running.add(user_id)
    spawn(_run(user_id, import_files), name="sdo_group_materials")


async def _run(user_id: int, import_files: bool):
    try:
        async with _slots:
            await sync_user(user_id, import_files=import_files)
    except (httpx.HTTPError, SdoSessionExpired, sqlite3.Error, OSError, KeyError, TypeError, ValueError) as exc:
        # URL сетевого исключения может содержать sesskey и имя файла.
        logger.warning("СДО: синхронизация материалов остановилась (%s)", type(exc).__name__)
    finally:
        _running.discard(user_id)
        if user_id in _pending_import:
            _pending_import.discard(user_id)
            request(user_id, import_files=True)


async def sync_all():
    global _sync_cursor
    if enabled():
        users = await db.connected_users(None, _sync_cursor, SYNC_BATCH_USERS)
        if approved := approved_sources():
            legacy = await db.connected_users(set(approved), _sync_cursor, SYNC_BATCH_USERS)
            users = sorted(set(users) | set(legacy))[:SYNC_BATCH_USERS]
        _sync_cursor = users[-1] if len(users) == SYNC_BATCH_USERS else _BEFORE_FIRST_USER
        for user_id in users:
            if user_id not in _running:
                _running.add(user_id)
                await _run(user_id, True)


async def _download(client: httpx.AsyncClient, material: files.SdoFile) -> tuple[bytes, str]:
    """Только стандартные файлы курса с того же Moodle, включая редиректы."""
    base = httpx.URL(SDO_BASE_URL)
    url = base.join(material.url)
    plugin_area = "/mod_resource/content/" if url.path == "/mod/resource/view.php" else "/mod_folder/content/"
    for step in range(4):
        same_origin = (url.scheme, url.host, url.port) == (base.scheme, base.host, base.port)
        plugin = bool(_PLUGIN.fullmatch(url.path)) and plugin_area in url.path
        resource = step == 0 and url.path == "/mod/resource/view.php"
        if not same_origin or not (plugin or resource) or url.username or url.password:
            raise files.NotAFile("Материал находится вне каталога СДО")
        async with client.stream("GET", url, follow_redirects=False) as response:
            if response.is_redirect and response.headers.get("location"):
                url = url.join(response.headers["location"])
                continue
            response.raise_for_status()
            mime = response.headers.get("content-type", "").lower().split(";", 1)[0].strip()
            if not plugin or mime in {"text/html", "application/xhtml+xml"}:
                raise files.NotAFile("СДО вернул страницу вместо файла")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > files.MAX_FILE_BYTES:
                    raise files.TooBig()
                data.extend(chunk)
            if not data:
                raise files.NotAFile("СДО вернул пустой файл")
            return bytes(data), (material.file_name or files._file_name_from(response))[:200]
    raise files.NotAFile("Слишком много перенаправлений в СДО")


async def _save(client: httpx.AsyncClient, material: files.SdoFile, user_id: int, group_id: int,
                generation: str, source: str, deadline: float) -> bool:
    from kapibara.features.lectures.extract import extract_text

    async with asyncio.timeout_at(deadline):
        data, name = await _download(client, material)
    text = await asyncio.to_thread(extract_text, data, name)
    ref = await storage.save(data)
    saved = None
    try:
        saved = await db.save_file(user_id, group_id, generation, course_id=material.course_id,
                                   source=source, title=material.title,
                                   subject=material.subject, ref=ref, name=name, category=material.category,
                                   text=text.strip())
    finally:
        if saved is None:
            await storage.remove(ref)
    return saved is not None


def _public_client() -> httpx.AsyncClient:
    client = accounts.client_for("")
    client.cookies.clear()
    client.follow_redirects = False
    return client


def _ordered_courses(user_id: int, student_courses: list[dict], *, resume: bool) -> list[dict]:
    active = sorted(
        (course for course in student_courses
         if type(course["id"]) is int and course["id"] > 1 and not courses.is_old_semester(course["name"])),
        key=lambda course: course["id"],
    )
    after = _next_course.get(user_id, 0) if resume else 0
    start = next((i for i, course in enumerate(active) if course["id"] > after), 0)
    return (active[start:] + active[:start])[:MAX_COURSES]


async def _course_files(client: httpx.AsyncClient, public: httpx.AsyncClient, course: dict,
                        subject: str, approved: set[int], *,
                        discover: bool) -> list[tuple[httpx.AsyncClient, files.SdoCourse, set[int]]]:
    from kapibara.features.sdo import availability

    course_id = course["id"]
    can_check_public = discover and _public_retry_at.get(course_id, 0) <= time.monotonic()
    if not approved and not can_check_public:
        return []
    modules = await availability.open_course_modules(client, course_id)
    batches = []
    verified = modules & approved
    if verified:
        scanned = await files.scan_course(client, course, subject, strict=True, allowed_modules=verified)
        batches.append((client, scanned, verified))
    if can_check_public and (public_modules := modules - approved):
        # Видимость модуля с личным входом не доказывает общий доступ к разделу.
        # И список ресурсов, и байты файла здесь должны отдаваться без личной куки.
        readable = await files.scan_course(public, course, subject, strict=True, allowed_modules=public_modules)
        if readable.files:
            batches.append((public, readable, public_modules))
        elif readable.error:
            if len(_public_retry_at) >= 2048:
                _public_retry_at.pop(next(iter(_public_retry_at)))
            _public_retry_at[course_id] = time.monotonic() + 1800
    return batches


async def sync_user(user_id: int, *, import_files: bool = False) -> int:
    from kapibara.features.schedule.parser import get_group_subjects

    trusted_link = await db.connection(user_id, require_group=True)
    link = trusted_link or await db.connection(user_id)
    if not link:
        return 0
    group_id, generation = link
    approved = approved_sources().get(group_id, {})
    if trusted_link is None and not approved:
        return 0
    group = await get_group(group_id)
    row = await get_sdo_session(user_id)
    if not group or not row or row["link_generation"] != generation:
        return 0
    cookie = accounts.decrypt(row["cookie_enc"])
    if not cookie:
        return 0
    known = await get_file_sources() if import_files else set()
    subjects = await get_group_subjects(group_id=group_id, **courses.SEMESTER_WINDOW) if import_files else []
    expected = normalize_group(group["name"])
    count = attempts = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SYNC_TIMEOUT
    async with accounts.client_for(cookie) as client, _public_client() as public:
        client.follow_redirects = False
        async with asyncio.timeout_at(deadline):
            moodle_id = await membership.current_user_id(client)
            if moodle_id is None:
                return 0
            student_courses = await files.list_courses(client)
        for course in _ordered_courses(user_id, student_courses, resume=import_files):
            course_id = course["id"]
            if import_files:
                if user_id not in _next_course and len(_next_course) >= 2048:
                    _next_course.pop(next(iter(_next_course)))
                _next_course[user_id] = course_id
            async with asyncio.timeout_at(deadline):
                groups = await membership.course_groups(client, course_id, moodle_id)
            if expected not in {normalize_group(name) for name in groups}:
                await db.revoke_course_proof(user_id, group_id, generation, course_id)
                continue
            await db.grant_course_proof(user_id, group_id, generation, course_id)
            if not import_files:
                continue
            subject = courses.match_subject(course["name"], subjects)
            async with asyncio.timeout_at(deadline):
                batches = await _course_files(
                    client, public, course, subject, approved.get(course_id, set()), discover=trusted_link is not None)
            for source_client, scanned, modules in batches:
                for material in scanned.files:
                    if loop.time() >= deadline:
                        return count
                    source_module = _MATERIAL_SOURCE.fullmatch(material.source)
                    if not source_module or int(source_module[1]) not in modules or material.course_id != course_id:
                        continue
                    source = f"sdo:group:{group_id}:{course_id}:{material.source}"
                    if source in known or _retry_at.get(source, 0) > time.monotonic():
                        continue
                    attempts += 1
                    try:
                        if await _save(source_client, material, user_id, group_id, generation, source, deadline):
                            known.add(source)
                            count += 1
                    except (files.NotAFile, files.TooBig, httpx.HTTPError, storage.TooBig, TimeoutError) as exc:
                        if len(_retry_at) >= 2048:
                            _retry_at.pop(next(iter(_retry_at)))
                        _retry_at[source] = time.monotonic() + 1800
                        logger.info("СДО: материал пропущен (%s)", type(exc).__name__)
                    if count >= MAX_FILES or attempts >= MAX_ATTEMPTS:
                        return count
    return count

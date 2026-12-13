"""
Файлы курсов СДО (Moodle) → «Файлы» бота, по предметам и типам, с текстом
для ИИ. Просьба владельца: «давай зальём все файлы, разберись с парсером —
там и файлы, и дедлайны, чтобы ИИ ловил контекст».

Та же кука MoodleSession, что и у синка дедлайнов (sdo_parser.py). Из
облачной сессии разработки СДО недоступен, с сервера бота — доступен, поэтому
сначала пробный прогон (/sdofiles): что нашлось, куда ляжет, без
сохранения. Выгрузка — только по кнопке старосты.

Откуда что берётся (стандартные страницы Moodle, без API-токенов):
- курсы — AJAX core_course_get_enrolled_courses_by_timeline_classification
  (им же рисуется «Мои курсы»), sesskey — со страницы /my/; если AJAX
  недоступен — ссылки на курсы в профиле (/user/profile.php);
- материалы курса — /course/resources.php?id=… (таблица «раздел —
  название» по всем файлам и папкам курса);
- содержимое папки — ссылки pluginfile.php на /mod/folder/view.php;
- сам файл — /mod/resource/view.php?id=…&redirect=1 (Moodle отдаёт
  редирект на pluginfile.php).

Файл в Telegram попадает так: бот отправляет его старосте без звука,
запоминает file_id и сразу удаляет сообщение (file_id остаётся рабочим).
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

import httpx
from bs4 import BeautifulSoup, Tag

from kapibara.core.config import SDO_BASE_URL
from kapibara.core.categories import detect_category
from kapibara.features.sdo.courses import clean_course_name, is_old_semester, match_subject, off_schedule  # noqa: F401
from kapibara.features.sdo.net import SdoSessionExpired, get_checked, make_client  # noqa: F401 — make_client брали отсюда
from kapibara.core.errors import NETWORK, log_failure
from kapibara.core.telegram import cosmetic

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 45 * 1024 * 1024   # sendDocument бота — до 50 МБ
SEND_PAUSE = 1.1                    # не упираться в лимиты Telegram на отправку
_STRICT_HTML_BYTES = 2 * 1024 * 1024
_STRICT_ITEMS = 150
_STRICT_FOLDERS = 12
_STRICT_FOLDER_FILES = 100


@dataclass
class SdoFile:
    course_id: int
    subject: str
    title: str
    category: str
    source: str                     # "sdo:<cmid>" или "sdo:<cmid>:<имя в папке>"
    url: str                        # resource/view.php?...&redirect=1 или pluginfile.php
    file_name: str = ""             # у ресурса узнаём только при скачивании


@dataclass
class SdoCourse:
    id: int
    name: str
    subject: str
    files: list[SdoFile] = field(default_factory=list)
    error: str = ""
    old: bool = False               # курс прошлого семестра — не выгружаем


def _logged_out(resp: httpx.Response) -> bool:
    return "/login/index.php" in str(resp.url)


async def _get_html(client: httpx.AsyncClient, url: str) -> str:
    resp = await get_checked(client, url)
    resp.raise_for_status()
    return resp.text


async def _get_strict_page(client: httpx.AsyncClient, url: httpx.URL) -> tuple[BeautifulSoup, str | None]:
    html = bytearray()
    async with client.stream("GET", url, follow_redirects=False) as response:
        if response.url != url:
            return BeautifulSoup("", "html.parser"), None
        if response.has_redirect_location:
            return BeautifulSoup("", "html.parser"), response.headers["location"]
        content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if response.status_code == 200 and content_type == "text/html":
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(html) + len(chunk) > _STRICT_HTML_BYTES:
                    return BeautifulSoup("", "html.parser"), None
                html.extend(chunk)
        return BeautifulSoup(bytes(html), "html.parser", from_encoding=response.encoding), None


# ── курсы ────────────────────────────────────────────────────────────────────

_COURSE_LINK = re.compile(r"/course/view\.php\?id=(\d+)")
_PROFILE_COURSE_LINK = re.compile(r"/user/view\.php\?id=\d+&(?:amp;)?course=(\d+)")


def parse_sesskey(html: str) -> str | None:
    m = re.search(r'"sesskey":"([^"]+)"', html)
    return m.group(1) if m else None


def parse_course_links(html: str) -> list[dict]:
    """Запасной путь: курсы по ссылкам на странице (профиль, меню)."""
    soup = BeautifulSoup(html, "html.parser")
    found: dict[int, str] = {}
    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        m = _COURSE_LINK.search(href) or _PROFILE_COURSE_LINK.search(href)
        name = a.get_text(" ", strip=True)
        if m and name and int(m.group(1)) > 1:   # id=1 — главная сайта
            found.setdefault(int(m.group(1)), name)
    return [{"id": i, "name": n} for i, n in found.items()]


async def list_courses(client: httpx.AsyncClient) -> list[dict]:
    html = await _get_html(client, f"{SDO_BASE_URL}/my/")
    sesskey = parse_sesskey(html)
    if sesskey:
        for classification in ("inprogress", "all"):
            method = "core_course_get_enrolled_courses_by_timeline_classification"
            try:
                resp = await client.post(
                    f"{SDO_BASE_URL}/lib/ajax/service.php?sesskey={sesskey}&info={method}",
                    json=[{"index": 0, "methodname": method, "args": {
                        "offset": 0, "limit": 0, "classification": classification, "sort": "fullname"}}],
                )
                data = resp.json()[0]
            except (*NETWORK, ValueError, KeyError, IndexError, TypeError) as e:
                logger.info(f"sdo_files: AJAX курсов не ответил: {e}")
                break
            if data.get("error"):
                logger.info(f"sdo_files: AJAX курсов: {data.get('exception')}")
                break
            courses = [{"id": c["id"], "name": c.get("fullname") or c.get("shortname") or str(c["id"])}
                       for c in data["data"]["courses"]]
            if courses:
                return courses
    return parse_course_links(await _get_html(client, f"{SDO_BASE_URL}/user/profile.php"))


# ── предмет по названию курса ────────────────────────────────────────────────

_MOD_LINK = re.compile(r"/mod/(resource|folder)/view\.php\?id=(\d+)")


def _link_text(a) -> str:
    for hidden in a.select(".accesshide, .sr-only"):
        hidden.decompose()                      # «Лекция 1 Файл» → «Лекция 1»
    return re.sub(r"\s+", " ", a.get_text(" ", strip=True))


def parse_course_resources(html: str) -> list[dict]:
    """[{kind, cmid, title, section}] со страницы resources.php (раздел — в
    первой ячейке строки и только у первой строки раздела) или со страницы
    курса (раздел — ближайший li.section)."""
    soup = BeautifulSoup(html, "html.parser")
    out, seen, section = [], set(), ""
    for a in soup.find_all("a", href=True):
        m = _MOD_LINK.search(str(a["href"]))
        if not m:
            continue
        row = a.find_parent("tr")
        if row:
            first = row.find(["td", "th"])
            if first and first is not a.find_parent(["td", "th"]) and first.get_text(strip=True):
                section = first.get_text(" ", strip=True)
        else:
            sec = a.find_parent("li", class_="section")
            if sec:
                name = str(sec.get("data-sectionname") or "") or (sec.select_one(".sectionname") or sec).get_text(" ", strip=True)
                section = name if len(name) < 120 else ""
        cmid = int(m.group(2))
        title = _link_text(a)
        if cmid in seen or not title:
            continue
        seen.add(cmid)
        out.append({"kind": m.group(1), "cmid": cmid, "title": title, "section": section})
    return out


def parse_folder_files(html: str) -> list[dict]:
    """[{url, name}] — файлы внутри папки."""
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for a in soup.select('a[href*="/pluginfile.php/"]'):
        url = str(a["href"]).split("?")[0]
        if "/mod_folder/" not in url or url in seen:
            continue
        seen.add(url)
        name = _link_text(a) or unquote(url.rsplit("/", 1)[-1])
        out.append({"url": url + "?forcedownload=1", "name": name})
    return out


_STRICT_MOD_PATH = re.compile(rb"/mod/(resource|folder)/view\.php")
_STRICT_FOLDER_PATH = re.compile(rb"/pluginfile\.php/([1-9][0-9]{0,17})/mod_folder/content/0/(.+)")
_UNAVAILABLE = (
    ".dimmed, .dimmed_text, .dimmed-text, .availabilityinfo, .availability-info, .restricted, "
    ".hidden, .d-none, [hidden], [aria-hidden=true], [aria-disabled=true], "
    "[data-visible=false], [data-visible='0'], [data-available=false], [data-availability]"
)


def _unavailable(node: Tag) -> bool:
    return node.css.match(_UNAVAILABLE) or any(
        parent.css.match(_UNAVAILABLE) for parent in node.parents if isinstance(parent, Tag)
    )


def _same_origin_link(node: Tag, page: httpx.URL) -> httpx.URL | None:
    try:
        url = page.join(str(node["href"]))
    except httpx.InvalidURL:
        return None
    if (url.scheme, url.host, url.port) != (page.scheme, page.host, page.port) or url.userinfo or url.fragment:
        return None
    return url


def _strict_module(link: Tag, page: httpx.URL) -> tuple[str, int] | None:
    url = _same_origin_link(link, page)
    if url is None or _unavailable(link):
        return None
    module = _STRICT_MOD_PATH.fullmatch(url.raw_path.partition(b"?")[0])
    ids = url.params.get_list("id")
    if not module or len(url.params.multi_items()) != 1 or not ids or not re.fullmatch(r"[1-9][0-9]{0,17}", ids[0]):
        return None
    return module[1].decode("ascii"), int(ids[0])


def _strict_course_resources(document: BeautifulSoup, page: httpx.URL,
                             allowed_modules: set[int] | None = None) -> list[dict]:
    # Moodle course/resources.php помещает ссылку на модуль во вторую ячейку.
    # В ячейке описания может быть произвольный HTML со ссылками.
    tables = document.select("#region-main table.generaltable.mod_index", limit=2)
    if len(tables) != 1:
        return []
    out, seen, section = [], set(), ""
    for row in tables[0].select(":scope > tbody > tr, :scope > tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) != 3 or _unavailable(row) or row.select_one(".availabilityinfo, .availability-info"):
            continue
        section = cells[0].get_text(" ", strip=True) or section
        links = cells[1].select(":scope > a[href]", limit=2)
        if len(links) != 1 or not links[0].select_one(":scope > img.activityicon"):
            continue
        module = _strict_module(links[0], page)
        if module is None:
            continue
        kind, cmid = module
        if allowed_modules is not None and cmid not in allowed_modules:
            continue
        title = _link_text(links[0])
        if cmid not in seen and title:
            out.append({"kind": kind, "cmid": cmid, "title": title, "section": section})
            seen.add(cmid)
            if allowed_modules is None and len(out) >= _STRICT_ITEMS:
                break
    return out


def _resource_overview(page: httpx.URL, location: str) -> httpx.URL | None:
    # Moodle 5.1 перенаправляет resources.php на раскрытый раздел общего обзора.
    try:
        url = page.join(location)
    except httpx.InvalidURL:
        return None
    expected = page.join("/course/overview.php")
    if url.copy_with(query=None, fragment=None) != expected or url.fragment not in ("", "resource_overview_collapsible"):
        return None
    if sorted(url.params.multi_items()) != [("expand[]", "resource"), ("id", page.params["id"])]:
        return None
    return url.copy_with(fragment=None)


def _strict_overview_resources(document: BeautifulSoup, page: httpx.URL, allowed_modules: set[int]) -> list[dict]:
    tables = document.select("#region-main #course-overview-page #resource_overview_collapsible table.course-overview-table", limit=2)
    if len(tables) != 1:
        return []
    out, seen = [], set()
    for row in tables[0].select(":scope > tbody > tr[data-mdl-overview-cmid]"):
        if row.css.match(".bg-danger-subtle") or _unavailable(row) or row.select_one(".availabilityinfo, .availability-info"):
            continue
        cmid = row["data-mdl-overview-cmid"]
        if not isinstance(cmid, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", cmid):
            continue
        cells = row.select(':scope > td[data-mdl-overview-item="name"] > .d-flex.flex-column', limit=2)
        if len(cells) != 1 or cells[0].select_one(":scope > .ms-2 > .badge.text-bg-secondary"):
            continue
        links = cells[0].select(":scope > .fw-bold > a.activityname[href]", limit=2)
        module = _strict_module(links[0], page) if len(links) == 1 else None
        if module is None or module[1] != int(cmid) or module[1] not in allowed_modules or module[1] in seen:
            continue
        title = _link_text(links[0])
        if title:
            section = cells[0].select_one(":scope > .small")
            kind, module_id = module
            out.append({"kind": kind, "cmid": module_id, "title": title,
                        "section": section.get_text(" ", strip=True) if section else ""})
            seen.add(module_id)
    return out


async def _strict_index(client: httpx.AsyncClient, page: httpx.URL, allowed_modules: set[int] | None) -> list[dict]:
    document, location = await _get_strict_page(client, page)
    if allowed_modules and location and (overview := _resource_overview(page, location)):
        document, _ = await _get_strict_page(client, overview)
        return _strict_overview_resources(document, overview, allowed_modules)
    return _strict_course_resources(document, page, allowed_modules)


def _strict_folder_files(document: BeautifulSoup, page: httpx.URL) -> list[dict]:
    from kapibara.features.sdo.membership import _config

    config = _config(document)
    context_id = config.get("contextid")
    if type(context_id) is not int or context_id <= 0 or str(config.get("contextInstanceId")) != page.params["id"]:
        return []
    # Moodle 4.1 и 4.5 кладут ссылки на файлы в разные элементы одной и той же структуры.
    trees = document.select("#region-main .foldertree > .filemanager[id^=folder_tree]", limit=2)
    if len(trees) != 1:
        return []
    out, seen = [], set()
    for link in trees[0].select(
        "ul > li > .fp-filename-icon > a[href]:has(> .fp-filename), "
        "ul > li > .fp-filename-icon > .fp-filename > a[href]"
    ):
        url = _same_origin_link(link, page)
        if url is None or _unavailable(link):
            continue
        file_path = _STRICT_FOLDER_PATH.fullmatch(url.raw_path.partition(b"?")[0])
        if file_path is None or int(file_path[1]) != context_id:
            continue
        parts = [unquote(segment) for segment in file_path[2].decode("ascii").split("/")]
        if any(part in {"", ".", ".."} or re.search(r"[/\\\x00-\x1f\x7f]", part) for part in parts):
            continue
        download_url = str(url.copy_with(query=b"forcedownload=1"))
        if download_url not in seen:
            out.append({"url": download_url, "name": parts[-1], "path": "/".join(parts)})
            seen.add(download_url)
            if len(out) >= _STRICT_FOLDER_FILES:
                break
    return out


def _category(*candidates: str) -> str:
    for text in candidates:
        cat = detect_category(text)
        if cat != "other":
            return cat
    return "other"


def _title_from_name(name: str) -> str:
    from kapibara.features.lectures.names import title_from_filename
    return title_from_filename(name)


async def scan_course(client: httpx.AsyncClient, course: dict, subject: str, *, strict: bool = False,
                      allowed_modules: set[int] | None = None) -> SdoCourse:
    result = SdoCourse(id=course["id"], name=course["name"], subject=subject)
    try:
        listing = f"{SDO_BASE_URL}/course/resources.php?id={course['id']}"
        if strict:
            items = await _strict_index(client, httpx.URL(listing), allowed_modules)
        else:
            items = parse_course_resources(await _get_html(client, listing))
            if not items:   # у курса без «Ресурсов» (или на старой теме) — сама страница курса
                items = parse_course_resources(
                    await _get_html(client, f"{SDO_BASE_URL}/course/view.php?id={course['id']}"))
        folders = 0
        for it in items:
            if allowed_modules is not None and it["cmid"] not in allowed_modules:
                continue
            if strict and allowed_modules is None and len(result.files) >= _STRICT_ITEMS:
                break
            if it["kind"] == "resource":
                result.files.append(SdoFile(
                    course_id=course["id"], subject=subject, title=it["title"][:120],
                    category=_category(it["title"], it["section"]),
                    source=f"sdo:{it['cmid']}",
                    url=f"{SDO_BASE_URL}/mod/resource/view.php?id={it['cmid']}&redirect=1",
                ))
                continue
            folder_url = f"{SDO_BASE_URL}/mod/folder/view.php?id={it['cmid']}"
            if strict:
                if allowed_modules is None and folders >= _STRICT_FOLDERS:
                    continue
                folders += 1
                page = httpx.URL(folder_url)
                document, _ = await _get_strict_page(client, page)
                files = _strict_folder_files(document, page)
                if allowed_modules is None:
                    files = files[:_STRICT_ITEMS - len(result.files)]
            else:
                files = parse_folder_files(await _get_html(client, folder_url))
            for f in files:
                title = _title_from_name(f["name"])
                if len(title) <= 3 or title.isdigit():   # «1.pdf» в папке «Лекции» → «Лекции 1»
                    title = f"{it['title']} {title}"
                result.files.append(SdoFile(
                    course_id=course["id"], subject=subject, title=title[:120],
                    category=_category(f["name"], it["title"], it["section"]),
                    source=f"sdo:{it['cmid']}:{f.get('path', f['name'])}", url=f["url"], file_name=f["name"],
                ))
    except (*NETWORK, ValueError, KeyError, IndexError, TypeError) as e:     # сеть или страница не той формы
        result.error = type(e).__name__ if strict else (str(e) or type(e).__name__)
        logger.warning("sdo_files: курс %s не прочитался: %s", course["id"], result.error)
    return result


async def scan(client: httpx.AsyncClient, subjects: list[str]) -> list[SdoCourse]:
    courses = await list_courses(client)
    out = []
    for c in courses:
        # «…[II.25-26]» осенью или курса нет в нынешнем расписании группы —
        # не этот семестр, владельцу не нужен
        if is_old_semester(c["name"]) or off_schedule(c["name"], subjects):
            out.append(SdoCourse(id=c["id"], name=c["name"], subject="", old=True))
            continue
        out.append(await scan_course(client, c, match_subject(c["name"], subjects)))
    return out


# ── скачивание и выгрузка ────────────────────────────────────────────────────

def _file_name_from(resp: httpx.Response) -> str:
    cd = resp.headers.get("content-disposition", "")
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
    if m:
        return unquote(m.group(1).strip())
    return unquote(urlparse(str(resp.url)).path.rsplit("/", 1)[-1]) or "файл"


class NotAFile(Exception):
    """Ресурс открылся страницей, а не файлом."""


class TooBig(Exception):
    """Больше, чем бот может отправить в Telegram."""


async def download(client: httpx.AsyncClient, f: SdoFile) -> tuple[bytes, str]:
    try:
        return await _download(client, f)
    except httpx.TooManyRedirects:
        # протухшая кука — круг редиректов «вход → единый вход → обратно»
        # (как в sdo_parser.get_checked): остановить выгрузку, а не гонять каждый файл
        raise SdoSessionExpired("СДО гоняет по кругу редиректов на вход — кука протухла") from None


async def _download(client: httpx.AsyncClient, f: SdoFile) -> tuple[bytes, str]:
    async with client.stream("GET", f.url) as resp:
        if _logged_out(resp):
            raise SdoSessionExpired("СДО попросил войти заново")
        resp.raise_for_status()
        if "text/html" in resp.headers.get("content-type", "") and "pluginfile.php" not in str(resp.url):
            raise NotAFile(str(resp.url))
        if int(resp.headers.get("content-length") or 0) > MAX_FILE_BYTES:
            raise TooBig()
        data = b""
        async for chunk in resp.aiter_bytes():
            data += chunk
            if len(data) > MAX_FILE_BYTES:
                raise TooBig()
        return data, f.file_name or _file_name_from(resp)


async def import_files(bot, chat_id: int, client: httpx.AsyncClient, files: list[SdoFile],
                       progress=None) -> dict:
    """Выгружает файлы, которых ещё нет в боте (по source). progress(done,
    total) — чтобы обновлять сообщение старосте."""
    from aiogram.types import BufferedInputFile

    from database import add_file, get_file_sources, save_file_text
    from kapibara.features.lectures.extract import extract_text

    known = await get_file_sources()
    todo = [f for f in files if f.source not in known]
    stats = {"added": 0, "with_text": 0, "skipped": len(files) - len(todo),
             "failed": 0, "too_big": 0, "not_file": 0}
    for i, f in enumerate(todo, 1):
        try:
            data, name = await download(client, f)
            msg = await bot.send_document(chat_id, BufferedInputFile(data, filename=name),
                                          disable_notification=True)
            tg_file_id = msg.document.file_id if msg.document else None
            with cosmetic("kapibara.features.sdo.files.import_files"):
                await bot.delete_message(chat_id, msg.message_id)
            if not tg_file_id:
                stats["failed"] += 1
                continue
            fid = await add_file(f.title, f.subject, tg_file_id, name, 0, category=f.category, source=f.source)
            stats["added"] += 1
            text = await asyncio.to_thread(extract_text, data, name)
            if text.strip():
                await save_file_text(fid, text)
                stats["with_text"] += 1
            await asyncio.sleep(SEND_PAUSE)
        except SdoSessionExpired:
            stats["expired"] = True
            break
        except TooBig:
            stats["too_big"] += 1
        except NotAFile:
            stats["not_file"] += 1
        except Exception as e:   # noqa: BLE001 — граница файла: один битый не останавливает выгрузку сотни
            log_failure(logger, f"sdo_files: {f.source} не выгрузился", e, expected=(ValueError, OSError))
            stats["failed"] += 1
        finally:
            if progress:
                await progress(i, len(todo))
    return stats

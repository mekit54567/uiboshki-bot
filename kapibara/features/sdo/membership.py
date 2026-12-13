"""Подтверждение группы по собственной строке в списке участников Moodle."""

import json
import re
import unicodedata

import httpx
from bs4 import BeautifulSoup, Tag

from kapibara.core.config import SDO_BASE_URL

_MAX_PAGES = 4
_PAGE_SIZE = 20
_MAX_HTML_BYTES = 2 * 1024 * 1024
_CONFIG_ASSIGNMENT = re.compile(r"(?:^|[;\n])\s*M\.cfg\s*=\s*")
_GROUP_HEADERS = {"group", "groups", "группа", "группы"}
_NO_GROUP = {"0", "-", "—", "none", "no groups", "нет", "нет групп", "без группы"}
_GROUP_HYPHENS = str.maketrans("‐‑‒–—−", "------")
_ACADEMIC_GROUP = re.compile(r"[А-ЯЁ]{2,9}-[0-9]{2,3}-[0-9]{2}(?![0-9])")
_PROFILE_DETAILS = (
    ":scope > .profile_tree > .node_category > .card-body > ul > .contentnode > dl > dt, "
    ":scope > .profile_tree > .node_category > ul > .contentnode > dl > dt"
)


def _url(path: str) -> httpx.URL:
    return httpx.URL(f"{SDO_BASE_URL.rstrip('/')}{path}")


async def _document(client: httpx.AsyncClient, url: httpx.URL) -> BeautifulSoup | None:
    if url.scheme != "https" or not url.host or url.username or url.password:
        return None
    try:
        async with client.stream("GET", url, follow_redirects=False) as response:
            media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if response.status_code != 200 or response.url != url or media_type != "text/html":
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(body) + len(chunk) > _MAX_HTML_BYTES:
                    return None
                body.extend(chunk)
            return BeautifulSoup(bytes(body), "html.parser", from_encoding=response.encoding)
    except httpx.HTTPError:
        return None


def _config(document: BeautifulSoup) -> dict[str, object]:
    assignments: list[str] = []
    for script in document.select("head > script:not([src])"):
        source = script.string or ""
        assignments.extend(source[match.end():] for match in _CONFIG_ASSIGNMENT.finditer(source))
    if len(assignments) != 1:
        return {}
    source = assignments[0]
    try:
        config, end = json.JSONDecoder().raw_decode(source)
    except ValueError:
        return {}
    if (
        not isinstance(config, dict)
        or not source[end:].lstrip().startswith(";")
        or config.get("wwwroot") != SDO_BASE_URL.rstrip("/")
    ):
        return {}
    return config


def _session_identity(config: dict[str, object]) -> tuple[int, int, int] | None:
    user_id = config.get("userId")
    course_id = config.get("courseId")
    context_instance_id = config.get("contextInstanceId")
    sesskey = config.get("sesskey")
    if (
        type(user_id) is not int or user_id <= 0
        or type(course_id) is not int or course_id <= 0
        or type(context_instance_id) is not int or context_instance_id <= 0
        or not isinstance(sesskey, str) or not sesskey.strip()
    ):
        return None
    return user_id, course_id, context_instance_id


async def _dashboard_session(client: httpx.AsyncClient) -> tuple[int, str] | None:
    document = await _document(client, _url("/my/"))
    config = _config(document) if document is not None else {}
    identity = _session_identity(config)
    if identity is None:
        return None
    user_id, _, context_instance_id = identity
    # Moodle renders the dashboard in the user's context, or in system
    # context for guests allowed to view the dashboard.
    sesskey = config.get("sesskey")
    return (user_id, sesskey) if user_id == context_instance_id and isinstance(sesskey, str) else None


async def current_user_id(client: httpx.AsyncClient) -> int | None:
    """ID вошедшего пользователя из конфигурации личного кабинета Moodle."""
    session = await _dashboard_session(client)
    return session[0] if session is not None else None


async def profile_department(client: httpx.AsyncClient, course_id: int, user_id: int) -> str:
    """Поле подразделения в профиле вошедшего студента внутри его курса."""
    page = _url("/user/view.php").copy_merge_params({"id": user_id, "course": course_id})
    document = await _document(client, page)
    if document is None:
        return ""
    identity = _session_identity(_config(document))
    if identity is None or identity[:2] != (user_id, course_id):
        return ""
    profiles = [node for node in document.select(".userprofile") if node.find_parent(class_="userprofile") is None]
    if len(profiles) != 1:
        return ""
    values = set()
    for cell in profiles[0].select(_PROFILE_DETAILS):
        label = " ".join(cell.get_text(" ", strip=True).casefold().split())
        if label not in {"подразделение (группа)", "department (group)", "department"}:
            continue
        value = cell.find_next_sibling()
        if value and value.name == "dd" and value.find() is None:
            values.add(value.get_text(" ", strip=True))
    return next(iter(values)) if len(values) == 1 else ""


def _link_matches(link: Tag, page_url: httpx.URL, target: httpx.URL, **params: int) -> bool:
    href = link.get("href")
    if not isinstance(href, str):
        return False
    try:
        url = page_url.join(href)
    except httpx.InvalidURL:
        return False
    return url.copy_with(query=None) == target and all(
        url.params.get_list(key) == [str(value)] for key, value in params.items()
    )


def _own_group(
    table: Tag,
    page: httpx.URL,
    course_id: int,
    user_id: int,
) -> set[str] | None:
    headers = table.select(":scope > thead > tr > th")
    group_columns = [
        index for index, cell in enumerate(headers)
        if cell.get_text(" ", strip=True).casefold() in _GROUP_HEADERS
        and cell.get("scope") == "col"
        and f"c{index}" in cell.get_attribute_list("class")
    ]
    if len(group_columns) != 1 or group_columns[0] <= 1:
        return set()

    profile_url = _url("/user/view.php")
    group_index = group_columns[0]
    own_cells = []
    for row in table.select(":scope > tbody > tr"):
        cells = row.find_all(["td", "th"], recursive=False)
        if len(cells) < 2:
            continue
        # Stock Moodle Participants places the name and profile link in the
        # second column, after the selection checkbox.
        links = cells[1].select("a.aabtn[href]")
        if not any(_link_matches(link, page, profile_url, id=user_id, course=course_id) for link in links):
            continue
        if (
            len(links) != 1
            or len(cells) != len(headers)
            or "c1" not in cells[1].get_attribute_list("class")
            or f"c{group_index}" not in cells[group_index].get_attribute_list("class")
            or any(cell.has_attr("colspan") or cell.has_attr("rowspan") for cell in cells)
        ):
            return set()
        own_cells.append(cells[group_index])

    if not own_cells:
        return None
    if len(own_cells) != 1 or own_cells[0].find() is not None:
        return set()
    name = unicodedata.normalize("NFC", own_cells[0].get_text(strip=True))
    # Moodle flattens multiple group names using commas. A comma in the
    # actual name is indistinguishable, so this format proves a single name.
    if not name or "," in name or name.casefold() in _NO_GROUP:
        return set()
    return {name}


async def course_groups(client: httpx.AsyncClient, course_id: int, moodle_user_id: int) -> set[str]:
    """Единственная группа пользователя в курсе либо пустое множество без подтверждения."""
    if type(course_id) is not int or course_id <= 0 or type(moodle_user_id) is not int or moodle_user_id <= 0:
        return set()

    endpoint = _url("/user/index.php")
    for page_index in range(_MAX_PAGES):
        url = endpoint.copy_merge_params({"id": course_id, "page": page_index, "perpage": _PAGE_SIZE})
        document = await _document(client, url)
        if document is None or _session_identity(_config(document)) != (moodle_user_id, course_id, course_id):
            return set()
        forms = document.select(f'form#participantsform[data-course-id="{course_id}"]')
        if len(forms) != 1:
            return set()
        tables = forms[0].select("table#participants")
        if len(tables) != 1:
            return set()

        groups = _own_group(tables[0], url, course_id, moodle_user_id)
        if groups is not None:
            return groups
        pagination = forms[0].select("nav.pagination a.page-link[href]")
        if not any(_link_matches(link, url, endpoint, id=course_id, page=page_index + 1) for link in pagination):
            break
    return set()


def _normalize_group(name: str) -> str:
    return unicodedata.normalize("NFC", name).strip().upper().translate(_GROUP_HYPHENS)


async def course_group_matches(client: httpx.AsyncClient, course_id: int, moodle_user_id: int,
                               expected_name: str, *, allow_profile: bool = False,
                               roster: set[str] | None = None, allow_profile_for_cohort: bool = False) -> bool:
    """Подтвердить группу источника в курсе, где он уже зачислен.

    Дополнительное подтверждение из собственного профиля разрешается только
    для ранее привязанного входа. Импорт материалов может сверить профиль,
    когда Moodle указывает поток или подгруппу без другого учебного кода.
    """
    expected = _normalize_group(expected_name)
    if not expected:
        return False
    if roster is None:
        roster = await course_groups(client, course_id, moodle_user_id)
    if roster:
        names = {_normalize_group(name) for name in roster}
        if not allow_profile_for_cohort:
            return expected in names
        codes = {match.group() for name in names for match in _ACADEMIC_GROUP.finditer(name)}
        if codes - {expected}:
            return False
        if expected in names:
            return True
    if not allow_profile or not _ACADEMIC_GROUP.fullmatch(expected):
        return False
    department = await profile_department(client, course_id, moodle_user_id)
    return expected == _normalize_group(department)

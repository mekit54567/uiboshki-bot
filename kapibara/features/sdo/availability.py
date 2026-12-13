"""Видимые ресурсы и папки из штатного состояния курса Moodle."""

import json
import re

import httpx

from kapibara.features.sdo.membership import _dashboard_session, _url

_METHOD = "core_courseformat_get_state"
_MAX_JSON_BYTES = 2 * 1024 * 1024
_ID = re.compile(r"[1-9][0-9]{0,18}")
_MAX_ID = 2**63 - 1


async def _course_state(client: httpx.AsyncClient, course_id: int) -> dict | None:
    session = await _dashboard_session(client)
    if session is None:
        return None

    url = _url("/lib/ajax/service.php").copy_merge_params({"sesskey": session[1], "info": _METHOD})
    request = [{"index": 0, "methodname": _METHOD, "args": {"courseid": course_id}}]
    try:
        async with client.stream("POST", url, json=request, follow_redirects=False) as response:
            media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if response.status_code != 200 or response.url != url or media_type != "application/json":
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(body) + len(chunk) > _MAX_JSON_BYTES:
                    return {}
                body.extend(chunk)
            reply = json.loads(body)
            if not isinstance(reply, list) or len(reply) != 1 or not isinstance(reply[0], dict):
                return {}
            data = reply[0].get("data")
            if reply[0].get("error") is True:
                return None
            if reply[0].get("error") is not False or not isinstance(data, str):
                return {}
            state = json.loads(data)
    except httpx.HTTPError:
        return None
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _id(value: object) -> int | None:
    # Moodle экспортирует исходные поля PHP напрямую, включая SQL ID в
    # строковом виде. Нормализуем только канонические целые идентификаторы.
    if isinstance(value, str) and _ID.fullmatch(value):
        value = int(value)
    if type(value) is int and 0 < value <= _MAX_ID:
        return value
    return None


def _ids(value: object) -> set[int] | None:
    if not isinstance(value, list):
        return None
    ids = set()
    for item in value:
        item_id = _id(item)
        if item_id is None or item_id in ids:
            return None
        ids.add(item_id)
    return ids


def _modules_in_sections(course: dict, sections: list) -> dict[int, int] | None:
    section_ids = _ids(course.get("sectionlist"))
    if section_ids is None:
        return None

    sections_by_id: dict[int, dict] = {}
    for section in sections:
        if not isinstance(section, dict):
            return None
        section_id = _id(section.get("id"))
        if section_id is None or section_id not in section_ids or section_id in sections_by_id:
            return None
        sections_by_id[section_id] = section
    if sections_by_id.keys() != section_ids:
        return None

    parent_by_module: dict[int, int] = {}
    for section_id, section in sections_by_id.items():
        if not _section_visible(section_id, sections_by_id):
            continue
        module_ids = _ids(section.get("cmlist"))
        if module_ids is None or parent_by_module.keys() & module_ids:
            return None
        parent_by_module.update(dict.fromkeys(module_ids, section_id))
    return parent_by_module


def _section_visible(section_id: int, sections: dict[int, dict]) -> bool:
    seen = set()
    while section_id not in seen:
        seen.add(section_id)
        section = sections.get(section_id)
        if (section is None or section.get("visible") is not True or section.get("uservisible") is False
                or section.get("hasrestrictions") is True or section.get("availabilityinfo")):
            return False
        parent = section.get("parentsectionid")
        if parent is None or parent == "0" or (type(parent) is int and parent == 0):
            return True
        parent_id = _id(parent)
        if parent_id is None:
            return False
        section_id = parent_id
    return False


def _is_open_module(module: dict, module_id: int) -> bool:
    kind = module.get("module")
    if (
        kind not in ("resource", "folder")
        or module.get("plugin") != f"mod_{kind}"
        or module.get("visible") is not True
        or module.get("uservisible") is not True
        or module.get("accessvisible") is not True
        or module.get("stealth") is not False
        or module.get("hascmrestrictions") is True
        or module.get("availabilityinfo")
    ):
        return False
    url = module.get("url")
    if not isinstance(url, str):
        return False
    expected = _url(f"/mod/{kind}/view.php").copy_merge_params({"id": module_id})
    try:
        return _url("/").join(url) == expected
    except httpx.InvalidURL:
        return False


async def course_module_scope(client: httpx.AsyncClient, course_id: int) -> set[int] | None:
    """Фильтр штатных ресурсов Moodle. None — AJAX недоступен.

    Учитываем признаки скрытия и ограничений на модулях и разделах.
    Пустой результат из доступного состояния запрещает импорт всего курса.
    """
    if type(course_id) is not int or course_id <= 0:
        return set()
    state = await _course_state(client, course_id)
    if state is None:
        return None
    course, sections, modules = state.get("course"), state.get("section"), state.get("cm")
    if not isinstance(course, dict) or not isinstance(sections, list) or not isinstance(modules, list):
        return set()
    if _id(course.get("id")) != course_id:
        return set()
    parent_by_module = _modules_in_sections(course, sections)
    if parent_by_module is None:
        return set()

    seen: set[int] = set()
    open_modules: set[int] = set()
    for module in modules:
        if not isinstance(module, dict):
            return set()
        module_id, section_id = _id(module.get("id")), _id(module.get("sectionid"))
        if module_id is None or module_id in seen:
            return set()
        seen.add(module_id)
        if (
            section_id is not None
            and section_id == parent_by_module.get(module_id)
            and _is_open_module(module, module_id)
        ):
            open_modules.add(module_id)
    return open_modules


async def open_course_modules(client: httpx.AsyncClient, course_id: int) -> set[int]:
    return await course_module_scope(client, course_id) or set()

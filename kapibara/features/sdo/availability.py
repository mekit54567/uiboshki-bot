"""Видимые ресурсы и папки из штатного состояния курса Moodle."""

import json

import httpx

from kapibara.features.sdo.membership import _dashboard_session, _url

_METHOD = "core_courseformat_get_state"
_MAX_JSON_BYTES = 2 * 1024 * 1024


async def _course_state(client: httpx.AsyncClient, course_id: int) -> dict:
    session = await _dashboard_session(client)
    if session is None:
        return {}

    url = _url("/lib/ajax/service.php").copy_merge_params({"sesskey": session[1], "info": _METHOD})
    request = [{"index": 0, "methodname": _METHOD, "args": {"courseid": course_id}}]
    try:
        async with client.stream("POST", url, json=request, follow_redirects=False) as response:
            media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if response.status_code != 200 or response.url != url or media_type != "application/json":
                return {}
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(body) + len(chunk) > _MAX_JSON_BYTES:
                    return {}
                body.extend(chunk)
            reply = json.loads(body)
            if not isinstance(reply, list) or len(reply) != 1 or not isinstance(reply[0], dict):
                return {}
            data = reply[0].get("data")
            if reply[0].get("error") is not False or not isinstance(data, str):
                return {}
            state = json.loads(data)
    except (ValueError, httpx.HTTPError):
        return {}
    return state if isinstance(state, dict) else {}


def _ids(value: object) -> set[int] | None:
    if not isinstance(value, list) or any(type(item) is not int or item <= 0 for item in value):
        return None
    ids = set(value)
    return ids if len(ids) == len(value) else None


def _modules_in_sections(course: dict, sections: list) -> dict[int, int] | None:
    section_ids = _ids(course.get("sectionlist"))
    if section_ids is None:
        return None

    parent_by_module: dict[int, int] = {}
    seen_sections: set[int] = set()
    for section in sections:
        if not isinstance(section, dict):
            return None
        section_id = section.get("id")
        if type(section_id) is not int or section_id not in section_ids or section_id in seen_sections:
            return None
        seen_sections.add(section_id)
        if section.get("visible") is not True:
            continue
        module_ids = _ids(section.get("cmlist"))
        if module_ids is None or parent_by_module.keys() & module_ids:
            return None
        parent_by_module.update(dict.fromkeys(module_ids, section_id))
    return parent_by_module if section_ids == seen_sections else None


def _is_open_module(module: dict, module_id: int) -> bool:
    kind = module.get("module")
    if (
        kind not in ("resource", "folder")
        or module.get("plugin") != f"mod_{kind}"
        or module.get("visible") is not True
        or module.get("uservisible") is not True
        or module.get("accessvisible") is not True
        or module.get("stealth") is not False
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


async def open_course_modules(client: httpx.AsyncClient, course_id: int) -> set[int]:
    """ID видимых ресурсов и папок курса с положительным accessvisible.

    С Moodle 5.1 accessvisible может подтверждать доступ текущего студента.
    Ни в одной из этих версий поле не подтверждает условия родительского
    раздела. Для общей публикации нужен отдельный доверенный перечень модулей
    группы или проверка доступа каждого читателя через СДО.
    """
    if type(course_id) is not int or course_id <= 0:
        return set()
    state = await _course_state(client, course_id)
    course, sections, modules = state.get("course"), state.get("section"), state.get("cm")
    if not isinstance(course, dict) or not isinstance(sections, list) or not isinstance(modules, list):
        return set()
    if type(course.get("id")) is not int or course["id"] != course_id:
        return set()
    parent_by_module = _modules_in_sections(course, sections)
    if parent_by_module is None:
        return set()

    seen: set[int] = set()
    open_modules: set[int] = set()
    for module in modules:
        if not isinstance(module, dict):
            return set()
        module_id, section_id = module.get("id"), module.get("sectionid")
        if type(module_id) is not int or module_id <= 0 or module_id in seen:
            return set()
        seen.add(module_id)
        if (
            type(section_id) is int
            and section_id == parent_by_module.get(module_id)
            and _is_open_module(module, module_id)
        ):
            open_modules.add(module_id)
    return open_modules

"""Дедлайны СДО для других групп по подтверждённым входам студентов."""

import asyncio
import html
import logging

from kapibara.core.locks import lock
from kapibara.core.tasks import spawn
from kapibara.features.sdo import net as sdo_net
from kapibara.core.errors import NETWORK, aside

logger = logging.getLogger(__name__)
MAX_COURSES = 30
MAX_DONORS = 4
_pending: set[int] = set()


def _group_name(name: str) -> str:
    return html.unescape(name).strip().upper().replace("–", "-").replace("—", "-")


def _event_course(event: dict) -> int | None:
    course = event.get("course")
    cid = course.get("id") if isinstance(course, dict) else None
    return cid if type(cid) is int and cid > 1 else None


def _group_events(events: list[dict], courses: set[int], name: str) -> list[dict]:
    from kapibara.features.sdo import parser

    selected = {}
    for event in events:
        if _event_course(event) not in courses or event.get("userid", -1) not in (0, None):
            continue
        group_id = event.get("groupid", -1)
        if group_id not in (0, None):
            group_name = event.get("groupname")
            if type(group_id) is not int or group_id <= 0 or not isinstance(group_name, str) or _group_name(group_name) != name:
                continue
        url = event.get("url")
        activity = parser.deadline_activity(url) if isinstance(url, str) else None
        if not activity:
            continue
        event_type = event.get("eventtype")
        component = f"mod_{activity['module']}"
        if not isinstance(event_type, str) or (component, event_type) not in parser.DEADLINE_EVENTS:
            continue
        if event.get("visible") != 1:
            continue
        if type(event.get("id")) is not int or event["id"] <= 0 or type(event.get("timestart")) is not int:
            continue
        key = (activity["cmid"], event_type)
        if key not in selected or group_id:
            selected[key] = dict(event, component=component, url=activity["url"])
    items = parser.parse_calendar_events(list(selected.values()))
    # Это отфильтрованный снимок одного участника: исчезновение с него не
    # отменяет дедлайн у всей группы и не меняет общее время открытия тестов.
    return [dict(item, calendar=False) for item in items]


async def _calendar_items(cookie: str, group_name: str, *, allow_profile: bool) -> list[dict] | None:
    from kapibara.features.sdo import files, membership, parser

    name = _group_name(group_name)
    async with sdo_net.client(cookie) as client:
        client.follow_redirects = False
        moodle_id = await membership.current_user_id(client)
        if moodle_id is None:
            return None
        events = await parser.fetch_calendar_events(client)
        if events is None:
            raise RuntimeError("календарь СДО по AJAX недоступен")
        courses = list(dict.fromkeys(cid for event in events if (cid := _event_course(event))))[:MAX_COURSES]
        confirmed = set()
        enrolled: set[int] | None = None
        for cid in courses:
            names = await membership.course_groups(client, cid, moodle_id)
            if allow_profile and not names and enrolled is None:
                enrolled = {course["id"] for course in await files.list_courses(client) if type(course["id"]) is int}
            if await membership.course_group_matches(client, cid, moodle_id, name, roster=names,
                                                     allow_profile=enrolled is not None and cid in enrolled):
                confirmed.add(cid)
    return _group_events(events, confirmed, name) if confirmed else None


def request(group_id: int | None) -> None:
    """Начать общий синк после подключения личного СДО."""
    from database.groups import home

    if group_id and group_id != home() and group_id not in _pending:
        _pending.add(group_id)
        spawn(_requested(group_id), name="sdo_group_deadlines")


async def _requested(group_id: int) -> None:
    try:
        await sync_group(group_id)
    finally:
        _pending.discard(group_id)


async def sync_group(group_id: int) -> dict:
    """Синк одной группы по календарю с подтверждённым участием в курсах."""
    from database.groups import home

    if not group_id or group_id == home():
        return {"error": "своя группа синкается общим входом"}
    async with lock("sdo_group_deadlines", group_id):
        return await _sync_group(group_id)


async def _sync_group(group_id: int) -> dict:
    from kapibara.core import crypto
    from kapibara.features.sdo import parser as sdo_parser
    from kapibara.features.sdo import check as sdo_check
    from database import get_group, get_group_donors, sdo_materials

    group = await get_group(group_id)
    if not group:
        return {"error": "группа не найдена"}
    donors = await get_group_donors(group_id, include_personal=True)
    last = "нет входа СДО с подтверждённой группой"
    tried = False
    for donor in sorted(donors, key=lambda row: not row["share"])[:MAX_DONORS]:
        cookie = crypto.decrypt(donor["cookie_enc"])
        if not cookie:
            continue
        scope = group_id, donor["link_generation"]
        allow_profile = await sdo_materials.connection(donor["user_id"], require_group=True) == scope
        tried = True
        try:
            async with asyncio.timeout(45):
                items = await _calendar_items(cookie, group["name"], allow_profile=allow_profile)
        except sdo_parser.SdoSessionExpired:
            last = "вход погас"
            continue                                    # keepalive сам пометит и напишет человеку
        except (*NETWORK, TimeoutError, RuntimeError, ValueError, KeyError, TypeError) as e:
            last = type(e).__name__
            continue
        if items is None:
            continue
        if await sdo_materials.connection(donor["user_id"], require_group=allow_profile) != scope:
            continue
        res = await sdo_parser.apply_items(items, group_id=group_id)
        res["donor"] = donor["user_id"]
        await sdo_check.note(group_id, True)            # «СДО проверено в …» во вкладке «Сдать»
        logger.info(f"СДО группы {group_id}: +{res['added']}, обновлено {res['updated']}")
        return res
    if tried:
        await sdo_check.note(group_id, False)           # «СДО не ответил, показываю сроки от …»
    return {"error": last, "added": 0, "updated": 0, "new_ids": [], "moved": {}}


async def sync_all(bot=None) -> dict[int, dict]:
    """Группы с живыми входами СДО; новые задания — людям группы."""
    from kapibara.features.notifications import new_tasks
    from database import get_sharing_groups
    out = {}
    for gid in await get_sharing_groups(include_personal=True):
        res = await sync_group(gid)
        out[gid] = res
        if bot and (res.get("new_ids") or res.get("moved")):
            with aside(logger, f"новые задания группы {gid}"):
                await new_tasks.announce(bot, res["new_ids"], res["moved"])
    return out

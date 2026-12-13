"""Синхронизация выбранной в Капибаре группы с личным входом в СДО."""

import asyncio
import logging
import re

import httpx

from kapibara.features.groups import groups
from kapibara.features.sdo import accounts, courses, files, membership
from kapibara.features.sdo.net import SdoSessionExpired

logger = logging.getLogger(__name__)
_ACADEMIC_GROUP = re.compile(r"[А-ЯЁ]{2,9}-[0-9]{2,3}-[0-9]{2}")
_HYPHENS = str.maketrans("‐‑‒–—−", "------")
_BEFORE_FIRST_USER = -(2**63)
_pending_cursor = _BEFORE_FIRST_USER


def _academic(name: str) -> str:
    name = name.strip().upper().translate(_HYPHENS)
    return name if _ACADEMIC_GROUP.fullmatch(name) else ""


async def _find_group(client: httpx.AsyncClient) -> dict | None:
    user_id = await membership.current_user_id(client)
    if user_id is None:
        return None
    course_ids = [course["id"] for course in await files.list_courses(client)
                  if type(course["id"]) is int and not courses.is_old_semester(course["name"])][:4]
    profiles = await asyncio.gather(*(membership.profile_department(client, cid, user_id) for cid in course_ids))
    names = {_academic(name) for name in profiles} - {""}
    if not names:
        rosters = await asyncio.gather(*(membership.course_groups(client, cid, user_id) for cid in course_ids))
        names = {_academic(name) for roster in rosters for name in roster} - {""}
    if len(names) != 1:
        return None
    name = next(iter(names))
    matches = [group for group in await groups.search(name) if _academic(group["name"]) == name]
    return matches[0] if len(matches) == 1 else None


async def resolve(cookie: str) -> dict | None:
    """Временный сбой проверки группы не блокирует личный вход и баллы."""
    try:
        async with asyncio.timeout(12), accounts.client_for(cookie) as client:
            client.follow_redirects = False
            return await _find_group(client)
    except (TimeoutError, httpx.HTTPError, SdoSessionExpired, KeyError, TypeError, ValueError) as exc:
        logger.info("СДО: проверка группы отложена (%s)", type(exc).__name__)
        return None


def sync_group_data(user_id: int, group_id: int) -> None:
    from kapibara.features.groups import sync as group_sync
    from kapibara.features.sdo import materials

    group_sync.request(group_id)
    materials.request(user_id, import_files=True)


async def reconcile_pending() -> None:
    """Привязать группу для старых и ещё не определившихся входов без переподключения."""
    from database.sdo import bind_sdo_group, pending_sdo_groups

    global _pending_cursor
    batch = await pending_sdo_groups(_pending_cursor, 6)
    _pending_cursor = batch[-1]["user_id"] if len(batch) == 6 else _BEFORE_FIRST_USER
    for row in batch:
        if cookie := accounts.decrypt(row["cookie_enc"]):
            group = await resolve(cookie)
            if group and await bind_sdo_group(row["user_id"], row["link_generation"], group):
                sync_group_data(row["user_id"], group["id"])

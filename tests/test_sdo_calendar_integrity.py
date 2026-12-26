"""Потеря доступа к части календаря не означает отмену задания для всех."""
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from kapibara.features.schedule import parser as schedule
from kapibara.features.sdo import accounts, parser
from kapibara.features.sdo.parser import fetch_calendar_deadlines
from tests.test_sdo_calendar import _event


async def _saved_deadline(db):
    due = (datetime.now(parser.TZ).date() + timedelta(days=31)).isoformat()
    did = await db.add_deadline("Проект", "", due, "18:00", 0, external_id="sdo:91")
    await db.add_deadline_reminder(201, did, due + " 15:00")
    await db.set_deadline_done(did, 202, True)
    await db.set_deadline_mine(203, did, "Мой проект", "", due, "12:00")
    return did


async def _assert_saved(db, did):
    assert await db.get_deadline(did)
    assert did in await db.get_user_deadline_reminders(201)
    assert await db.is_deadline_done(did, 202)
    assert (await db.get_deadline_mine(203))[did]["subject"] == "Мой проект"


async def test_personal_fallback_is_not_proof_of_removal(db, monkeypatch):
    from kapibara.core import config

    monkeypatch.setattr(config, "STAROSTA_IDS", (101,))
    monkeypatch.setattr(parser, "SDO_SESSION_COOKIE", "synthetic-shared")
    monkeypatch.setattr(accounts, "SDO_SESSION_COOKIE", "synthetic-shared")
    monkeypatch.setattr(schedule, "get_group_subjects", AsyncMock(return_value=[]))
    await db.save_sdo_session(101, accounts.encrypt("synthetic-personal"))
    await accounts.note_shared(False)
    did = await _saved_deadline(db)

    async def calendar(cookie):
        events = [_event(92, "Практика", "mod_assign", "due", 5)]
        return parser.parse_calendar_events(events)

    monkeypatch.setattr(parser, "fetch_calendar_deadlines", calendar)
    for i in range(parser.GONE_AFTER):
        result = await parser.sync_deadlines()
        assert result["via"] == 101 and result["added"] == int(i == 0)
    await _assert_saved(db, did)
    assert not result["gone"] and not await db.get_setting("sdo_missing")

    # В полном календаре основной группы отмена по-прежнему действует.
    await accounts.note_shared(True)
    for _ in range(parser.GONE_AFTER - 1):
        assert not (await parser.sync_deadlines())["gone"]
        await _assert_saved(db, did)
    assert (await parser.sync_deadlines())["gone"] == ["Проект"]
    assert not await db.get_deadline(did)


@pytest.mark.parametrize("failure", ["missing_weeks", "missing_days", "no_events", "http_error", "timeout"])
async def test_incomplete_month_cannot_erase_a_deadline(db, monkeypatch, failure):
    did = await _saved_deadline(db)
    monkeypatch.setattr(parser, "SDO_SESSION_COOKIE", "synthetic-shared")
    monkeypatch.setattr(schedule, "get_group_subjects", AsyncMock(return_value=[]))
    seen = []

    def respond(request):
        if request.url.path == "/my/":
            return httpx.Response(200, text='<script>M.cfg={"sesskey":"example"}</script>')
        if request.url.path == "/calendar/view.php":
            seen.append("upcoming")
            return httpx.Response(200, text="""
                <div class="usermenu"></div>
                <div data-type="event" data-event-component="mod_assign" data-event-eventtype="due"
                     data-event-id="92" data-event-title="Практика">
                  <a href="/calendar/view.php?time=4102444800">Когда</a>
                </div>""")
        assert request.url.path == "/lib/ajax/service.php"
        month = json.loads(request.content)[0]["args"]["month"]
        first = datetime.now(parser.TZ).month
        seen.append("first" if month == first else "next")
        day = {"events": [_event(92, "Практика", "mod_assign", "due", 0)] if month == first else []}
        data = {"weeks": [{"days": [day]}]}
        status = 200
        if month == first % 12 + 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("test")
            if failure == "missing_weeks":
                data.clear()
            if failure == "missing_days":
                data["weeks"][0].clear()
            if failure == "no_events":
                day.clear()
            if failure == "http_error":
                status = 503
        return httpx.Response(status, json=[{"error": False, "data": data}])

    monkeypatch.setattr(parser.sdo_net, "client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    # conftest заменяет весь календарь заглушкой. Здесь подменён только транспорт.
    monkeypatch.setattr(parser, "fetch_calendar_deadlines", fetch_calendar_deadlines)
    for _ in range(parser.GONE_AFTER):
        result = await parser.sync_deadlines()
    await _assert_saved(db, did)
    assert seen == ["first", "next", "upcoming"] * parser.GONE_AFTER
    assert not result["gone"] and not await db.get_setting("sdo_missing")
    assert await db.get_deadline_by_external_id("sdo:92")


async def test_positive_partial_observation_breaks_missing_streak(db):
    did = await _saved_deadline(db)
    other = {"calendar": True, "external_id": "sdo:92"}
    assert not await parser.drop_vanished([other])
    assert not await parser.drop_vanished([{"external_id": "sdo:91"}])
    assert not await parser.drop_vanished([other])
    await _assert_saved(db, did)

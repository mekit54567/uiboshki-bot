"""Потеря доступа к части календаря не означает отмену задания для всех."""
import calendar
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
    due = (parser.datetime.now(parser.TZ).date() + timedelta(days=31)).isoformat()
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
        return [dict(item, window_end=parser.calendar_end()) for item in parser.parse_calendar_events(events)]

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
    expected = (["first", "next", "upcoming"] if failure in ("timeout", "http_error") else
                ["first"] + ["next"] * (parser.CALENDAR_MONTHS - 1))
    assert seen == expected * parser.GONE_AFTER
    assert not result["gone"] and not await db.get_setting("sdo_missing")
    assert await db.get_deadline_by_external_id("sdo:92")


async def test_positive_partial_observation_breaks_missing_streak(db):
    did = await _saved_deadline(db)
    other = {"calendar": True, "window_end": parser.calendar_end(), "external_id": "sdo:92"}
    assert not await parser.drop_vanished([other])
    assert json.loads(await db.get_setting("sdo_missing")) == {"sdo:91": 1}
    assert not await parser.drop_vanished([{"external_id": "sdo:91"}])
    assert not await parser.drop_vanished([other])
    await _assert_saved(db, did)


def _month(year, month):
    weeks = []
    for week in calendar.Calendar().monthdayscalendar(year, month):
        days = []
        for day in filter(None, week):
            date = datetime(year, month, day, tzinfo=parser.TZ)
            days.append({"mday": day, "year": year, "yday": date.timetuple().tm_yday - 1,
                         "timestamp": int(date.timestamp()), "hasevents": False, "events": []})
        weeks.append({"days": days})
    return {"year": year, "month": month, "initialeventsloaded": True, "weeks": weeks}


@pytest.mark.parametrize("start_year, defect", [
    (2026, None), (2027, None), (2027, "missing_leap_day"), (2027, "single_week"),
    (2027, "single_day"), (2027, "duplicate"), (2027, "wrong_month"), (2027, "wrong_day"),
    (2027, "event_id_only"), (2027, "missing_time"), (2027, "empty_despite_flag"),
    (2027, "not_loaded"), (2027, "legacy"), (2027, "missing_component"), (2027, "bad_year"),
])
async def test_window_across_new_year_needs_every_day_for_removal(db, monkeypatch, start_year, defect):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(start_year, 12, 14, 12, tzinfo=tz)

    calls = []

    def respond(request):
        if request.url.path == "/my/":
            return httpx.Response(200, text='<script>M.cfg={"sesskey":"example"}</script>')
        assert request.url.path == "/lib/ajax/service.php"
        args = json.loads(request.content)[0]["args"]
        year, month = args["year"], args["month"]
        calls.append((year, month))
        data = _month(year, month)
        if month == 1:
            day = data["weeks"][0]["days"][0]
            event = _event(92, "Практика", "mod_assign", "due", 0)
            event["timestart"] = day["timestamp"] + 3600
            day.update(hasevents=True, events=[event])
        if month == 2:
            weeks = data["weeks"]
            days = [d for w in weeks for d in w["days"]]
            assert len(days) == (29 if start_year == 2027 else 28)
            if defect == "missing_leap_day":
                weeks[-1]["days"].pop()
            elif defect == "single_week":
                data["weeks"] = weeks[:1]
            elif defect == "single_day":
                data["weeks"] = [{"days": days[:1]}]
            elif defect == "duplicate":
                days[-1].update(days[-2])
            elif defect == "wrong_month":
                data = _month(year, 1)
            elif defect == "wrong_day":
                days[0]["timestamp"] += 86400
            elif defect == "event_id_only":
                event = _event(93, "Семинар", "mod_assign", "due", 0)
                event["timestart"] = days[0]["timestamp"] + 3600
                days[0].update(hasevents=True, events=[{"id": 77}, event])
            elif defect == "missing_component":
                days[0].update(hasevents=True, events=[{"id": 77, "eventtype": "due", "name": "Проект",
                                                       "timestart": days[0]["timestamp"]}])
            elif defect == "bad_year":
                data["year"] -= 1
            elif defect == "missing_time":
                days[0].update(hasevents=True, events=[{"id": 77, "component": "mod_assign", "eventtype": "due"}])
            elif defect == "empty_despite_flag":
                days[0]["hasevents"] = True
            elif defect == "not_loaded":
                data["initialeventsloaded"] = False
            elif defect == "legacy":
                data = {"weeks": [{"days": [{"events": []}]}]}
        return httpx.Response(200, json=[{"error": False, "data": data}])

    monkeypatch.setattr(parser, "datetime", Clock)
    monkeypatch.setattr(parser, "SDO_SESSION_COOKIE", "synthetic-shared")
    monkeypatch.setattr(parser, "fetch_calendar_deadlines", fetch_calendar_deadlines)
    monkeypatch.setattr(parser.sdo_net, "client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    did = await _saved_deadline(db)
    for i in range(parser.GONE_AFTER):
        result = await parser.sync_deadlines()
        assert result["added"] == int(i == 0) * (2 if defect == "event_id_only" else 1)
    assert calls == [(start_year, 12), *((start_year + 1, m) for m in range(1, 5))] * parser.GONE_AFTER
    assert await db.get_deadline_by_external_id("sdo:92")
    if defect:
        await _assert_saved(db, did)
        assert not await db.get_setting("sdo_missing")
    else:
        assert result["gone"] == ["Проект"]


async def test_december_response_cannot_remove_a_task_in_new_january_window(db, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2028, 1, 1, tzinfo=tz)

    monkeypatch.setattr(parser, "datetime", Clock)
    did = await db.add_deadline("Май", "", "2028-05-01", "18:00", 0, external_id="sdo:91")
    await db.set_setting("sdo_missing", json.dumps({"sdo:91": 1}))
    old = {"calendar": True, "window_end": parser.calendar_end(datetime(2027, 12, 31)), "external_id": "sdo:92"}
    assert not await parser.drop_vanished([old])
    assert await db.get_deadline(did)


async def test_partial_observation_keeps_legacy_counts_for_other_tasks(db):
    await db.set_setting("sdo_missing", json.dumps({"sdo:91": 1, "sdo:92": 1}))
    await db.set_setting("sdo_missing:77", json.dumps({"sdo:77:91": 1}))
    assert not await parser.drop_vanished([{"calendar": True, "external_id": "sdo:91"}], allow_removal=False)
    assert json.loads(await db.get_setting("sdo_missing")) == {"sdo:92": 1}
    assert json.loads(await db.get_setting("sdo_missing:77")) == {"sdo:77:91": 1}


@pytest.mark.parametrize("old", ["broken", "null", '{"sdo:91": "1"}', '{"sdo:91": 100}'])
async def test_bad_counter_is_not_proof_of_removal(db, old):
    did = await _saved_deadline(db)
    await db.set_setting("sdo_missing", old)
    seen = {"calendar": True, "window_end": parser.calendar_end(), "external_id": "sdo:92"}
    assert not await parser.drop_vanished([seen])
    await _assert_saved(db, did)
    assert json.loads(await db.get_setting("sdo_missing")) == {"sdo:91": 1}


@pytest.mark.parametrize("fail", [False, True])
async def test_calendar_request_count_and_failed_fallback(db, monkeypatch, fail):
    did = await _saved_deadline(db)
    await db.set_setting("sdo_missing", json.dumps({"sdo:91": 1}))
    monkeypatch.setattr(parser, "SDO_SESSION_COOKIE", "synthetic-shared")
    monkeypatch.setattr(parser, "fetch_calendar_deadlines", fetch_calendar_deadlines)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/my/":
            return httpx.Response(200, text='<script>M.cfg={"sesskey":"example"}</script>')
        if fail:
            return httpx.Response(503)
        # Неделя с пустой ячейкой и днём без событий. Не нужна загрузка HTML.
        days = [{"iscurrentmonth": False}, {"events": []}]
        return httpx.Response(200, json=[{"error": False, "data": {"weeks": [{"days": days}]}}])

    monkeypatch.setattr(parser.sdo_net, "client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    result = await parser.sync_deadlines()
    if fail:
        assert calls == ["/my/", "/lib/ajax/service.php", "/calendar/view.php"]
        assert result["error"] and not result["expired"]
    else:
        assert calls == ["/my/"] + ["/lib/ajax/service.php"] * parser.CALENDAR_MONTHS
        assert not result["expired"] and not result["gone"]
    await _assert_saved(db, did)
    assert json.loads(await db.get_setting("sdo_missing")) == {"sdo:91": 1}

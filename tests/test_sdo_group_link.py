import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from database import groups
from database.sdo import bind_sdo_group, bound_sdo_group, get_group_donors
from kapibara.features.sdo import accounts, files, group_link, membership
from tests.test_webapp_home import BOT_TOKEN, _make_init_data
from webapp import deps, server

GROUP = {"id": 7689443, "name": "БСБО-22-26"}
OTHER = {"id": 4928, "name": "УИБО-03-24"}


@pytest.mark.asyncio
async def test_group_discovery_uses_the_linked_students_course_profile(monkeypatch):
    config = {"wwwroot": membership.SDO_BASE_URL, "userId": 701, "courseId": 41,
              "contextInstanceId": 41, "sesskey": "synthetic-session"}

    def moodle(request):
        assert request.url.path == "/user/view.php"
        assert request.url.params["id"] == "701"
        assert request.url.params["course"] == "41"
        return httpx.Response(200, html=(
            f"<head><script>M.cfg = {json.dumps(config)};</script></head>"
            '<div class="userprofile"><div class="profile_tree"><section class="node_category"><div class="card-body">'
            '<ul><li class="contentnode"><dl><dt>Подразделение (группа)</dt><dd>БСБО‑22‑26</dd></dl></li></ul>'
            '</div></section></div></div>'
        ))

    monkeypatch.setattr(membership, "current_user_id", AsyncMock(return_value=701))
    monkeypatch.setattr(files, "list_courses", AsyncMock(return_value=[{"id": 41, "name": "Дискретная математика"}]))
    monkeypatch.setattr(group_link.groups, "search", AsyncMock(return_value=[GROUP]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(moodle)) as client:
        assert await group_link._find_group(client) == GROUP
        config["userId"] = 702
        monkeypatch.setattr(membership, "course_groups", AsyncMock(return_value=set()))
        assert await group_link._find_group(client) is None


@pytest.mark.asyncio
async def test_connect_switches_to_moodle_group_and_pins_profile_until_disconnect(db, monkeypatch):
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(deps, "tg_bot", lambda: None)
    monkeypatch.setattr(accounts, "check", AsyncMock(return_value=True))
    monkeypatch.setattr(group_link, "resolve", AsyncMock(return_value=GROUP))
    sync = Mock()
    monkeypatch.setattr(group_link, "sync_group_data", sync)
    for group in (GROUP, OTHER):
        await groups.upsert_group(group["id"], group["name"])
    await db.upsert_user(222, "", "")
    await db.set_user_group(222, OTHER["id"])
    await db.add_file("Материалы группы", "Дискретная математика", "test-file", "test.pdf", 222, group_id=GROUP["id"])
    await db.add_file("Другая группа", "Другой курс", "other-file", "other.pdf", 222, group_id=OTHER["id"])
    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data()}
    response = client.post("/api/v1/sdo/connect", json={"cookie": "SyntheticCookie2026", "agree": True}, headers=headers)

    assert response.status_code == 200 and response.json()["group_changed"]
    assert response.json()["sdo_group"] == GROUP
    assert response.json()["share"] is True
    sync.assert_called_once_with(222, GROUP["id"])
    assert await groups.get_user_group(222) == GROUP["id"]
    assert [r["title"] for r in client.get("/api/v1/files", headers=headers).json()["items"]] == ["Материалы группы"]
    blocked = client.post("/api/v1/me/group", json={"id": OTHER["id"]}, headers=headers)
    assert blocked.status_code == 409 and GROUP["name"] in blocked.json()["detail"]
    assert "Неделя" in blocked.json()["detail"]
    assert await groups.get_user_group(222) == GROUP["id"]
    assert client.post("/api/v1/sdo/disconnect", headers=headers).status_code == 200
    assert client.post("/api/v1/me/group", json={"id": OTHER["id"]}, headers=headers).status_code == 200


@pytest.mark.asyncio
async def test_group_backfill_keeps_cookie_and_a_previous_generation_cannot_move_account(db, monkeypatch):
    monkeypatch.setattr(group_link, "_pending_cursor", group_link._BEFORE_FIRST_USER)
    monkeypatch.setattr(group_link, "resolve", AsyncMock(return_value=GROUP))
    monkeypatch.setattr(group_link, "sync_group_data", Mock())
    await db.upsert_user(227, "", "")
    cookie = accounts.encrypt("SyntheticCookie2026")
    await db.save_sdo_session(227, cookie)
    previous = await db.get_sdo_session(227)
    await group_link.reconcile_pending()
    assert await db.get_sdo_session(227) == previous
    assert await bound_sdo_group(227) == GROUP
    assert len(await get_group_donors(GROUP["id"], include_personal=True)) == 1
    await db.set_sdo_share(227, False)
    assert not await get_group_donors(GROUP["id"], include_personal=True)
    await db.save_sdo_session(227, cookie, group=OTHER)
    assert not await bind_sdo_group(227, previous["link_generation"], GROUP)
    assert await bound_sdo_group(227) == OTHER


@pytest.mark.asyncio
async def test_grades_require_personal_sdo_even_for_owner(db, monkeypatch):
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(deps, "tg_bot", lambda: None)
    shared = AsyncMock(return_value="shared-login")
    monkeypatch.setattr(accounts, "cookie_for", shared)
    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data(user={"id": 111, "first_name": "Test"})}
    assert client.get("/api/v1/sdo/grades", headers=headers).status_code == 403
    shared.assert_not_called()

"""Этап 1 (в): задания СДО другой группы по входу, которым поделились;
одна лекция у разных групп — один конспект; файлы — в группу загрузившего."""
import pytest
from fastapi.testclient import TestClient

from kapibara.core import config
from kapibara.features.sdo import parser as sdo_parser

HOME = config.HOME_GROUP_ID
OTHER = 5001
DONOR, MATE, STRANGER = 401, 402, 403


@pytest.fixture
async def group(db, monkeypatch):
    from kapibara.features.sdo import accounts as sdo_accounts
    from database.groups import upsert_group
    await upsert_group(OTHER, "УИБО-01-24")
    for uid, gid in ((DONOR, OTHER), (MATE, OTHER), (STRANGER, HOME)):
        await db.upsert_user(uid, "", f"u{uid}")
        await db.set_user_group(uid, gid)
    await db.save_sdo_session(DONOR, sdo_accounts.encrypt("A" * 26))
    _confirm_group(monkeypatch)
    return db


def _confirm_group(monkeypatch):
    from kapibara.features.sdo import membership

    async def current_user_id(client):
        return 37

    async def course_groups(client, course_id, moodle_user_id):
        assert moodle_user_id == 37
        return {"УИБО-01-24"} if course_id == 411 else {"УИБО-99-24"}

    monkeypatch.setattr(membership, "current_user_id", current_user_id)
    monkeypatch.setattr(membership, "course_groups", course_groups)


def _events(*ids):
    import time
    return [{"id": i, "component": "mod_assign", "eventtype": "due", "name": f"Практика {i}",
             "course": {"id": 411, "fullname": "Финансовый анализ"},
             "url": f"{config.SDO_BASE_URL}/mod/assign/view.php?id={i}",
             "visible": 1, "userid": None, "groupid": None,
             "timestart": int(time.time()) + 86400 * 3} for i in ids]


@pytest.mark.asyncio
async def test_group_deadlines_follow_explicit_sharing_after_verification(group, monkeypatch):
    from kapibara.features.groups import sync as group_sync
    db = group
    got_cookie = []

    async def calendar(client):
        got_cookie.append(client.cookies.get("MoodleSession"))
        return _events(7, 8)

    async def subjects(*a, **k):
        return ["Финансовый анализ"]

    monkeypatch.setattr(sdo_parser, "fetch_calendar_events", calendar)
    monkeypatch.setattr("kapibara.features.schedule.parser.get_group_subjects", subjects)
    assert await db.get_sharing_groups() == []                               # не согласился — синка нет
    assert (await group_sync.sync_group(OTHER))["error"]
    assert await db.set_sdo_share(DONOR, True)
    assert await db.get_sharing_groups() == [OTHER]
    res = await group_sync.sync_group(OTHER)
    assert (res["added"], res["donor"]) == (2, DONOR) and got_cookie[-1] == "A" * 26
    mate = await db.get_active_deadlines(MATE)
    assert len(mate) == 2 and all(d["group_id"] == OTHER for d in mate)
    assert mate[0]["external_id"] == f"sdo:{OTHER}:7"                         # у каждой группы своё задание
    assert await db.get_active_deadlines(STRANGER) == []                      # УИБО-03-24 их не видит
    assert (await group_sync.sync_group(OTHER))["added"] == 0                 # повтор — без дублей


@pytest.mark.asyncio
async def test_first_verified_login_syncs_group_deadlines_and_rejects_personal_overrides(group, monkeypatch):
    from kapibara.features.groups import sync as group_sync
    from kapibara.features.sdo import accounts as sdo_accounts, files

    await group.save_sdo_session(DONOR, sdo_accounts.encrypt("A" * 26),
                                 group={"id": OTHER, "name": "УИБО-01-24"})
    base, common = _events(7, 8)
    override = dict(base, id=90, groupid=21, groupname="УИБО-01-24", timestart=base["timestart"] + 3600)
    personal = dict(base, id=91, userid=37)
    wrong_group = dict(base, id=92, groupid=22, groupname="УИБО-99-24")
    wrong_course = dict(base, id=93, course={"id": 412, "fullname": "Финансовый анализ"})
    no_scope = dict(base, id=94)
    no_scope.pop("userid")

    async def calendar(client):
        return [override, personal, wrong_group, wrong_course, no_scope, base, common]

    async def subjects(*a, **k):
        return ["Финансовый анализ"]

    async def unused_courses(client):
        pytest.fail("Группа уже указана в списке участников курса")

    monkeypatch.setattr(sdo_parser, "fetch_calendar_events", calendar)
    monkeypatch.setattr("kapibara.features.schedule.parser.get_group_subjects", subjects)
    monkeypatch.setattr(files, "list_courses", unused_courses)
    tasks = []

    def enqueue(coroutine, **kwargs):
        tasks.append(coroutine)

    monkeypatch.setattr(group_sync, "spawn", enqueue)
    group_sync.request(HOME)
    group_sync.request(OTHER)
    group_sync.request(OTHER)
    assert len(tasks) == 1
    await tasks[0]
    assert await group.get_sdo_session(MATE) is None
    assert {d["external_id"] for d in await group.get_active_deadlines(MATE)} == {f"sdo:{OTHER}:8", f"sdo:{OTHER}:90"}
    assert await group.get_active_deadlines(STRANGER) == []
    assert not (await group.get_sdo_session(DONOR))["share"]
    assert (await group_sync.sync_all())[OTHER]["added"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, False])
async def test_profile_deadlines_require_matching_verified_group_and_enrolment(group, monkeypatch, verified):
    from kapibara.features.groups import sync as group_sync
    from kapibara.features.sdo import accounts as sdo_accounts, files, membership

    if verified:
        await group.save_sdo_session(DONOR, sdo_accounts.encrypt("A" * 26),
                                     group={"id": OTHER, "name": "УИБО-01-24"})
    else:
        await group.set_sdo_share(DONOR, True)
    enrolled_calls = []
    profile_calls = []

    async def calendar(client):
        first, other, mismatch = _events(7, 8, 9)
        return [first, dict(other, course=dict(other["course"], id=412)),
                dict(mismatch, course=dict(mismatch["course"], id=413))]

    async def enrolled_courses(client):
        enrolled_calls.append(True)
        return [{"id": 411}, {"id": 413}]

    async def course_groups(client, course_id, moodle_user_id):
        return {"УИБО-99-24"} if course_id == 413 else set()

    async def department(client, course_id, moodle_user_id):
        profile_calls.append(course_id)
        return "УИБО-01-24"

    async def subjects(*args, **kwargs):
        return ["Финансовый анализ"]

    monkeypatch.setattr(sdo_parser, "fetch_calendar_events", calendar)
    monkeypatch.setattr(files, "list_courses", enrolled_courses)
    monkeypatch.setattr(membership, "course_groups", course_groups)
    monkeypatch.setattr(membership, "profile_department", department)
    monkeypatch.setattr("kapibara.features.schedule.parser.get_group_subjects", subjects)
    result = await group_sync.sync_group(OTHER)

    assert enrolled_calls == ([True] if verified else [])
    assert profile_calls == ([411] if verified else [])
    assert result["added"] == int(verified)
    saved = await group.get_active_deadlines(MATE)
    assert [item["external_id"] for item in saved] == ([f"sdo:{OTHER}:7"] if verified else [])


@pytest.mark.asyncio
async def test_same_lecture_same_summary(db):
    a = await db.add_file("Лекция 1", "Анализ", "tg1", "l1.pdf", 1)
    b = await db.add_file("ЛК1 (копия в другом курсе)", "Анализ", "tg2", "lk1.pdf", 2, group_id=OTHER)
    c = await db.add_file("Другая лекция", "Анализ", "tg3", "l2.pdf", 1)
    await db.save_file_text(a, "Дисконтирование   денежных потоков")
    await db.save_file_text(b, "дисконтирование денежных\nпотоков")          # регистр и пробелы — неважно
    await db.save_file_text(c, "Совсем другое")
    await db.save_file_summary(a, "**Конспект**", 1)
    assert (await db.get_file_summary(b))["content"] == "**Конспект**"
    assert await db.get_file_summary(c) is None
    assert await db.get_file_ids_with_summary() == {a, b}


@pytest.mark.asyncio
async def test_uploaded_file_lands_in_uploaders_group(group):
    db = group
    from database.groups import current_group
    token = current_group.set(OTHER)
    try:
        fid = await db.add_file("Методичка", "Финансы", "tg9", "m.pdf", DONOR)
        assert [f["id"] for f in await db.get_files()] == [fid]
    finally:
        current_group.reset(token)
    assert await db.get_files() == []                                         # у своей группы его нет


@pytest.mark.asyncio
async def test_share_toggle_api(group, monkeypatch):
    from kapibara.features.groups import sync as group_sync
    import webapp.server as server
    from tests.test_webapp_home import BOT_TOKEN, _make_init_data
    monkeypatch.setattr(server.deps, "BOT_TOKEN", BOT_TOKEN)
    synced = []

    async def sync_group(gid):
        synced.append(gid)
        return {}

    monkeypatch.setattr(group_sync, "sync_group", sync_group)
    c = TestClient(server.app)
    h = {"X-Telegram-Init-Data": _make_init_data(user={"id": DONOR, "first_name": "D"})}
    st = c.get("/api/sdo/status", headers=h).json()
    assert st["can_share"] and not st["share"] and st["group"] == "УИБО-01-24"
    assert c.post("/api/sdo/share", json={"share": True}, headers=h).json()["share"] is True
    h2 = {"X-Telegram-Init-Data": _make_init_data(user={"id": MATE, "first_name": "M"})}
    assert c.post("/api/sdo/share", json={"share": True}, headers=h2).status_code == 400   # СДО не подключён

from unittest.mock import AsyncMock

import httpx
import pytest

from database import groups
from database.sdo import bind_sdo_group
from kapibara.core import config
from kapibara.features.lectures import storage
from kapibara.features.sdo import availability, files, materials, membership


GROUP = 4821
GROUP_NAME = "БСБО-22-26"
COURSE = 54


def _row(kind: str, module_id: int, title: str) -> str:
    return (
        f'<tr><td>Учебные материалы</td><td><a href="/mod/{kind}/view.php?id={module_id}">'
        f'<img class="activityicon" alt="">{title}</a></td><td></td></tr>'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("roster", [{GROUP_NAME}, set(), {"БСБО-23-26"}])
async def test_discovers_enrolled_group_files_without_a_source_list(db, monkeypatch, roster):
    monkeypatch.delenv("SDO_GROUP_MATERIALS", raising=False)
    monkeypatch.delenv("SDO_GROUP_MATERIAL_SOURCES", raising=False)
    monkeypatch.setattr(config, "HOME_GROUP_ID", GROUP)
    monkeypatch.setattr(materials, "_retry_at", {})
    monkeypatch.setattr(materials, "_next_course", {})
    group = {"id": GROUP, "name": GROUP_NAME}
    await groups.upsert_group(GROUP, GROUP_NAME)
    for user_id in (101, 102):
        await db.upsert_user(user_id, "", "")
        await groups.set_user_group(user_id, GROUP)
    await db.add_file("Копия в другой группе", "Алгоритмы", "telegram-other", "lecture.txt", 1,
                      source="sdo:101", group_id=6789)
    await db.add_file("Старая копия в группе", "Алгоритмы", "telegram-old", "previous.txt", 1,
                      source="sdo:105:previous.txt", group_id=GROUP)
    await db.save_sdo_session(101, "encrypted-cookie")
    saved = await db.get_sdo_session(101)
    assert await bind_sdo_group(101, saved["link_generation"], group)
    assert await db.get_sdo_session(101) == saved
    monkeypatch.setattr(materials.accounts, "decrypt", lambda _: "PrivateMoodleSession")
    monkeypatch.setattr(membership, "current_user_id", AsyncMock(return_value=701))
    monkeypatch.setattr(membership, "course_groups", AsyncMock(return_value=roster))
    profile = AsyncMock(return_value=GROUP_NAME)
    monkeypatch.setattr(membership, "profile_department", profile)
    monkeypatch.setattr(files, "list_courses", AsyncMock(return_value=[{"id": COURSE, "name": "Алгоритмы"}]))
    monkeypatch.setattr(availability, "course_module_scope", AsyncMock(return_value={101, 103, 104, 105}))
    calls = []

    def moodle(request):
        path = request.url.path
        cookie = request.headers.get("cookie")
        calls.append((path, cookie))
        assert cookie == "MoodleSession=PrivateMoodleSession"
        if path == "/course/resources.php":
            rows = (
                _row("resource", 101, "Общая лекция")
                + _row("resource", 102, "Материал личного раздела")
                + _row("resource", 103, "Скрытый HTML-ресурс").replace("<tr>", '<tr class="dimmed">')
                + _row("assign", 104, "Личная работа")
                + _row("folder", 105, "Общая папка")
            )
            return httpx.Response(200, html=(
                f'<main id="region-main"><table class="generaltable mod_index">{rows}</table></main>'
            ))
        if path == "/mod/resource/view.php":
            module_id = request.url.params["id"]
            assert module_id == "101"
            return httpx.Response(303, headers={
                "location": f"/pluginfile.php/{module_id}/mod_resource/content/0/lecture.txt",
            })
        if path == "/mod/folder/view.php":
            return httpx.Response(200, html=(
                '<head><script>M.cfg = '
                f'{{"wwwroot":"{materials.SDO_BASE_URL}","contextid":551,"contextInstanceId":105}};'
                '</script></head><main id="region-main"><div class="foldertree">'
                '<div class="filemanager" id="folder_tree0"><ul><li><div class="fp-filename-icon">'
                '<a href="/pluginfile.php/551/mod_folder/content/0/handout.txt">'
                '<span class="fp-filename">handout.txt</span></a>'
                '<a href="/pluginfile.php/551/mod_folder/content/0/week/previous.txt">'
                '<span class="fp-filename">previous.txt</span></a></div></li></ul></div></div></main>'
            ))
        if path.startswith("/pluginfile.php/"):
            return httpx.Response(200, text="Общее содержание файла")
        pytest.fail(f"Лишний запрос Moodle: {path}")

    def client_for(cookie):
        return httpx.AsyncClient(cookies={"MoodleSession": cookie}, transport=httpx.MockTransport(moodle))

    monkeypatch.setattr(materials.accounts, "client_for", client_for)
    assert materials.enabled()
    if roster and GROUP_NAME not in roster:
        assert await materials.sync_user(101, import_files=True) == 0
        assert not calls
        profile.assert_not_awaited()
        return
    assert await materials.sync_user(101, import_files=True) == 2
    assert await materials.sync_user(101, import_files=True) == 0
    if roster:
        profile.assert_not_awaited()
    else:
        assert profile.await_count == 2
        assert all(call.args[1:] == (COURSE, 701) for call in profile.await_args_list)
    assert calls and all(cookie == "MoodleSession=PrivateMoodleSession" for _, cookie in calls)
    await groups.enter(102)
    imported = await db.get_files()
    assert {row["source"] for row in imported} == {
        f"sdo:group:{GROUP}:{COURSE}:sdo:101",
        f"sdo:group:{GROUP}:{COURSE}:sdo:105:handout.txt",
        "sdo:105:previous.txt",
    }
    for row in imported:
        if storage.is_local(row["file_id"]):
            assert await storage.read(row["file_id"]) == "Общее содержание файла".encode()
    assert not any(path.endswith("/week/previous.txt") for path, _ in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, set()])
async def test_catalogue_fallback_only_for_unavailable_metadata(monkeypatch, scope):
    course = {"id": COURSE, "name": "Алгоритмы"}
    monkeypatch.setattr(availability, "course_module_scope", AsyncMock(return_value=scope))
    scan = AsyncMock(return_value=files.SdoCourse(COURSE, course["name"], course["name"]))
    monkeypatch.setattr(files, "scan_course", scan)
    async with httpx.AsyncClient() as client:
        batch = await materials._course_files(client, course, course["name"], set(), discover=True)
    if scope is None:
        assert batch == (scan.return_value, None)
        scan.assert_awaited_once_with(client, course, course["name"], strict=True, allowed_modules=None)
    else:
        assert batch is None
        scan.assert_not_awaited()


@pytest.mark.asyncio
async def test_module_scope_excludes_restricted_sections_and_subsections(monkeypatch):
    def module(module_id, section_id, **params):
        return {
            "id": module_id, "sectionid": section_id, "module": "resource", "plugin": "mod_resource",
            "visible": True, "uservisible": True, "accessvisible": True, "stealth": False,
            "url": f"/mod/resource/view.php?id={module_id}", **params,
        }

    state = {
        "course": {"id": COURSE, "sectionlist": [10, 11, 12, 13]},
        "section": [
            {"id": 10, "visible": True, "cmlist": [101, 105], "hasrestrictions": False},
            {"id": 11, "visible": True, "cmlist": [102], "hasrestrictions": True},
            {"id": 12, "visible": True, "cmlist": [103], "parentsectionid": 11},
            {"id": 13, "visible": False, "cmlist": [104]},
        ],
        "cm": [module(101, 10), module(102, 11), module(103, 12), module(104, 13),
               module(105, 10, hascmrestrictions=True)],
    }
    monkeypatch.setattr(availability, "_course_state", AsyncMock(return_value=state))
    async with httpx.AsyncClient() as client:
        assert await availability.course_module_scope(client, COURSE) == {101}


@pytest.mark.asyncio
async def test_unbound_login_does_not_start_automatic_import(db, monkeypatch):
    monkeypatch.delenv("SDO_GROUP_MATERIAL_SOURCES", raising=False)
    await db.upsert_user(201, "", "")
    await groups.set_user_group(201, GROUP)
    await db.save_sdo_session(201, "encrypted-cookie")
    network = AsyncMock(side_effect=AssertionError("У входа ещё нет подтверждённой группы"))
    monkeypatch.setattr(files, "list_courses", network)
    assert await materials.sync_user(201, import_files=True) == 0
    network.assert_not_called()


@pytest.mark.asyncio
async def test_background_import_moves_past_the_first_batch(monkeypatch):
    monkeypatch.delenv("SDO_GROUP_MATERIALS", raising=False)
    monkeypatch.delenv("SDO_GROUP_MATERIAL_SOURCES", raising=False)
    monkeypatch.setattr(materials, "SYNC_BATCH_USERS", 2)
    monkeypatch.setattr(materials, "_sync_cursor", materials._BEFORE_FIRST_USER)
    monkeypatch.setattr(materials, "_running", set())
    users = AsyncMock(side_effect=[[31, 32], [33], [31, 32]])
    monkeypatch.setattr(materials.db, "connected_users", users)
    imported = []

    async def run(user_id, import_files):
        assert import_files
        imported.append(user_id)
        materials._running.discard(user_id)

    monkeypatch.setattr(materials, "_run", run)
    for _ in range(3):
        await materials.sync_all()
    assert imported == [31, 32, 33, 31, 32]
    first = materials._BEFORE_FIRST_USER
    assert [call.args for call in users.await_args_list] == [(None, first, 2), (None, 32, 2), (None, first, 2)]


def test_automatic_import_can_be_disabled(monkeypatch):
    monkeypatch.setenv("SDO_GROUP_MATERIALS", "0")
    assert not materials.enabled()

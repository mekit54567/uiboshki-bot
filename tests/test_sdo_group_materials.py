import asyncio
import gzip
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from database import groups, sdo_materials
from database.sdo import bind_sdo_group
from kapibara.core import config
from kapibara.features.ai import semantic_index
from kapibara.features.lectures import storage
from kapibara.features.privacy import privacy
from kapibara.features.schedule import parser as schedule
from kapibara.features.sdo import availability, files, group_link, materials, membership
from kapibara.ops import backup
from tests.test_lecture_storage import _pdf
from tests.test_sdo_files import _resource_row
from tests.test_sdo_membership import _document, _html_response
from tests.test_webapp_home import BOT_TOKEN, _make_init_data
from webapp import deps, server

GROUP, OTHER_GROUP, COURSE = 4321, 6789, 41
GROUP_NAME = "БСБО-22-26"


async def _student(db, uid, group=GROUP, *, connected=False):
    await db.upsert_user(uid, "", "")
    await groups.set_user_group(uid, group)
    await privacy.give(uid, "pd", "test")
    if connected:
        await privacy.give(uid, "sdo", "test")
        await db.save_sdo_session(uid, "test-session")


@pytest.mark.parametrize("change", ["group", "login", "disconnect", "course"])
async def test_stale_download_is_discarded_before_publication(db, monkeypatch, tmp_path, change):
    await _student(db, 101, connected=True)
    generation = (await db.get_sdo_session(101))["link_generation"]
    assert await sdo_materials.grant_course_proof(101, GROUP, generation, COURSE)
    material = files.SdoFile(COURSE, "Курс", "Лекция", "lecture", "sdo:511", "/unused")
    source = f"sdo:group:{GROUP}:{COURSE}:{material.source}"
    save = storage.save

    async def change_after_download(data):
        ref = await save(data)
        if change == "group":
            await groups.set_user_group(101, OTHER_GROUP)
        elif change == "login":
            await db.save_sdo_session(101, "reconnected")
        elif change == "disconnect":
            await db.delete_sdo_session(101)
        else:
            await sdo_materials.revoke_course_proof(101, GROUP, generation, COURSE)
        return ref

    monkeypatch.setattr(storage, "save", change_after_download)
    monkeypatch.setattr(materials, "_download", AsyncMock(return_value=(b"Lecture", "lecture.txt")))
    async with httpx.AsyncClient() as client:
        assert not await materials._save(client, material, 101, GROUP, generation, source,
                                         asyncio.get_running_loop().time() + 10)
    assert not await db.get_files(group_id=OTHER_GROUP)
    assert not await db.get_files(group_id=GROUP)
    assert not list((tmp_path / storage.DIRECTORY).iterdir())


async def test_file_list_and_telegram_button_follow_group_change(db, monkeypatch):
    from aiogram import Bot, Dispatcher
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
    from handlers import files as file_handlers, start
    from kapibara.bot.middleware import GroupContextMiddleware
    from tests.test_solver_render import RecordingSession

    monkeypatch.setattr(config, "HOME_GROUP_ID", GROUP)
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(deps, "tg_bot", lambda: None)
    await _student(db, 101, connected=True)
    await _student(db, 102)
    generation = (await db.get_sdo_session(101))["link_generation"]
    await sdo_materials.grant_course_proof(101, GROUP, generation, COURSE)
    fid = await sdo_materials.save_file(101, GROUP, generation, course_id=COURSE,
                                        source=f"sdo:group:{GROUP}:{COURSE}:sdo:511", title="Лекция",
                                        subject="Курс", ref="local:test", name="file.pdf", category="lecture", text="")
    assert fid
    send = AsyncMock()
    monkeypatch.setattr(start, "send_stored_file", send)
    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data(user={"id": 102, "first_name": "Test"})}
    bot = Bot(token=BOT_TOKEN, session=RecordingSession())
    dp = Dispatcher()
    dp.update.outer_middleware(GroupContextMiddleware())
    dp.include_router(file_handlers.router)
    user = User(id=102, is_bot=False, first_name="Тест")
    message = Message(message_id=1, date=0, chat=Chat(id=102, type="private"), text="Файл")
    try:
        for index, group in enumerate((GROUP, OTHER_GROUP)):
            await groups.set_user_group(102, group)
            items = client.get("/api/v1/files", headers=headers).json()["items"]
            assert [item["id"] for item in items] == ([fid] if group == GROUP else [])
            button = CallbackQuery(id=str(index), from_user=user, chat_instance="c",
                                   data=f"fget:{fid}", message=message)
            await dp.feed_update(bot, Update(update_id=index + 1, callback_query=button))
            send.assert_awaited_once()  # в другой группе старая кнопка ничего не отправила
    finally:
        file_handlers.router._parent_router = None


async def test_existing_sdo_connection_imports_visible_course_files_for_the_group(db, monkeypatch):
    monkeypatch.setenv("SDO_GROUP_MATERIALS", "1")
    monkeypatch.delenv("SDO_GROUP_MATERIAL_SOURCES", raising=False)
    await groups.upsert_group(GROUP, GROUP_NAME)
    await _student(db, 101, connected=True)
    await _student(db, 102)
    await _student(db, 103, OTHER_GROUP)
    existing_session = await db.get_sdo_session(101)
    linked_group = {"id": GROUP, "name": GROUP_NAME}
    assert await bind_sdo_group(101, existing_session["link_generation"], linked_group)

    common = {"module": "resource", "plugin": "mod_resource", "sectionid": "8",
              "visible": True, "uservisible": True, "accessvisible": True, "stealth": False}
    intro = 5
    enrolled = [{"id": intro, "fullname": "Как учиться в электронной среде"},
                {"id": COURSE, "fullname": "Алгоритмы"}]
    modules = {intro: [("31", "Вводный материал")],
               COURSE: [("23", "Лекция по алгоритмам"), ("24", "Индивидуальный материал")]}
    pdf = _pdf()
    downloads = []

    def moodle(request):
        path = request.url.path
        if path == "/my/":
            return _html_response(_document().replace('\": ', '\":'))
        if path == "/lib/ajax/service.php":
            call = json.loads(request.content)[0]
            if call["methodname"] == "core_courseformat_get_state":
                course_id = call["args"]["courseid"]
                ids = [module for module, _ in modules[course_id]]
                data = json.dumps({
                    "course": {"id": str(course_id), "sectionlist": ["8"]},
                    "section": [{"id": "8", "visible": True, "cmlist": ids}],
                    "cm": [dict(common, id=mid, url=f"/mod/resource/view.php?id={mid}", hascmrestrictions=mid == "24")
                           for mid in ids],
                })
            else:
                data = {"courses": enrolled if call["args"]["classification"] == "all" else enrolled[:1]}
            return httpx.Response(200, json=[{"error": False, "data": data}])
        if path == "/course/resources.php":
            listing = "".join(_resource_row(f"/mod/resource/view.php?id={mid}", title)
                              for mid, title in modules[int(request.url.params["id"])])
            return _html_response(f'<main id="region-main"><table class="generaltable mod_index">{listing}</table></main>')
        if path == "/mod/resource/view.php":
            downloads.append(request.url.params["id"])
            return httpx.Response(303, headers={"Location": "/pluginfile.php/33/mod_resource/content/0/lecture.pdf"})
        assert path == "/pluginfile.php/33/mod_resource/content/0/lecture.pdf"
        return httpx.Response(200, content=pdf, headers={"Content-Type": "application/pdf"})

    monkeypatch.setattr(membership, "course_groups", AsyncMock(return_value={GROUP_NAME}))
    monkeypatch.setattr(schedule, "get_group_subjects", AsyncMock(return_value=["Алгоритмы"]))
    monkeypatch.setattr(materials.accounts, "client_for",
                        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(moodle)))
    monkeypatch.setattr(materials.accounts, "decrypt", lambda _: "synthetic")
    monkeypatch.setattr(materials, "_sync_cursor", materials._BEFORE_FIRST_USER)
    monkeypatch.setattr(materials, "_next_course", {})
    monkeypatch.setattr(materials, "MAX_FILES", 1)
    await materials.sync_all()

    assert downloads == ["23", "31"]
    assert await db.get_sdo_session(101) == existing_session
    await groups.enter(102)
    available = {file["title"]: file for file in await db.get_files()}
    assert available.keys() == {"Лекция по алгоритмам", "Вводный материал"}
    imported = available["Лекция по алгоритмам"]
    assert await storage.read(imported["file_id"]) == pdf
    await groups.enter(103)
    assert not await db.get_files()


@pytest.mark.asyncio
async def test_connect_imports_a_hundred_group_materials_in_batches(db, monkeypatch, tmp_path):
    monkeypatch.setenv("SDO_GROUP_MATERIALS", "1")
    monkeypatch.setenv("SDO_GROUP_MATERIAL_SOURCES", ",".join(f"{GROUP}:{COURSE}:{mid}" for mid in range(100, 201)))
    monkeypatch.setattr(config, "HOME_GROUP_ID", GROUP)
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(deps, "tg_bot", lambda: None)
    await groups.upsert_group(GROUP, GROUP_NAME)
    await _student(db, 101)
    await _student(db, 102)
    queued = []
    monkeypatch.setattr(materials, "request", lambda uid, *, import_files=False: queued.append((uid, import_files)))
    monkeypatch.setattr(materials.accounts, "check", AsyncMock(return_value=True))
    monkeypatch.setattr(group_link, "resolve", AsyncMock(return_value={"id": GROUP, "name": GROUP_NAME}))
    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data(user={"id": 101, "first_name": "Test"})}
    response = client.post("/api/v1/sdo/connect", json={"cookie": "SyntheticCookie2026", "agree": True}, headers=headers)
    assert response.status_code == 200, response.json()
    assert response.json()["materials_available"] and queued == [(101, True)]

    requests = []

    def moodle(request):
        path = request.url.path
        requests.append(path)
        if path == "/mod/resource/view.php":
            mid = request.url.params["id"]
            location = (f"/pluginfile.php/{mid}/mod_resource/content/0/file.txt" if mid != "200"
                        else "https://elsewhere.test/pluginfile.php/200/mod_resource/content/0/file.txt")
            return httpx.Response(303, headers={"Location": location})
        assert path.startswith("/pluginfile.php/") and request.url.host == httpx.URL(materials.SDO_BASE_URL).host
        return httpx.Response(200, text="Общие материалы курса по алгоритмам", headers={"Content-Type": "text/plain"})

    monkeypatch.setattr(materials.accounts, "client_for", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(moodle)))
    monkeypatch.setattr(membership, "current_user_id", AsyncMock(return_value=701))
    monkeypatch.setattr(membership, "course_groups", AsyncMock(return_value={GROUP_NAME}))
    course = {"id": COURSE, "name": "Алгоритмы"}
    monkeypatch.setattr(files, "list_courses", AsyncMock(return_value=[course]))
    monkeypatch.setattr(availability, "course_module_scope", AsyncMock(return_value=set(range(100, 201))))
    resources = [files.SdoFile(COURSE, "Алгоритмы", f"Материал {mid}", "other", f"sdo:{mid}",
                              f"/mod/resource/view.php?id={mid}&redirect=1") for mid in range(100, 202)]
    scan = AsyncMock(return_value=files.SdoCourse(COURSE, course["name"], "Алгоритмы", resources))
    monkeypatch.setattr(files, "scan_course", scan)
    counts = [await materials.sync_user(101, import_files=True) for _ in range(6)]
    assert counts == [20, 20, 20, 20, 20, 0]
    assert len(list((tmp_path / storage.DIRECTORY).iterdir())) == 100
    assert all(call.kwargs == {"strict": True, "allowed_modules": set(range(100, 201))} for call in scan.await_args_list)
    assert len([p for p in requests if p.startswith("/pluginfile.php/")]) == 100

    await groups.enter(102)
    imported = await db.get_files()
    assert len(imported) == 100 and {f["title"] for f in imported} == {f"Материал {i}" for i in range(100, 200)}
    assert "по алгоритмам" in await db.get_file_text(imported[0]["id"])

    await groups.enter(101)
    assert len(await db.get_files()) == 100

    # Некорректная кодировка одного нового ресурса не останавливает всю
    # группу. Следующий загружается, повреждённый повторно сразу не берём.
    monkeypatch.setattr(materials, "_retry_at", {})
    extra = [files.SdoFile(COURSE, "Алгоритмы", "Ещё", "other", f"sdo:{mid}",
                           f"/mod/resource/view.php?id={mid}&redirect=1") for mid in (202, 203)]
    monkeypatch.setattr(materials, "_course_files", AsyncMock(return_value=(
        files.SdoCourse(COURSE, course["name"], "Алгоритмы", extra), {202, 203})))
    save = AsyncMock(side_effect=[UnicodeEncodeError("utf-8", "\ud800", 0, 1, "test"), True])
    monkeypatch.setattr(materials, "_save", save)
    assert await materials.sync_user(101, import_files=True) == 1
    assert save.await_count == 2 and save.await_args_list[1].args[1].source == "sdo:203"
    assert list(materials._retry_at) == [f"sdo:group:{GROUP}:{COURSE}:sdo:202"]


@pytest.mark.asyncio
async def test_group_matching_and_signed_links_are_rechecked(db, monkeypatch):
    monkeypatch.setattr(config, "HOME_GROUP_ID", GROUP)
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(deps, "WEBAPP_URL", "https://app.example")
    monkeypatch.setattr(deps, "tg_bot", lambda: None)
    monkeypatch.setattr(semantic_index, "embed_pending", AsyncMock(return_value=0))
    await _student(db, 211, connected=True)
    await _student(db, 212)
    await _student(db, 213, OTHER_GROUP)
    await _student(db, 214, connected=True)
    generation = (await db.get_sdo_session(211))["link_generation"]
    await sdo_materials.grant_course_proof(211, GROUP, generation, COURSE)
    data = _pdf()
    ref = await storage.save(data)
    fid = await sdo_materials.save_file(211, GROUP, generation, course_id=COURSE,
                                       source=f"sdo:group:{GROUP}:{COURSE}:sdo:511", title="Лекция",
                                       subject="Курс", ref=ref, name="file.pdf", category="lecture", text="Лекция")
    await semantic_index.index_pending(None)
    for identifier, visible in ((211, True), (212, True), (213, False), (214, True)):
        await groups.enter(identifier)
        assert bool(await db.get_files()) is visible
    await groups.enter(211)
    await db.delete_sdo_session(211)
    assert await db.get_files()
    await db.save_sdo_session(211, "new-connection")
    assert await db.get_files()
    await db.delete_sdo_session(211)
    assert await db.get_files()

    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data(user={"id": 212, "first_name": "Test"})}
    url = client.post(f"/api/v1/files/{fid}/link", headers=headers).json()["url"].removeprefix("https://app.example")
    image = client.get(f"/api/v1/files/{fid}/page/1", headers=headers).json()["image"].removeprefix("https://app.example")
    assert client.get(url).content == data
    assert client.get(image).status_code == 200
    assert client.get(url.replace("viewer=212", "viewer=213")).status_code == 403
    await groups.set_user_group(212, OTHER_GROUP)
    assert client.get(url).status_code == 404
    assert client.get(image).status_code == 404


@pytest.mark.asyncio
async def test_unencrypted_backup_excludes_group_materials(db, monkeypatch):
    monkeypatch.delenv("BACKUP_KEY", raising=False)
    ordinary = await db.add_file("учебник", "курс", "old", "file.pdf", 1)
    private = await db.add_file("unique-private-title", "курс", "local:missing", "file.pdf", 1,
                                source=f"sdo:group:{GROUP}:{COURSE}:sdo:511", group_id=GROUP)
    await db.save_file_text(ordinary, "ordinary lecture text")
    await db.save_file_text(private, "unique-private-lecture-text")
    copy, _ = await backup.make_backup()
    data = gzip.decompress(copy)
    assert b"ordinary lecture text" in data
    assert b"unique-private" not in data
    assert b"local:missing" not in data
    assert await db.get_file_text(private) == "unique-private-lecture-text"


@pytest.mark.asyncio
async def test_import_keeps_a_legacy_moodle_file_already_shared_with_the_group(db, monkeypatch):
    monkeypatch.setattr(config, "HOME_GROUP_ID", GROUP)
    await _student(db, 215, connected=True)
    await db.add_file("Ранее загруженная лекция", "Курс", "old-file", "old.pdf", 215,
                      source="sdo:511", group_id=GROUP)
    assert await sdo_materials.legacy_sources(GROUP) == {"sdo:511"}
    assert await sdo_materials.legacy_sources(OTHER_GROUP) == set()

    generation = (await db.get_sdo_session(215))["link_generation"]
    await sdo_materials.grant_course_proof(215, GROUP, generation, COURSE)
    assert await sdo_materials.save_file(215, GROUP, generation, course_id=COURSE,
                                         source=f"sdo:group:{GROUP}:{COURSE}:sdo:511", title="Лекция",
                                         subject="Курс", ref="local:new", name="new.pdf", category="lecture", text="") is None
    await groups.enter(215)
    assert [file["title"] for file in await db.get_files()] == ["Ранее загруженная лекция"]

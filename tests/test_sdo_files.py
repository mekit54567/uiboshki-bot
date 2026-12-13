"""
Файлы из СДО (sdo_files.py, /sdofiles). Сам СДО из облачной сессии
недоступен — здесь он имитируется httpx.MockTransport по разметке
стандартных страниц Moodle: AJAX «Мои курсы», course/resources.php,
страница курса, папка, редирект ресурса на pluginfile.php.
"""
import asyncio
import json
import time
from urllib.parse import quote

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Document, Message, Update, User

from kapibara.features.sdo import files as sdo_files
from tests.conftest import STAROSTA_ID
from tests.test_solver_render import RecordingSession

BASE = "https://online-edu.mirea.ru"
SUBJECTS = ["Архитектура вычислительных машин и систем", "Анализ данных", "Сети и телекоммуникации"]

MY = '<html><div class="usermenu"></div><script>M.cfg = {"wwwroot":"x","sesskey":"sk123","sessiontimeout":"28800"};</script></html>'

RESOURCES_11 = f"""
<table class="generaltable mod_index">
<thead><tr><th>Тема</th><th>Название</th><th>Описание</th></tr></thead>
<tbody>
<tr><td class="cell c0">Лекции</td><td class="cell c1"><a href="{BASE}/mod/resource/view.php?id=101"><img src="i.svg" alt=""> Введение в архитектуру<span class="accesshide"> Файл</span></a></td><td></td></tr>
<tr><td class="cell c0"></td><td class="cell c1"><a href="{BASE}/mod/folder/view.php?id=102">Материалы лекций</a></td><td></td></tr>
<tr><td class="cell c0">Практические занятия</td><td class="cell c1"><a href="{BASE}/mod/resource/view.php?id=103">Задание к ПР 1</a></td><td></td></tr>
<tr><td class="cell c0"></td><td class="cell c1"><a href="{BASE}/mod/resource/view.php?id=104">Ссылка-страница</a></td><td></td></tr>
<tr><td class="cell c0"></td><td class="cell c1"><a href="{BASE}/mod/url/view.php?id=105">Ютуб</a></td><td></td></tr>
</tbody></table>"""

FOLDER_102 = f"""
<div class="foldertree"><ul>
<li><span class="fp-filename-icon"><a href="{BASE}/pluginfile.php/77/mod_folder/content/0/1.txt?forcedownload=1"><span class="fp-icon"><img alt=""></span><span class="fp-filename">1.txt</span></a></span></li>
<li><span class="fp-filename-icon"><a href="{BASE}/pluginfile.php/77/mod_folder/content/0/%D0%9A%D0%A0%201.pdf?forcedownload=1"><span class="fp-filename">КР 1.pdf</span></a></span></li>
</ul></div>"""

COURSE_12 = f"""
<ul class="topics">
<li class="section main" data-sectionname="Контрольные мероприятия"><h3 class="sectionname">Контрольные мероприятия</h3>
<ul><li class="activity modtype_resource"><a href="{BASE}/mod/resource/view.php?id=201"><span class="instancename">Вопросы к зачёту<span class="accesshide"> Файл</span></span></a></li></ul>
</li></ul>"""


def _resource_row(path, title, *, attrs="", notes=""):
    return (
        f'<tr><td>Лекции</td><td><a {attrs} href="{path}"><img class="activityicon" alt="">'
        f'{title}</a></td><td>{notes}</td></tr>'
    )


def _folder_row(path, name="file.pdf"):
    return f'<li><div class="fp-filename-icon"><span class="fp-filename"><a href="{path}">{name}</a></span></div></li>'


@pytest.mark.asyncio
async def test_strict_course_only_scans_standard_visible_resources():
    resources = (
        _resource_row("/mod/resource/view.php?id=101", "Лекция")
        + _resource_row(f"{BASE}/mod/folder/view.php?id=102", "Папка")
        + _resource_row("/mod/resource/view.php?id=103", "Скрытый", attrs='class="dimmed"')
        + _resource_row("/mod/resource/view.php?id=104", "Ограниченный", notes='<p class="availabilityinfo">Условие</p>')
        + _resource_row("https://elsewhere.test/mod/folder/view.php?id=105", "Другой сайт")
        + _resource_row("/other/mod/resource/view.php?id=106", "Другой путь")
        + _resource_row("/mod/resource/view.php?id=107&amp;id=108", "Неоднозначный ID")
        + '<tr><td></td><td></td><td><a href="/mod/folder/view.php?id=109">Из описания курса</a></td></tr>'
    )
    index = (
        '<main id="region-main"><a href="/mod/resource/view.php?id=110">Меню</a>'
        f'<table class="generaltable mod_index"><tbody>{resources}</tbody></table></main>'
    )
    folder = (
        f'<head><script>M.cfg = {{"wwwroot":"{BASE}","contextid":77,"contextInstanceId":102}};</script></head>'
        '<main id="region-main"><div class="foldertree"><div class="filemanager" id="folder_tree0">'
        '<ul>'
        + _folder_row("/pluginfile.php/77/mod_folder/content/0/file.pdf?forcedownload=1")
        + _folder_row(f"{BASE}/pluginfile.php/77/mod_folder/content/0/nested/file.pdf")
        + _folder_row("/pluginfile.php/77/mod_folder/intro/0/intro.pdf")
        + _folder_row("/pluginfile.php/77/assignsubmission_file/submission_files/0/private.pdf")
        + _folder_row("https://elsewhere.test/pluginfile.php/77/mod_folder/content/0/foreign.pdf")
        + _folder_row("/pluginfile.php/77/mod_folder/content/0/part%2Fname.pdf")
        + _folder_row("/pluginfile.php/78/mod_folder/content/0/another-context.pdf")
        + '<li><a href="/pluginfile.php/77/mod_folder/content/0/comment.pdf">Из комментария</a></li>'
        '</ul></div></div></main>'
    )
    calls = []

    def handler(request):
        calls.append(request.url)
        if request.url.path == "/course/resources.php":
            return httpx.Response(200, html=index)
        if request.url.path == "/mod/folder/view.php" and request.url.params["id"] == "102":
            return httpx.Response(200, html=folder)
        pytest.fail(f"Лишний запрос: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = await sdo_files.scan_course(client, {"id": 11, "name": "Курс"}, "Предмет", strict=True)

    assert not result.error
    assert [file.source for file in result.files] == ["sdo:101", "sdo:102:file.pdf", "sdo:102:nested/file.pdf"]
    assert result.files[1].url == f"{BASE}/pluginfile.php/77/mod_folder/content/0/file.pdf?forcedownload=1"
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect", [False, True])
async def test_strict_course_has_no_fallback_to_arbitrary_links(redirect):
    def handler(request):
        assert request.url.path == "/course/resources.php"
        if redirect:
            return httpx.Response(303, headers={"location": "https://elsewhere.test/"})
        return httpx.Response(200, html=COURSE_12)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = await sdo_files.scan_course(client, {"id": 12, "name": "Курс"}, "Предмет", strict=True)

    assert result.files == []


def _overview_row(cmid, path, title, *, attrs="", badges=""):
    return (
        f'<tr data-mdl-overview-cmid="{cmid}" {attrs}><td data-mdl-overview-item="name">'
        '<div class="d-flex flex-column">'
        f'<div class="fw-bold"><a class="activityname" href="{path}">{title}</a></div>'
        f'<div class="small">Лекции</div><div class="ms-2">{badges}</div>'
        '</div></td></tr>'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted", [True, False])
async def test_strict_course_uses_new_moodle_overview_only_for_confirmed_modules(trusted):
    overview = (
        '<main id="region-main"><div id="course-overview-page"><div id="resource_overview_collapsible">'
        '<table class="course-overview-table"><tbody>'
        + _overview_row(101, "/mod/resource/view.php?id=101", "Материал курса")
        + _overview_row(102, "/mod/resource/view.php?id=102", "Модуль без подтверждения")
        + _overview_row(103, "https://elsewhere.test/mod/resource/view.php?id=103", "Чужой хост")
        + _overview_row(104, "/mod/resource/view.php?id=101", "Чужая строка")
        + _overview_row(105, "/mod/resource/view.php?id=105", "Ограниченный", attrs='class="bg-danger-subtle"')
        + _overview_row(106, "/mod/resource/view.php?id=106", "Скрытый", badges='<span class="badge text-bg-secondary">Скрыто</span>')
        + _overview_row(107, "/mod/assign/view.php?id=107", "Задание")
        + '</tbody></table></div></div></main>'
    )
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/course/resources.php":
            return httpx.Response(303, headers={
                "location": "/course/overview.php?id=11&expand%5B%5D=resource#resource_overview_collapsible",
            })
        assert request.url.path == "/course/overview.php"
        assert request.url.params.multi_items() == [("id", "11"), ("expand[]", "resource")]
        assert not request.url.fragment
        return httpx.Response(200, html=overview)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        vetted = {101, 103, 104, 105, 106, 107} if trusted else None
        result = await sdo_files.scan_course(client, {"id": 11, "name": "Курс"}, "Предмет", strict=True,
                                             allowed_modules=vetted)

    assert calls == (["/course/resources.php", "/course/overview.php"] if trusted else ["/course/resources.php"])
    assert [(file.source, file.title, file.url) for file in result.files] == (
        [("sdo:101", "Материал курса", f"{BASE}/mod/resource/view.php?id=101&redirect=1")] if trusted else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("location", [
    "https://elsewhere.test/course/overview.php?id=11&expand%5B%5D=resource",
    "/course/overview.php?id=12&expand%5B%5D=resource",
    "/course/overview.php?id=11&id=12&expand%5B%5D=resource",
    "/course/overview.php?id=11&expand%5B%5D=assign",
    "/course/overview.php?id=11&expand%5B%5D=resource#assign_overview_collapsible",
    "/login/index.php",
])
async def test_strict_course_rejects_other_redirects_even_with_confirmed_modules(location):
    def handler(request):
        assert request.url.path == "/course/resources.php"
        return httpx.Response(303, headers={"location": location})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = await sdo_files.scan_course(client, {"id": 11, "name": "Курс"}, "Предмет", strict=True,
                                             allowed_modules={101})

    assert result.files == []


@pytest.mark.asyncio
async def test_strict_course_caps_folders_and_files(monkeypatch):
    monkeypatch.setattr(sdo_files, "_STRICT_ITEMS", 3)
    monkeypatch.setattr(sdo_files, "_STRICT_FOLDERS", 1)
    monkeypatch.setattr(sdo_files, "_STRICT_FOLDER_FILES", 2)
    resources = (
        _resource_row("/mod/folder/view.php?id=101", "Папка 1")
        + _resource_row("/mod/folder/view.php?id=102", "Папка 2")
        + _resource_row("/mod/resource/view.php?id=103", "Последняя лекция")
        + _resource_row("/mod/resource/view.php?id=104", "Лишняя лекция")
    )
    folder_rows = "".join(_folder_row(f"/pluginfile.php/77/mod_folder/content/0/{i}.pdf") for i in range(3))

    def handler(request):
        if request.url.path == "/course/resources.php":
            return httpx.Response(200, html=f'<main id="region-main"><table class="generaltable mod_index">{resources}</table></main>')
        assert request.url.params["id"] == "101"
        return httpx.Response(200, html=(
            f'<head><script>M.cfg = {{"wwwroot":"{BASE}","contextid":77,"contextInstanceId":101}};</script></head>'
            '<main id="region-main"><div class="foldertree"><div class="filemanager" id="folder_tree0">'
            f'<ul>{folder_rows}</ul></div></div></main>'
        ))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = await sdo_files.scan_course(client, {"id": 11, "name": "Курс"}, "Предмет", strict=True)

    assert [file.source for file in result.files] == ["sdo:101:0.pdf", "sdo:101:1.pdf", "sdo:103"]


def _sdo(calls=None, expired=False):
    calls = calls if calls is not None else []

    def handler(request: httpx.Request):
        path, q = request.url.path, dict(request.url.params)
        calls.append((request.method, path, q))
        if path == "/login/index.php":
            return httpx.Response(200, text="<html>login</html>")
        if expired:
            return httpx.Response(303, headers={"location": f"{BASE}/login/index.php"})
        if path == "/my/":
            return httpx.Response(200, text=MY)
        if path == "/lib/ajax/service.php":
            assert q["sesskey"] == "sk123"
            body = json.loads(request.content)
            assert body[0]["methodname"] == "core_course_get_enrolled_courses_by_timeline_classification"
            return httpx.Response(200, json=[{"error": False, "data": {"courses": [
                {"id": 11, "fullname": "Архитектура_Экзамен [I.26-27]", "shortname": "арх"},
                {"id": 12, "fullname": "Анализ данных (УИБО-03-24)", "shortname": "ад"},
                {"id": 13, "fullname": "Физкультура", "shortname": "фк"},
                {"id": 14, "fullname": "Информатика [II.25-26]", "shortname": "инф"},
            ], "nextoffset": 4}}])
        if path == "/course/resources.php":
            return httpx.Response(200, text=RESOURCES_11 if q["id"] == "11" else "<p>Нет ресурсов</p>")
        if path == "/course/view.php":
            return httpx.Response(200, text=COURSE_12 if q["id"] == "12" else "<p>пусто</p>")
        if path == "/mod/folder/view.php":
            return httpx.Response(200, text=FOLDER_102)
        if path == "/mod/resource/view.php":
            target = {"101": "lec.txt", "103": "pr1.txt", "201": "exam.txt"}.get(q["id"])
            if not target:
                return httpx.Response(200, text="<html>страница ресурса</html>", headers={"content-type": "text/html"})
            return httpx.Response(303, headers={"location": f"{BASE}/pluginfile.php/5/mod_resource/content/1/{target}"})
        if path.startswith("/pluginfile.php/"):
            name = path.rsplit("/", 1)[-1]
            return httpx.Response(200, content=f"текст файла {name}".encode(), headers={
                "content-type": "application/octet-stream",
                "content-disposition": f"attachment; filename*=UTF-8''{quote(name)}"})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True,
                             cookies={"MoodleSession": "x"}), calls


# ── разбор ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,clean", [
    ("Архитектура_Экзамен [I.26-27]", "Архитектура"),
    ("Анализ данных (УИБО-03-24)", "Анализ данных"),
    ("Сети и телекоммуникации_Зачёт 2025-2026", "Сети и телекоммуникации"),
    ("[I.26-27]", "[I.26-27]"),                      # нечего оставить — как есть
])
def test_clean_course_name(name, clean):
    assert sdo_files.clean_course_name(name) == clean


@pytest.mark.parametrize("course,subject", [
    ("Архитектура_Экзамен [I.26-27]", "Архитектура вычислительных машин и систем"),
    ("Анализ данных (УИБО-03-24)", "Анализ данных"),
    ("Сети и системы телекоммуникаций", "Сети и телекоммуникации"),
    ("Физкультура", "Физкультура"),                  # в расписании нет — имя курса
    ("Анализ рисков", "Анализ рисков"),              # одно общее слово из двух — мало
])
def test_match_subject(course, subject):
    assert sdo_files.match_subject(course, SUBJECTS) == subject


ECON = ["Анализ и диагностика финансово-хозяйственной деятельности предприятия",
        "Основы предпринимательской деятельности", "Учетная деятельность на предприятии"]


@pytest.mark.parametrize("course,subject", [
    # баг: лекции Черненькой (учётная деятельность) легли в папку курса
    # Чижаньковой — общие «деятельность» и «предпр…», побеждал первый в списке
    ("Учетная деятельность на предприятии_Зачет [I.26-27]", "Учетная деятельность на предприятии"),
    ("Основы предпринимательской деятельности [I.26-27]", "Основы предпринимательской деятельности"),
    ("Анализ и диагностика ФХД предприятия", ECON[0]),
])
@pytest.mark.parametrize("order", [ECON, ECON[::-1]])
def test_match_subject_similar_names(course, subject, order):
    assert sdo_files.match_subject(course, order) == subject


def test_match_subject_full_tie_is_not_guessed():
    assert sdo_files.match_subject("Деятельность", ["Деятельность А-ля", "Деятельность Б-ля"]) == "Деятельность"


async def test_misplaced_sdo_files_are_moved(db):
    from database import add_file, get_files, get_sdo_file_subjects, set_files_subject
    from handlers.files_sdo import sdo_moves
    wrong = await add_file("Лекция 1-2", ECON[1], "tg1", "l.pptx", 0, category="lectures", source="sdo:7")
    ok = await add_file("ЛК1", ECON[1], "tg2", "lk1.pdf", 0, category="lectures", source="sdo:8:lk1.pdf")
    f = lambda src, subj: sdo_files.SdoFile(course_id=1, subject=subj, title="x", category="lectures",
                                            source=src, url="u")
    courses = [sdo_files.SdoCourse(id=1, name="Учетная", subject=ECON[2], files=[f("sdo:7", ECON[2])]),
               sdo_files.SdoCourse(id=2, name="Основы", subject=ECON[1], files=[f("sdo:8:lk1.pdf", ECON[1])]),
               sdo_files.SdoCourse(id=3, name="Старый", subject="", old=True)]
    moves = sdo_moves(courses, await get_sdo_file_subjects())
    assert moves == [(wrong, ECON[2])]
    await set_files_subject(moves)
    assert {x["id"]: x["subject"] for x in await get_files()} == {wrong: ECON[2], ok: ECON[1]}


def test_parse_resources_carries_section_and_strips_hidden_text():
    items = sdo_files.parse_course_resources(RESOURCES_11)
    assert [(i["kind"], i["cmid"], i["title"], i["section"]) for i in items] == [
        ("resource", 101, "Введение в архитектуру", "Лекции"),
        ("folder", 102, "Материалы лекций", "Лекции"),
        ("resource", 103, "Задание к ПР 1", "Практические занятия"),
        ("resource", 104, "Ссылка-страница", "Практические занятия"),
    ]
    assert sdo_files.parse_course_resources(COURSE_12) == [
        {"kind": "resource", "cmid": 201, "title": "Вопросы к зачёту", "section": "Контрольные мероприятия"}]


def test_parse_folder_and_course_links():
    assert [f["name"] for f in sdo_files.parse_folder_files(FOLDER_102)] == ["1.txt", "КР 1.pdf"]
    assert sdo_files.parse_sesskey(MY) == "sk123"
    profile = '<a href="/user/view.php?id=5&amp;course=44">ОБА</a><a href="/course/view.php?id=1">Главная</a>'
    assert sdo_files.parse_course_links(profile) == [{"id": 44, "name": "ОБА"}]


# ── пробный прогон и выгрузка ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_scan_maps_subjects_and_categories():
    client, _ = _sdo()
    async with client:
        courses = await sdo_files.scan(client, SUBJECTS)
    arch, data, sport, old = courses
    assert old.old and old.files == []                    # прошлый семестр — даже не открывали
    assert sport.old and sport.files == []                # в расписании группы физкультуры нет
    assert arch.subject == "Архитектура вычислительных машин и систем"
    assert [(f.title, f.category, f.source) for f in arch.files] == [
        ("Введение в архитектуру", "lecture", "sdo:101"),       # тип — по разделу «Лекции»
        ("Материалы лекций 1", "lecture", "sdo:102:1.txt"),     # «1.txt» из папки лекций
        ("КР 1", "control", "sdo:102:КР 1.pdf"),                # имя файла важнее папки
        ("Задание к ПР 1", "practice", "sdo:103"),
        ("Ссылка-страница", "practice", "sdo:104"),
    ]
    assert data.subject == "Анализ данных" and [f.category for f in data.files] == ["exam"]


class _BotSession(RecordingSession):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.documents, self.deleted = [], []

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        if name == "SendDocument":
            self.documents.append(method.document.filename)
            n = len(self.documents)
            return Message(message_id=5000 + n, date=0, chat=Chat(id=method.chat_id, type="private"),
                           document=Document(file_id=f"tg{n}", file_unique_id=f"u{n}",
                                             file_name=method.document.filename)).as_(bot)
        if name == "DeleteMessage":
            self.deleted.append(method.message_id)
            return True
        if name == "EditMessageReplyMarkup":
            return True
        return await super().make_request(bot, method, timeout)


@pytest.fixture
def bot():
    return Bot(token="123456:TEST-TOKEN-NOT-REAL-AAAAAAAAAAAAAAAAAAA", session=_BotSession())


@pytest.mark.asyncio
async def test_import_saves_files_text_and_skips_known(db, bot, monkeypatch):
    monkeypatch.setattr(sdo_files, "SEND_PAUSE", 0)
    client, _ = _sdo()
    async with client:
        files = [f for c in await sdo_files.scan(client, SUBJECTS) for f in c.files]
        stats = await sdo_files.import_files(bot, STAROSTA_ID, client, files)
        assert stats == {"added": 5, "with_text": 4, "skipped": 0, "failed": 0, "too_big": 0, "not_file": 1}
        again = await sdo_files.import_files(bot, STAROSTA_ID, client, files)
    assert again["added"] == 0 and again["skipped"] == 6 - again["not_file"]

    assert bot.session.documents[:2] == ["lec.txt", "1.txt"]
    assert len(bot.session.deleted) == 5          # у старосты в чате ничего не остаётся
    saved = {f["title"]: f for f in await db.get_files()}
    lec = saved["Введение в архитектуру"]
    assert (lec["subject"], lec["category"], lec["file_name"], lec["uploaded_by"]) == \
           ("Архитектура вычислительных машин и систем", "lecture", "lec.txt", 0)
    assert "текст файла lec.txt" in await db.get_subject_lecture_context("Архитектура вычислительных машин и систем")


@pytest.mark.asyncio
async def test_expired_cookie_is_reported():
    client, _ = _sdo(expired=True)
    async with client:
        with pytest.raises(sdo_files.SdoSessionExpired):
            await sdo_files.scan(client, SUBJECTS)


@pytest.mark.asyncio
async def test_sdofiles_command_dry_run_then_import(db, bot, monkeypatch):
    from kapibara.features.sdo import parser as sdo_parser
    from kapibara.features.schedule import parser as schedule_parser
    import handlers.files as hf
    from handlers import files_sdo

    async def subjects(**_):
        return SUBJECTS

    monkeypatch.setattr(schedule_parser, "get_group_subjects", subjects)
    monkeypatch.setattr(sdo_parser, "SDO_SESSION_COOKIE", "x")
    monkeypatch.setattr(sdo_files, "SEND_PAUSE", 0)
    calls = []
    monkeypatch.setattr(sdo_files, "make_client", lambda cookie: _sdo(calls)[0])

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(hf.router)
    user = User(id=STAROSTA_ID, is_bot=False, first_name="Староста")
    chat = Chat(id=STAROSTA_ID, type="private")
    try:
        msg = Message(message_id=1, date=0, chat=chat, from_user=user, text="/sdofiles")
        await dp.feed_update(bot, Update(update_id=int(time.time() * 1000) % 10**9, message=msg))
        report = bot.session.sent_texts[-1][1]
        assert "СДО: 4 курса, 6 файлов</b> (новых: 6)" in report
        assert "Не этого семестра (нет в расписании) — пропустил: Физкультура, Информатика [II.25-26]" in report
        assert "<b>Архитектура_Экзамен [I.26-27]</b>\n→ 📁 Архитектура вычислительных машин и систем · 5: 📓 2 · 🛠 2 · 📝 1" in report
        assert await db.get_files() == []               # пробный прогон ничего не сохраняет
        assert not [c for c in calls if c[1].startswith("/pluginfile.php/")]  # и ничего не качает
        assert not [c for c in calls if c[2].get("id") == "14"]           # старый курс не открывали

        cb = CallbackQuery(id="1", from_user=user, chat_instance="c", data="sdof:go",
                           message=Message(message_id=2, date=0, chat=chat, text="…"))
        await dp.feed_update(bot, Update(update_id=int(time.time() * 1000) % 10**9 + 1, callback_query=cb))
        await asyncio.gather(*files_sdo._sdo_tasks)
    finally:
        hf.router._parent_router = None
    final = bot.session.sent_texts[-1][1]
    assert "Из СДО добавлено: 5" in final and "ИИ прочитал: 4" in final and "Не файлы (ссылки/страницы): 1" in final
    assert len(await db.get_files()) == 5

import json

import httpx
import pytest

from kapibara.features.sdo import membership

BASE = "https://online-edu.mirea.ru"
COURSE_ID = 41
USER_ID = 17
GROUP = "БСБО-22-26"


def _document(body="", *, user_id=USER_ID, course_id=1, context_id=USER_ID):
    config = json.dumps({
        "wwwroot": BASE, "sesskey": "synthetic", "courseId": course_id,
        "userId": user_id, "contextInstanceId": context_id,
    })
    return f"<html><head><script>var M = {{}};\nM.cfg = {config};</script></head><body>{body}</body></html>"


def _row(user_id, group, *, course_id=COURSE_ID, origin=BASE, link_to=None):
    profile = link_to or f"{origin}/user/view.php?id={user_id}&amp;course={course_id}"
    return f"""<tr>
        <td class="cell c0"><input type="checkbox" id="user{user_id}"></td>
        <td class="cell c1"><a class="d-inline-block aabtn" href="{profile}">Одинаковое имя</a></td>
        <td class="cell c2">student{user_id}@example.test</td>
        <td class="cell c3">{group}</td>
    </tr>"""


def _roster(rows, *, user_id=USER_ID, course_id=COURSE_ID, group_header="Группы", next_link=None):
    nav = f'<nav class="pagination"><a class="page-link" href="{next_link}">2</a></nav>' if next_link else ""
    body = f"""<form id="participantsform" data-course-id="{course_id}" method="post">
    {nav}<table id="participants" class="generaltable">
        <thead><tr>
            <th class="header c0" scope="col"></th>
            <th class="header c1" scope="col">Имя / Фамилия</th>
            <th class="header c2" scope="col">Адрес электронной почты</th>
            <th class="header c3" scope="col">{group_header}</th>
        </tr></thead>
        <tbody>{rows}</tbody>
    </table></form>"""
    return _document(body, user_id=user_id, course_id=course_id, context_id=course_id)


def _client(reply, requests=None):
    def handle(request):
        assert request.method == "GET"
        assert request.url.host == "online-edu.mirea.ru"
        if requests is not None:
            requests.append(request.url)
        if callable(reply):
            return reply(request)
        return _html_response(reply)

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handle),
        follow_redirects=True,
        cookies={"MoodleSession": "synthetic"},
    )


def _html_response(body):
    return httpx.Response(200, text=body, headers={"content-type": "text/html; charset=utf-8"})


async def test_current_user_comes_from_dashboard_config():
    urls = []
    async with _client(_document('<a href="/user/profile.php?id=99">Профиль</a>'), urls) as client:
        assert await membership.current_user_id(client) == USER_ID
    assert [url.path for url in urls] == ["/my/"]


@pytest.mark.parametrize("body", [
    _document(user_id=0),
    _document(user_id=1, context_id=0),
    _document(context_id=COURSE_ID),
    _document(user_id=True),
    _document(user_id="17"),
    _document().replace(BASE, "https://fake.example.test"),
    _document().replace("</head>", '<script>M.cfg = {"userId": 99};</script></head>'),
    '<html><head></head><body><script>M.cfg = {"userId": 17};</script></body></html>',
])
async def test_current_user_rejects_missing_or_ambiguous_dashboard_config(body):
    async with _client(body) as client:
        assert await membership.current_user_id(client) is None


async def test_only_the_authenticated_students_full_group_is_returned():
    rows = _row(30, "БСБО-01-26") + _row(USER_ID, GROUP)
    urls = []
    async with _client(_roster(rows), urls) as client:
        assert await membership.course_groups(client, COURSE_ID, USER_ID) == {GROUP}
    assert [(url.path, url.params.get("id")) for url in urls] == [("/user/index.php", str(COURSE_ID))]


@pytest.mark.parametrize("body", [
    _roster(_row(30, GROUP)),
    _roster(_row(USER_ID, GROUP), user_id=30),
    _roster(_row(USER_ID, GROUP), user_id=float(USER_ID)),
    _roster(_row(USER_ID, GROUP), course_id=42),
    _roster(_row(USER_ID, GROUP, course_id=42)),
    _roster(_row(USER_ID, GROUP, origin="https://fake.example.test")),
    _roster(_row(USER_ID, GROUP, link_to=f"/user/view.php?id={USER_ID}&amp;id=30&amp;course={COURSE_ID}")),
    _roster(_row(USER_ID, GROUP, link_to=f"/user/profile.php?id={USER_ID}")),
    _roster(_row(USER_ID, GROUP) + _row(USER_ID, "БСБО-01-26")),
    _roster(_row(USER_ID, GROUP) + _row(USER_ID, GROUP)),
    _roster(_row(USER_ID, GROUP), group_header="Подразделение"),
    _roster(_row(USER_ID, GROUP), group_header="Группы").replace('class="cell c2"', 'class="cell c2" colspan="2"'),
    _roster(_row(USER_ID, f"Другое название, {GROUP}")),
    _roster(_row(USER_ID, "0")),
    _roster(_row(USER_ID, "Нет групп")),
    _roster(_row(USER_ID, "")),
])
async def test_missing_ambiguous_or_untrusted_membership_is_denied(body):
    async with _client(body) as client:
        assert await membership.course_groups(client, COURSE_ID, USER_ID) == set()


async def test_profile_department_does_not_confirm_roster_membership():
    body = _roster(_row(USER_ID, "Нет групп")).replace(
        "</body>",
        f"<dl><dt>Подразделение (группа)</dt><dd>{GROUP}</dd></dl></body>",
    )
    async with _client(body) as client:
        assert await membership.course_groups(client, COURSE_ID, USER_ID) == set()


def _course_profile(group: str, *, user_id=USER_ID, course_id=COURSE_ID, description=""):
    value = f"<li class='contentnode'><dl><dt>Подразделение (группа)</dt><dd>{group}</dd></dl></li>" if group else ""
    return _document(
        "<div class='userprofile'>"
        f"<div class='description'>{description}</div>"
        "<div class='profile_tree'><section class='node_category'><div class='card-body'>"
        f"<ul>{value}</ul></div></section></div></div>",
        user_id=user_id, course_id=course_id, context_id=course_id,
    )


@pytest.mark.parametrize(("roster_name", "allow_profile", "matches", "reads_profile"), [
    ("Нет групп", False, False, False),
    ("Нет групп", True, True, True),
    ("БСБО-23-26", True, False, False),
    (GROUP, True, True, False),
])
async def test_course_group_falls_back_to_profile_only_without_roster_confirmation(
    roster_name, allow_profile, matches, reads_profile,
):
    urls = []

    def reply(request):
        if request.url.path == "/user/index.php":
            return httpx.Response(200, html=_roster(_row(USER_ID, roster_name)))
        assert request.url.params["id"] == str(USER_ID) and request.url.params["course"] == str(COURSE_ID)
        return httpx.Response(200, html=_course_profile("БСБО‑22‑26"))

    async with _client(reply, urls) as client:
        assert await membership.course_group_matches(client, COURSE_ID, USER_ID, GROUP,
                                                      allow_profile=allow_profile) is matches
    assert any(url.path == "/user/view.php" for url in urls) is reads_profile


@pytest.mark.parametrize(("roster_name", "department", "allow_profile", "cohort", "matches", "reads_profile"), [
    ("Практическая подгруппа 2", GROUP, True, True, True, True),
    ("Поток БИ", GROUP, True, False, False, False),
    ("Поток БИ", GROUP, False, True, False, False),
    ("Поток БИ", "БСБО-23-26", True, True, False, True),
    (f"Подгруппа {GROUP}", GROUP, True, True, True, True),
    ("Подгруппа БСБО‑23‑26", GROUP, True, True, False, False),
    (f"Поток {GROUP} / БСБО-23-26", GROUP, True, True, False, False),
])
async def test_profile_for_materials_preserves_conflicting_academic_roster_code(
    roster_name, department, allow_profile, cohort, matches, reads_profile,
):
    urls = []

    def reply(request):
        if request.url.path == "/user/index.php":
            return httpx.Response(200, html=_roster(_row(USER_ID, roster_name)))
        assert request.url.params["id"] == str(USER_ID) and request.url.params["course"] == str(COURSE_ID)
        return httpx.Response(200, html=_course_profile(department))

    async with _client(reply, urls) as client:
        assert await membership.course_group_matches(client, COURSE_ID, USER_ID, GROUP,
                                                     allow_profile=allow_profile,
                                                     allow_profile_for_cohort=cohort) is matches
    assert any(url.path == "/user/view.php" for url in urls) is reads_profile


@pytest.mark.parametrize("body", [
    _course_profile(GROUP, user_id=USER_ID + 1),
    _course_profile(GROUP, course_id=COURSE_ID + 1),
    _course_profile("", description=(
        "<div class='userprofile'><div class='profile_tree'><section class='node_category'><div class='card-body'>"
        f"<ul><li class='contentnode'><dl><dt>Подразделение (группа)</dt><dd>{GROUP}</dd></dl></li></ul>"
        "</div></section></div></div>"
    )),
])
async def test_profile_fallback_requires_the_system_field_in_the_own_course_profile(body):
    async with _client(body) as client:
        assert not await membership.course_group_matches(client, COURSE_ID, USER_ID, GROUP,
                                                         allow_profile=True, roster=set())


async def test_course_groups_rejects_zero_id_without_request():
    urls = []
    async with _client(_roster(_row(USER_ID, GROUP)), urls) as client:
        assert await membership.course_groups(client, COURSE_ID, 0) == set()
        assert await membership.course_groups(client, 0, USER_ID) == set()
    assert not urls


async def test_own_row_on_next_page_of_the_same_roster():
    urls = []

    def reply(request):
        if request.url.params["page"] == "0":
            link = f"/user/index.php?id={COURSE_ID}&amp;page=1"
            body = _roster(_row(30, "БСБО-01-26"), next_link=link)
        else:
            body = _roster(_row(USER_ID, GROUP))
        return _html_response(body)

    async with _client(reply, urls) as client:
        assert await membership.course_groups(client, COURSE_ID, USER_ID) == {GROUP}
    assert [url.params.get("page") for url in urls] == ["0", "1"]


@pytest.mark.parametrize("base_url", [BASE, "https://fake.example.test"])
async def test_participant_pagination_is_bounded_and_stays_on_moodle(base_url):
    urls = []

    def reply(request):
        next_page = int(request.url.params["page"]) + 1
        url = f"{base_url}/user/index.php?id={COURSE_ID}&amp;page={next_page}"
        return _html_response(_roster(_row(30, GROUP), next_link=url))

    async with _client(reply, urls) as client:
        assert await membership.course_groups(client, COURSE_ID, USER_ID) == set()
    if base_url == BASE:
        assert [url.params.get("page") for url in urls] == ["0", "1", "2", "3"]
    else:
        assert len(urls) == 1


@pytest.mark.parametrize("redirect", [f"{BASE}/login/index.php", "https://fake.example.test/steal"])
async def test_never_follows_dashboard_or_roster_redirects(redirect):
    urls = []

    def reply(request):
        return httpx.Response(302, headers={"location": redirect})

    async with _client(reply, urls) as client:
        assert await membership.current_user_id(client) is None
        assert await membership.course_groups(client, COURSE_ID, USER_ID) == set()
    assert [url.path for url in urls] == ["/my/", "/user/index.php"]


async def test_rejects_non_html_and_oversized_documents(monkeypatch):
    def body_json(request):
        return httpx.Response(200, json={"source": _document()})

    async with _client(body_json) as client:
        assert await membership.current_user_id(client) is None
    monkeypatch.setattr(membership, "_MAX_HTML_BYTES", 100)
    async with _client(_document()) as client:
        assert await membership.current_user_id(client) is None

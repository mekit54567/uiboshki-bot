import json

import httpx
import pytest

from kapibara.features.sdo import availability
from tests.test_sdo_membership import BASE, COURSE_ID, _document, _html_response


def _module(module_id=23, kind="resource", **overrides):
    return {
        "id": module_id,
        "module": kind,
        "plugin": f"mod_{kind}",
        "sectionid": 8,
        "visible": True,
        "uservisible": True,
        "accessvisible": True,
        "stealth": False,
        "hascmrestrictions": False,
        "url": f"{BASE}/mod/{kind}/view.php?id={module_id}",
        **overrides,
    }


def _state(modules, *, course_id=COURSE_ID, section_visible=True, module_ids=None):
    return {
        "course": {"id": course_id, "sectionlist": [8]},
        "section": [{
            "id": 8,
            "visible": section_visible,
            "hasrestrictions": False,
            "cmlist": module_ids if module_ids is not None else [module["id"] for module in modules],
        }],
        "cm": modules,
    }


def _client(state, requests=None, ajax_reply=None):
    def handler(request):
        if requests is not None:
            requests.append(request.url)
        if request.url.path == "/my/":
            assert request.method == "GET"
            return _html_response(_document())
        assert request.url.host == "online-edu.mirea.ru"
        assert request.url.path == "/lib/ajax/service.php"
        assert request.method == "POST"
        assert request.url.params["sesskey"] == "synthetic"
        assert json.loads(request.content) == [
            {"index": 0, "methodname": "core_courseformat_get_state", "args": {"courseid": COURSE_ID}},
        ]
        return ajax_reply or httpx.Response(200, json=[{"error": False, "data": json.dumps(state)}])

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        cookies={"MoodleSession": "synthetic"},
    )


async def test_returns_canonical_resource_and_folder_only():
    state = _state([_module(), _module(24, "folder"), _module(25, "assign")])
    urls = []
    async with _client(state, urls) as client:
        assert await availability.open_course_modules(client, COURSE_ID) == {23, 24}
    assert [url.path for url in urls] == ["/my/", "/lib/ajax/service.php"]


async def test_accepts_stock_state_with_sql_ids_serialized_as_strings():
    state = {
        "course": {"id": str(COURSE_ID), "sectionlist": ["8", 9, "10"]},
        "section": [
            {"id": "8", "visible": True, "cmlist": [23], "parentsectionid": None},
            {"id": "9", "visible": True, "cmlist": ["24"], "parentsectionid": "8"},
            {"id": 10, "visible": True, "hasrestrictions": True, "cmlist": ["25"]},
        ],
        "cm": [
            _module("23", sectionid="8"),
            _module(24, "folder", sectionid="9"),
            _module("25", sectionid=10),
        ],
    }
    async with _client(state) as client:
        assert await availability.course_module_scope(client, COURSE_ID) == {23, 24}


@pytest.mark.parametrize("aliases", [[23, "23"], [23, True], [23, "024"], [23, " 24"]])
async def test_section_rejects_duplicate_or_noncanonical_module_ids(aliases):
    state = _state([_module("23"), _module("24")], course_id=str(COURSE_ID), module_ids=aliases)
    async with _client(state) as client:
        assert await availability.course_module_scope(client, COURSE_ID) == set()


@pytest.mark.parametrize("module", [
    _module(accessvisible=False),
    _module(accessvisible=1),
    _module(accessvisible=None),
    _module(uservisible=False),
    _module(visible=False),
    _module(stealth=True),
    _module(plugin="mod_folder"),
    _module(sectionid=9),
    _module(url="https://elsewhere.example.test/mod/resource/view.php?id=23"),
    _module(url=f"{BASE}/mod/resource/view.php?id=23&id=24"),
    _module(url=f"{BASE}/mod/resource/view.php?id=24"),
])
async def test_ambiguous_or_restricted_module_is_excluded(module):
    async with _client(_state([module])) as client:
        assert await availability.open_course_modules(client, COURSE_ID) == set()


@pytest.mark.parametrize("state", [
    _state([_module()], course_id=42),
    _state([_module()], course_id=float(COURSE_ID)),
    _state([_module()], section_visible=False),
    _state([_module()], module_ids=[24]),
    _state([_module(), _module()], module_ids=[23]),
])
async def test_valid_module_needs_matching_course_and_section(state):
    async with _client(state) as client:
        assert await availability.open_course_modules(client, COURSE_ID) == set()


@pytest.mark.parametrize("response", [
    httpx.Response(200, json=[{"error": True, "data": "{}"}]),
    httpx.Response(200, json=[{"error": False, "data": {"course": {"id": COURSE_ID}}}]),
    httpx.Response(302, headers={"location": "https://elsewhere.example.test/"}),
    httpx.Response(200, text=_document()),
])
async def test_api_error_is_denied_without_following_redirects(response):
    urls = []
    async with _client({}, urls, response) as client:
        assert await availability.open_course_modules(client, COURSE_ID) == set()
    assert len(urls) == 2


async def test_invalid_course_id_makes_no_request():
    urls = []
    async with _client({}, urls) as client:
        assert await availability.open_course_modules(client, 0) == set()
    assert not urls

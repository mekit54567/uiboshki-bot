"""Chromium checks for the file review UI using synthetic operations only."""

import hashlib
from html import escape
import time
from pathlib import Path

import pytest

from tests.test_my_ai_browser import account, chromium, stand  # noqa: F401

OPERATION = "b5d1c002-fae4-4a16-865a-a9e6743a1128"
PAGE = f"/my-ai/submission/#{OPERATION}"
API = f"/api/v1/my-ai/submission/{OPERATION}"
CONTENT = b"<script>never-execute-fixture</script>\n"
SHA = hashlib.sha256(CONTENT).hexdigest()
REVIEW = "opaque-review-token.01234"
TITLE = "<img src=x onerror=alert(1)> Тестовое задание " + "длинно" * 20


@pytest.fixture
def preview(stand):  # noqa: F811 - imported pytest fixture
    _, open_page, session, origin = stand
    page = open_page(320, "dark")
    state = {
        "metadata_status": 200,
        "file_status": 200,
        "file": CONTENT,
        "result": {"state": "submitted"},
        "confirm_status": 200,
        "calls": [],
        "operation": {
            "account": "Тестовый студент",
            "cmid": 4242,
            "title": TITLE,
            "course": "Учебный курс",
            "name": "задание.html",
            "size": len(CONTENT),
            "sha256": SHA,
            "review_token": REVIEW,
            "expires": int(time.time()) + 600,
            "state": "awaiting_confirmation",
        },
    }

    def api(route):
        req = route.request
        state["calls"].append((req.method, req.url.removeprefix(origin), req.headers.get("authorization"),
                               req.post_data_json if req.method == "POST" else None, req.headers.get("origin")))
        if req.url.endswith("/file"):
            route.fulfill(status=state["file_status"], body=state["file"], content_type="text/html")
        elif req.url.endswith("/confirm"):
            route.fulfill(status=state["confirm_status"], json=state["result"])
        else:
            data = dict(state["operation"])
            if req.headers.get("authorization") == "Bearer another-account":
                data["account"] = "Другой тестовый студент"
            route.fulfill(status=state["metadata_status"], json=data)

    page.context.route(origin + API + "**", api)
    return page, origin, session, state


def submit(page):
    return page.get_by_role("button", name="Сдать этот файл", exact=True)


def download(page):
    return page.get_by_role("button", name="Скачать файл для проверки", exact=True)


def writes(state):
    return [record for record in state["calls"] if record[0] == "POST"]


def test_file_metadata_download_and_one_explicit_confirmation(preview):
    from playwright.sync_api import expect

    page, origin, session, state = preview
    page.goto(origin + PAGE)
    expect(submit(page)).to_be_visible()
    expect(page.get_by_text(TITLE, exact=True)).to_be_visible()
    expect(page.get_by_text("Учебный курс", exact=True)).to_be_visible()
    expect(page.get_by_text(SHA, exact=True)).to_be_hidden()
    page.get_by_text("Технические детали", exact=True).click()
    expect(page.get_by_text("4242", exact=True)).to_be_visible()
    expect(page.get_by_text(SHA, exact=True)).to_be_visible()
    assert page.locator("main img").count() == 0
    assert page.evaluate("document.documentElement.scrollWidth") == 320
    assert len(page.context.pages) == 1 and not writes(state)
    with page.expect_download() as artifact:
        download(page).click()
    saved = artifact.value
    assert saved.suggested_filename == "задание.html"
    assert saved.path().read_bytes() == CONTENT
    assert saved.url.startswith("blob:")
    assert len(page.context.pages) == 1
    assert state["calls"][1][:3] == ("GET", API + "/file", "Bearer " + session)
    assert not writes(state)
    submit(page).scroll_into_view_if_needed()
    point = submit(page).bounding_box()
    page.mouse.dblclick(point["x"] + point["width"] / 2, point["y"] + point["height"] / 2)
    expect(page.get_by_role("heading", level=1)).to_have_text("Работа сдана")
    expect(page.get_by_role("status")).to_have_text("СДО подтвердила получение файла.")
    assert writes(state) == [("POST", API + "/confirm", "Bearer " + session, {"sha256": SHA, "review_token": REVIEW}, origin)]
    expect(submit(page)).to_have_count(0)


def test_account_switch_needs_another_explicit_click(preview):
    from playwright.sync_api import expect

    page, origin, _, state = preview
    page.goto(origin + PAGE)
    expect(submit(page)).to_be_visible()
    # Change in this document deliberately avoids a storage event; the click itself must verify identity.
    page.evaluate("""() => localStorage.setItem('flutter.uib_token', JSON.stringify('another-account'))""")
    submit(page).click()
    expect(page.get_by_text("Другой тестовый студент", exact=True)).to_be_visible()
    expect(page.get_by_role("status")).to_contain_text("Вход изменился")
    assert not writes(state)
    assert state["calls"][-1][:3] == ("GET", API, "Bearer another-account")


@pytest.mark.parametrize("value", [None, "", " ", 1])
def test_missing_or_empty_review_token_never_shows_confirmation(preview, value):
    from playwright.sync_api import expect

    page, origin, _, state = preview
    if value is None:
        state["operation"].pop("review_token")
    else:
        state["operation"]["review_token"] = value
    page.goto(origin + PAGE)
    expect(page.get_by_role("status")).to_contain_text("Не удалось проверить")
    expect(submit(page)).to_have_count(0)
    assert not writes(state)


@pytest.mark.parametrize("state_code", [401, 403, 404, 410])
def test_unavailable_metadata_has_no_actions(preview, state_code):
    from playwright.sync_api import expect

    page, origin, _, state = preview
    state["metadata_status"] = state_code
    page.goto(origin + PAGE)
    expect(page.get_by_role("status")).to_contain_text("Вход устарел" if state_code == 401 else "Отправка недоступна")
    expect(submit(page)).to_have_count(0)
    expect(download(page)).to_have_count(0)
    assert not writes(state)


def test_cancel_is_navigation_without_write(preview):
    page, origin, _, state = preview
    page.route(origin + "/app", lambda route: route.fulfill(body="Синтетическая Капибара"))
    page.goto(origin + PAGE)
    page.get_by_role("link", name="Отмена", exact=True).click()
    assert page.url == origin + "/app"
    assert not writes(state)


@pytest.mark.parametrize("failure", ["mismatch", 401, 403, 404, 410])
def test_file_loss_and_hash_mismatch_disarm_action(preview, failure):
    from playwright.sync_api import expect

    page, origin, _, state = preview
    if failure == "mismatch":
        state["file"] = b"a" * len(CONTENT)  # Exact length, different SHA.
    else:
        state["file_status"] = failure
    page.goto(origin + PAGE)
    download(page).click()
    message = "Файл не совпал" if failure == "mismatch" else "Вход устарел" if failure == 401 else "Отправка недоступна"
    expect(page.get_by_role("status")).to_contain_text(message)
    expect(submit(page)).to_have_count(0)
    assert not writes(state)


@pytest.mark.parametrize(("result", "message"), [
    ("draft", "черновик"),
    ("unknown", "не подтверждён"),
    ("pending", "обрабатывается"),
    ("unrecognized", "не подтверждён"),
])
def test_confirmation_outcomes_are_not_reported_as_submitted(preview, result, message):
    from playwright.sync_api import expect

    page, origin, _, state = preview
    state["result"] = {"state": result}
    page.goto(origin + PAGE)
    submit(page).click()
    expect(page.get_by_role("status")).to_contain_text(message)
    expect(page.get_by_role("heading", level=1)).not_to_have_text("Работа сдана")
    expect(submit(page)).to_have_count(0)
    assert len(writes(state)) == 1


@pytest.mark.parametrize(("error", "message"), [
    (403, "Отправка недоступна"),
    (410, "Отправка недоступна"),
    (409, "не подтверждён"),
    (502, "не подтверждён"),
])
def test_server_refusal_never_retries_confirmation(preview, error, message):
    from playwright.sync_api import expect

    page, origin, _, state = preview
    state["confirm_status"] = error
    page.goto(origin + PAGE)
    submit(page).click()
    expect(page.get_by_role("status")).to_contain_text(message)
    expect(submit(page)).to_have_count(0)
    if error in (409, 502):
        page.get_by_role("button", name="Проверить состояние", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text("не подтверждён")
        expect(submit(page)).to_have_count(0)
    assert len(writes(state)) == 1


def test_expired_or_malformed_operation_never_writes(preview):
    from playwright.sync_api import expect

    page, origin, _, state = preview
    state["operation"]["expires"] = int(time.time()) - 20
    page.goto(origin + PAGE)
    expect(page.get_by_role("status")).to_contain_text("истекло")
    expect(submit(page)).to_have_count(0)
    page.goto(origin + "/my-ai/submission/?operation=" + OPERATION + "#invalid")
    expect(page.get_by_role("status")).to_contain_text("неполная")
    assert len(state["calls"]) == 1


def test_embedded_page_fails_closed_without_header_protection(preview):
    from playwright.sync_api import expect

    page, origin, _, state = preview
    # Test the client guard independently of the real frame-ancestors header.
    source = Path(__file__).parents[1] / "webapp/static/my-ai/submission/index.html"
    embedded = escape(source.read_text(), quote=True)
    page.route(origin + "/test-frame", lambda route: route.fulfill(
        content_type="text/html; charset=utf-8", body=f'<iframe id="preview-frame" srcdoc="{embedded}" title="Проверка"></iframe>',
    ))
    page.goto(origin + "/test-frame")
    frame = page.frame_locator("#preview-frame")
    expect(frame.get_by_role("status")).to_contain_text("в отдельной вкладке")
    expect(frame.get_by_role("button", name="Сдать этот файл")).to_have_count(0)
    assert not state["calls"]

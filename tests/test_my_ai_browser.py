"""Браузерная приёмка с Chromium, временной SQLite и тестовым клиентом OAuth.

Запуск: python -m pytest -q tests/test_my_ai_browser.py
Нужны Python Playwright и Chromium (CHROMIUM=/path/to/chromium при необходимости).
MY_AI_SCREENSHOTS указывает необязательный каталог для снимков.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import socket
from io import BytesIO
from threading import Thread
from time import monotonic, sleep
from itertools import pairwise
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
import uvicorn
from PIL import Image, ImageColor
from starlette.responses import PlainTextResponse

from database import ai_connections
from database.sessions import create_session
from kapibara.features.privacy import privacy
from webapp.routes import ai_connect
from webapp.server import app
from tests.test_personal_ai import call, rpc
from tests.test_webapp_auth import _make_init_data
from tests.test_webapp_smoke_browser import TG_STUB

CALLBACK_PATH = "/test-oauth-client/done"
CLAUDE_SETTINGS_URL = "https://claude.ai/customize/connectors#no_universal_links"
VERIFIER = "a" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
PROVIDER = "qwen"
SCOPES = ("study.read", "files.read", "settings.write", "submit.write")
POLICY_LABEL = re.compile(r"соглашени|обрабатываются данные", re.IGNORECASE)
ACCEPT_LABEL = re.compile(r"^(Привязать|Разрешить)$")


@pytest.fixture
def chromium(account):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runner:
        bundled = Path(runner.chromium.executable_path)
        executable = os.getenv("CHROMIUM") or (str(bundled) if bundled.is_file() else shutil.which("chromium"))
        if not executable:
            pytest.skip("установи Chromium или укажи путь в CHROMIUM")
        browser = runner.chromium.launch(executable_path=executable)
        yield browser
        browser.close()


@pytest.fixture
async def account(db, monkeypatch):
    monkeypatch.delenv("PERSONAL_AI_LAUNCH_AT", raising=False)
    monkeypatch.delenv("PERSONAL_AI_PROMO_END_AT", raising=False)
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", "222")
    monkeypatch.setenv("DESIGN3", "new")
    await db.upsert_user(222, "student", "Александра-Константинопольская")
    await privacy.give(222, "pd", "test")
    return await create_session(222, "browser")


@pytest.fixture
def stand(chromium, account, monkeypatch):
    async def local_app(scope, receive, send):
        if scope.get("path") == CALLBACK_PATH:
            await PlainTextResponse("Тестовый OAuth callback")(scope, receive, send)
        else:
            await app(scope, receive, send)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        issuer = f"http://127.0.0.1:{listener.getsockname()[1]}"
        callback = issuer + CALLBACK_PATH
        monkeypatch.setattr(ai_connect.deps, "WEBAPP_URL", issuer)
        monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({
            PROVIDER: {"redirects": [callback], "manual": True, "submit": True},
        }))
        server = uvicorn.Server(uvicorn.Config(local_app, lifespan="off", log_level="warning"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 5
            while not server.started and worker.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started, "локальный сервер OAuth не запустился"
            with httpx.Client(base_url=issuer, trust_env=False) as client:
                def open_page(width=390, theme="light", signed_in=True):
                    context = chromium.new_context(
                        viewport={"width": width, "height": 640},
                        color_scheme=theme,
                        service_workers="block",
                        proxy={"server": "http://127.0.0.1:1", "bypass": "127.0.0.1"},
                    )
                    context.set_default_timeout(8000)
                    if signed_in:
                        context.add_init_script(
                            f'if (location.origin === {json.dumps(issuer)}) '
                            f'localStorage.setItem("flutter.uib_token", {json.dumps(json.dumps(account))});'
                        )

                    def local_only(route):
                        url = urlsplit(route.request.url)
                        if f"{url.scheme}://{url.netloc}" == issuer:
                            route.continue_()
                        else:
                            route.abort()

                    context.route("**/*", local_only)
                    return context.new_page()

                yield client, open_page, account, issuer
        finally:
            for context in chromium.contexts:
                context.close()
            server.should_exit = True
            worker.join(timeout=5)


def open_consent(page, issuer, state="browser", scopes=SCOPES, provider=PROVIDER):
    oauth_query = urlencode({
        "client_id": provider, "redirect_uri": issuer + CALLBACK_PATH, "response_type": "code",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256",
        "scope": " ".join(scopes), "state": state,
    })
    with page.expect_response(lambda response: "/ai/authorize?" in response.url) as authorization:
        page.goto(f"{issuer}/ai/authorize?{oauth_query}")
    assert authorization.value.status == 307


def consent_controls(page):
    # Старый текст оставлен в селекторе, чтобы этот же тест можно было
    # запустить на базовом коммите и сравнить поведение.
    return (
        page.get_by_role("link", name=POLICY_LABEL),
        page.get_by_role("button", name=ACCEPT_LABEL),
        page.get_by_role("button", name="Отмена", exact=True),
    )


def capture(page, name):
    if directory := os.getenv("MY_AI_SCREENSHOTS"):
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path / f"{name}.png", full_page=True)


def assert_narrow_rows(controls):
    rows = [control.bounding_box() for control in controls]
    assert all(row is not None and row["height"] >= 44 for row in rows)
    for above, below in pairwise(rows):
        assert below["y"] - (above["y"] + above["height"]) >= 8, (
            "Ссылка, подтверждение и отмена должны идти отдельными рядами с зазором"
        )


def callback_query(page, issuer):
    page.wait_for_url(issuer + CALLBACK_PATH + "?**")
    return parse_qs(urlsplit(page.url).query)


def assert_consent_layout(page, provider_name):
    heading = page.get_by_role("heading", level=1, name=provider_name, exact=True)
    assert heading.evaluate("""el => {
        const range = document.createRange();
        range.selectNodeContents(el);
        const lines = range.getClientRects();
        const bounds = el.getBoundingClientRect();
        return lines.length === 1 && lines[0].left >= bounds.left - 1 && lines[0].right <= bounds.right + 1;
    }"""), "Название сервиса должно целиком помещаться на одной строке"
    if provider_name == "ChatGPT":
        help_link = page.get_by_role("link", name="О разрешениях ChatGPT", exact=True)
        assert help_link.evaluate("""el => {
            const range = document.createRange();
            range.setStart(el.firstChild, 0);
            range.setEnd(el.firstChild, 'О разрешениях'.length);
            return range.getClientRects().length === 1;
        }"""), "Предлог «О» должен оставаться рядом со словом «разрешениях»"
    for label in page.locator(".my-ai-rights label").all():
        assert label.evaluate("""label => {
            const input = label.querySelector("input").getBoundingClientRect();
            const range = document.createRange();
            range.selectNodeContents(label.querySelector("span").firstChild);
            const line = range.getClientRects()[0];
            const row = label.getBoundingClientRect();
            return row.height >= 44 && input.right < line.left &&
                Math.abs((input.top + input.bottom - line.top - line.bottom) / 2) <= line.height * .16;
        }"""), "Флажок должен быть напротив первой строки внутри нажатия высотой от 44 px"


@pytest.mark.parametrize("width", [320, 375, 390, 430, 1440])
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("provider", [PROVIDER, "chatgpt"])
def test_consent_controls_fit_and_can_be_activated(stand, monkeypatch, width, theme, provider):
    client, open_page, account, issuer = stand
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({provider: {"redirects": [issuer + CALLBACK_PATH]}}))
    page = open_page(width, theme)
    open_consent(page, issuer, provider=provider)
    controls = consent_controls(page)
    for control in controls:
        control.wait_for(state="visible")
    assert not page.get_by_role("button", name="Назад", exact=True).is_visible()
    for label, hint, checked in (
        ("Расписание, дедлайны и баллы", "Выбрано по умолчанию", True),
        ("Материалы и файлы работ", "читать файлы и сохранять копии", False),
        ("Сдача работ в СДО", "только если для сервиса включена сдача", False),
    ):
        box = page.get_by_role("checkbox", name=label, exact=True)
        assert box.is_checked() == checked
        assert hint in page.locator("#" + box.get_attribute("aria-describedby")).inner_text()
    assert page.get_by_role("link", name="О разрешениях ChatGPT").count() == int(provider == "chatgpt")
    if width <= 430:
        assert_narrow_rows(controls)
    assert page.locator("html").get_attribute("data-dark") == ("1" if theme == "dark" else "0")

    page.locator("html[data-fresh='1']").wait_for()
    provider_name = "ChatGPT" if provider == "chatgpt" else "Qwen"
    assert_consent_layout(page, provider_name)
    normal_size = page.locator("h1").evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
    capture(page, f"consent-{provider}-{width}-{theme}-100")
    page.locator("#panel").evaluate("""root => {
      const text = root.querySelectorAll('h1, h2, p, label, legend, button, a, span');
      const sizes = [...text].map(el => parseFloat(getComputedStyle(el).fontSize));
      text.forEach((el, index) => { el.style.fontSize = sizes[index] * 2 + 'px'; });
    }""")
    assert page.locator("h1").evaluate("el => parseFloat(getComputedStyle(el).fontSize)") == pytest.approx(2 * normal_size)
    assert_consent_layout(page, provider_name)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if width <= 430:
        assert_narrow_rows(controls)
    rects = []
    for control in controls:
        control.scroll_into_view_if_needed()
        assert control.evaluate("""element => [...element.getClientRects()].some(rect => {
          const target = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
          return element.contains(target);
        })""")
        rects.append(control.evaluate("""element => [...element.getClientRects()].map(rect =>
          ({left: rect.left, right: rect.right, top: rect.top + scrollY, bottom: rect.bottom + scrollY}))"""))
        control.focus()
        assert control.evaluate("element => document.activeElement === element")
    for index, fragments in enumerate(rects):
        for a in fragments:
            for b in [fragment for control in rects[index + 1:] for fragment in control]:
                assert min(a["right"], b["right"]) <= max(a["left"], b["left"]) or (
                    min(a["bottom"], b["bottom"]) <= max(a["top"], b["top"])
                )

    capture(page, f"consent-{provider}-{width}-{theme}-200")

    policy, accept, cancel = controls
    files = page.get_by_role("checkbox", name="Материалы и файлы работ", exact=True)
    assert not files.is_checked()
    page.locator("label").filter(has=files).locator("small").click()
    assert files.is_checked()
    with page.expect_popup() as popup:
        policy.click()
    popup.value.wait_for_url(f"{issuer}/privacy**")
    popup.value.close()
    assert page.locator('input[value="study.read"]').is_checked()
    assert page.locator('input[value="files.read"]').is_checked()
    policy.focus()
    page.keyboard.press("Tab")
    assert accept.evaluate("element => document.activeElement === element")
    page.keyboard.press("Tab")
    assert cancel.evaluate("element => document.activeElement === element")
    page.keyboard.press("Enter")
    assert callback_query(page, issuer) == {"error": ["access_denied"], "state": ["browser"], "iss": [issuer]}
    overview = client.get("/api/v1/my-ai", headers={"Authorization": f"Bearer {account}"})
    assert overview.json()["connections"] == []


@pytest.mark.consent_real
def test_consent_retry_selective_grant_and_revoke(stand):
    client, open_page, account, issuer = stand
    page = open_page(signed_in=False)
    open_consent(page, issuer, state="selected")
    resume = page.get_by_role("button", name="Я вошёл — продолжить", exact=True)
    resume.wait_for(state="visible")
    capture(page, "oauth-01-login-required")
    page.evaluate(
        "token => localStorage.setItem('flutter.uib_token', JSON.stringify(token))",
        account,
    )
    resume.click()
    _, accept, cancel = consent_controls(page)
    accept.wait_for(state="visible")
    page.locator('input[value="study.read"]').uncheck()
    accept.click()
    page.get_by_text("Выбери хотя бы одно", exact=False).wait_for(state="visible")

    page.locator('input[value="study.read"]').check()
    page.locator('input[value="settings.write"]').check()
    capture(page, "oauth-02-selected-rights")
    page.route("**/api/v1/my-ai/consent", lambda route: route.abort(), times=1)
    accept.click()
    page.get_by_text(re.compile(r"Нет связи с сервером|Не удалось завершить подключение")).wait_for(state="visible")
    assert page.locator('input[value="settings.write"]').is_checked()
    capture(page, "oauth-03-retry-after-network-error")
    pending = []
    page.route("**/api/v1/my-ai/consent", lambda route: pending.append(route))
    with page.expect_request("**/api/v1/my-ai/consent"):
        accept.click()
    accept.wait_for(state="visible")
    assert accept.is_disabled() and cancel.is_disabled()
    assert page.locator('input[value="study.read"]').is_disabled()
    accept.evaluate("button => button.click()")
    cancel.evaluate("button => button.click()")
    capture(page, "oauth-04-request-pending")
    assert len(pending) == 1
    pending[0].continue_()
    query = callback_query(page, issuer)
    assert len(pending) == 1
    page.unroute("**/api/v1/my-ai/consent")
    assert query["state"] == ["selected"] and query["iss"] == [issuer]

    def exchange(code):
        response = client.post("/ai/token", data={
            "grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER,
            "client_id": PROVIDER, "redirect_uri": issuer + CALLBACK_PATH, "resource": f"{issuer}/mcp",
        })
        assert response.status_code == 200
        return response.json()

    tokens = exchange(query["code"][0])
    assert set(tokens["scope"].split()) == {"study.read", "settings.write"}
    headers = {"Authorization": f"Bearer {account}"}

    def grants():
        return client.get("/api/v1/my-ai", headers=headers).json()["connections"]

    page.goto(f"{issuer}/my-ai/")
    summary = page.locator('details[data-client="qwen"] > summary')
    summary.focus()
    page.keyboard.press("Enter")
    remove_scope = page.get_by_role("button", name=re.compile(r"Отключить.*напоминани", re.IGNORECASE))
    remove_scope.focus()
    page.keyboard.press("Enter")
    page.get_by_role("listitem").filter(has_text="Изменение личных целей и напоминаний").wait_for(state="detached")
    page.get_by_role("listitem").filter(has_text="Расписание, дедлайны и баллы").wait_for()
    assert grants()[0]["scopes"] == "study.read"
    assert summary.evaluate("element => document.activeElement === element")
    capture(page, "oauth-keyboard-scope-revoked")
    revoke = page.get_by_role("button", name="Отозвать подключение", exact=True)
    revoke.focus()
    page.keyboard.press("Enter")
    summary.wait_for(state="detached")
    page.locator("#panel > h1:focus").wait_for()
    assert page.get_by_role("heading", name="Выданный доступ").count() == 0
    assert grants() == []
    assert client.post("/mcp", headers={"Authorization": f'Bearer {tokens["access_token"]}'}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
    }).status_code == 401
    capture(page, "oauth-05-connection-revoked")

    open_consent(page, issuer, state="reconnect", scopes=("study.read", "files.read"))
    page.get_by_role("checkbox", name="Материалы и файлы работ").check()
    consent_controls(page)[1].click()
    new_scopes = exchange(callback_query(page, issuer)["code"][0])["scope"].split()
    assert set(new_scopes) == {"study.read", "files.read"}
    assert set(grants()[0]["scopes"].split()) == set(new_scopes)
    page.goto(f"{issuer}/my-ai/")
    page.get_by_text("Qwen", exact=True).click()
    page.get_by_role("button", name="Отозвать подключение", exact=True).wait_for()
    capture(page, "oauth-06-reconnected")


def test_submit_choice_depends_on_service_setting(stand, monkeypatch):
    client, open_page, _, issuer = stand
    callback = issuer + CALLBACK_PATH
    config = {PROVIDER: {"redirects": [callback], "submit": False}}
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps(config))
    page = open_page(320, "dark")
    open_consent(page, issuer, scopes=("submit.write",))
    box = page.get_by_role("checkbox", name="Сдача работ в СДО", exact=True)
    # 307 и событие load не гарантируют, что /my-ai уже вернул права.
    # count() читает DOM немедленно, поэтому сначала ждём именно нужный флажок.
    box.wait_for(state="visible")
    assert page.get_by_role("checkbox").count() == 1 and not box.is_checked()
    box.check()
    consent_controls(page)[1].click()
    code = callback_query(page, issuer)["code"][0]
    tokens = client.post("/ai/token", data={
        "grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER,
        "client_id": PROVIDER, "redirect_uri": callback,
    }).json()
    assert tokens["scope"] == "submit.write"
    assert rpc(client, tokens, "tools/list", {}).json()["result"]["tools"] == []
    result = rpc(client, tokens, "tools/call", {"name": "prepare_upload", "arguments": {}}).json()["result"]
    assert result["isError"] and "Сдача через этот клиент выключена" in result["content"][0]["text"]

    config[PROVIDER]["submit"] = True
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps(config))
    assert "prepare_upload" in {tool["name"] for tool in rpc(client, tokens, "tools/list", {}).json()["result"]["tools"]}


@pytest.fixture
async def second_account(db):
    await db.upsert_user(223, "second_student", "Наталья")
    await privacy.give(223, "pd", "test")
    return await create_session(223, "browser")


def test_expired_consent_requires_fresh_account_and_selection(second_account, stand, monkeypatch):
    client, open_page, account, issuer = stand
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", "222,223")
    page = open_page(signed_in=False)

    def set_session(token):
        page.evaluate("token => localStorage.setItem('flutter.uib_token', JSON.stringify(token))", token)

    open_consent(page, issuer, state="fresh-account")
    resume = page.get_by_role("button", name="Я вошёл — продолжить", exact=True)
    resume.wait_for()
    set_session(account)
    resume.click()
    page.get_by_text("Аккаунт: Александра-Константинопольская", exact=True).wait_for()
    _, accept, _ = consent_controls(page)
    extra_scope = page.locator('input[value="settings.write"]')
    extra_scope.check()
    logout = client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {account}"})
    assert logout.status_code == 200
    with page.expect_response(lambda response: response.url.endswith("/my-ai/consent")) as submit:
        accept.click()
    assert submit.value.status == 401
    page.get_by_role("link", name=re.compile("Войти в Капибару")).wait_for()
    assert accept.count() == 0
    assert page.get_by_role("checkbox").count() == 0
    assert page.get_by_text("Аккаунт: Александра-Константинопольская", exact=True).count() == 0
    login = page.get_by_role("link", name=re.compile("Войти в Капибару"))
    assert login.evaluate("el => document.activeElement === el")
    page.keyboard.press("Tab")
    assert resume.evaluate("el => document.activeElement === el")
    capture(page, "oauth-expired-session")

    set_session(second_account)
    resume.click()
    page.get_by_text("Аккаунт: Наталья", exact=True).wait_for()
    assert page.locator('input[value="study.read"]').is_checked()
    assert not extra_scope.is_checked()
    capture(page, "oauth-fresh-account")
    with page.expect_request("**/api/v1/my-ai/consent") as request:
        accept.click()
    assert request.value.post_data_json["scopes"] == ["study.read"]
    query = callback_query(page, issuer)
    assert query["state"] == ["fresh-account"] and "code" in query


@pytest.fixture
async def accounts_with_access(account, second_account):
    redirect = "https://oauth-client.test/fixture"
    for user_id in (222, 223):
        code = await ai_connections.issue(user_id, PROVIDER, redirect, CHALLENGE, "study.read settings.write")
        await ai_connections.exchange(PROVIDER, code, redirect, CHALLENGE)


@pytest.mark.parametrize("action", ["approve", "remove_scope", "revoke"])
def test_stale_actions_require_review_after_account_switch(accounts_with_access, second_account, stand, monkeypatch, action):
    client, open_page, _, issuer = stand
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", "222,223")
    page = open_page()
    if action == "approve":
        open_consent(page, issuer, state="switched-account")
        button = consent_controls(page)[1]
        page.locator('input[value="settings.write"]').check()
    else:
        page.goto(issuer + "/my-ai/")
        page.locator('details[data-client="qwen"] > summary').click()
        label = "Отозвать подключение" if action == "revoke" else re.compile(r"Отключить.*напоминани")
        button = page.get_by_role("button", name=label)

    page.get_by_text("Аккаунт: Александра-Константинопольская", exact=True).wait_for()
    another_tab = page.context.new_page()
    another_tab.goto(issuer + "/privacy")
    another_tab.evaluate("token => localStorage.setItem('flutter.uib_token', JSON.stringify(token))", second_account)
    attempts = []
    page.on("request", lambda request: attempts.append(request.method)
            if "/my-ai/" in request.url and request.method in ("POST", "DELETE") else None)

    button.click()
    page.get_by_text("Аккаунт: Наталья", exact=True).wait_for()
    assert attempts == []
    identity = page.get_by_text("Аккаунт: Наталья", exact=True)
    assert identity.evaluate("el => document.activeElement === el")
    assert page.get_by_text("Вход изменился. Проверь аккаунт и выбери действие ещё раз.").is_visible()
    capture(page, f"oauth-account-changed-{action}")
    if action == "approve":
        assert not page.locator('input[value="settings.write"]').is_checked()
        button.click()
        assert callback_query(page, issuer)["state"] == ["switched-account"]
        assert attempts == ["POST"]
    else:
        overview = client.get("/api/v1/my-ai", headers={"Authorization": f"Bearer {second_account}"})
        assert set(overview.json()["connections"][0]["scopes"].split()) == {"study.read", "settings.write"}
        with page.expect_response(lambda response: response.request.method == "DELETE"
                                  and "/my-ai/" in response.url) as response:
            button.click()
        assert response.value.status == 200
        assert attempts == ["DELETE"]


def test_consent_can_be_cancelled_when_account_is_ineligible(stand, monkeypatch):
    client, open_page, account, issuer = stand
    monkeypatch.delenv("PERSONAL_AI_REVIEWERS")
    page = open_page()
    open_consent(page, issuer, state="ineligible")
    cancel = page.get_by_role("button", name="Отмена", exact=True)
    cancel.wait_for(state="visible")
    assert page.get_by_role("button", name=ACCEPT_LABEL).count() == 0
    assert page.get_by_role("checkbox").count() == 0
    capture(page, "oauth-07-ineligible")
    cancel.click()
    assert callback_query(page, issuer) == {"error": ["access_denied"], "state": ["ineligible"], "iss": [issuer]}
    overview = client.get("/api/v1/my-ai", headers={"Authorization": f"Bearer {account}"})
    assert overview.json()["connections"] == []


def open_shell(stand, monkeypatch, width, theme, fresh=True):
    _, open_page, _, origin = stand
    page = open_page(width, theme)
    page.add_init_script(f"""
      localStorage.setItem('flutter.uib_look_fresh', '{json.dumps(fresh)}');
      localStorage.setItem('flutter.uib_toured', 'true');
      localStorage.setItem('onboarded_v1', '1');
      localStorage.setItem('news_seen', 'v5.50');
    """)
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({
        "chatgpt": {"manual": True, "redirects": [origin + CALLBACK_PATH]},
        "claude": {"manual": True, "listing": origin + "/privacy"},
        "qwen": {"manual": True, "listing": origin + "/privacy"},
    }))

    # Оболочка параллельно запрашивает расписание и СДО. Подменяем её фоновые
    # запросы, сам экран подключений обращается к настоящему локальному API.
    def shell_data(route):
        path = urlsplit(route.request.url).path.replace("/api/v1/", "/api/")
        if path.startswith("/api/my-ai"):
            return route.fallback()
        data = {
            "/api/meta": {"api": 1, "features": {"design2": True, "design3": "opt"}, "links": {}},
            "/api/me": {"first_name": "Тест", "group": {"id": 7, "name": "Тестовая группа"}},
            "/api/today": {"date": "2026-12-02", "weekday": "Среда", "label": "2 декабря", "lessons": [], "deadlines": []},
            "/api/day": {"lessons": [], "weekday": "Среда"}, "/api/week": {"days": []},
            "/api/sdo/grades": {"courses": []}, "/api/sdo/status": {"connected": False},
            "/api/plus": {"hidden": True}, "/api/donate": {"hidden": True},
        }
        route.fulfill(json=data.get(path, {}))

    page.route("**/api/**", shell_data)
    return page, origin


def assert_model_entry_fits_at_double_font(entry):
    assert entry.evaluate("""button => {
      const labels = document.createTreeWalker(button, NodeFilter.SHOW_TEXT);
      while (labels.nextNode()) {
        const node = labels.currentNode;
        if (node.textContent.trim() !== 'Подключить AI-агента') continue;
        const label = node.parentElement;
        label.style.fontSize = parseFloat(getComputedStyle(label).fontSize) * 2 + 'px';
        const range = document.createRange();
        range.selectNode(node);
        const rects = [...range.getClientRects()];
        const word = new Range();
        word.setStart(node, 0);
        word.setEnd(node, 'Подключить'.length);
        if (word.getClientRects().length !== 1) return false;
        const bounds = button.getBoundingClientRect();
        return rects.length > 0 && rects.every(rect =>
          rect.left >= Math.max(bounds.left, 0) - 1 &&
          rect.right <= Math.min(bounds.right, innerWidth) + 1 &&
          rect.top >= bounds.top - 1 && rect.bottom <= bounds.bottom + 1
        ) && [button, label].every(el =>
          el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1
        );
      }
      return false;
    }""")


def assert_ai_model_selection(root):
    paragraphs = root.locator("p.my-ai-intro")
    paragraphs.nth(1).wait_for(state="visible")
    assert paragraphs.count() == 2
    assert "спрашивать про расписание, дедлайны и баллы" in paragraphs.nth(0).inner_text()
    assert "Файлы разрешаешь отдельно." in paragraphs.nth(1).inner_text()
    # Встроенное окно выезжает снизу. Два вызова bounding_box() могли
    # получить координаты разных кадров анимации и показать ложное наложение.
    intro, hint = paragraphs.evaluate_all("""rows => rows.map(p => {
        const {top, bottom, width} = p.getBoundingClientRect();
        return {top, bottom, width};
    })""")
    assert all(r["bottom"] > r["top"] and r["width"] > 0 for r in (intro, hint))
    assert intro["bottom"] <= hint["top"]
    cards = root.locator(".my-ai-client[data-client]")
    cards.nth(1).wait_for()
    assert cards.evaluate_all("cards => cards.map(card => card.dataset.client)") == ["chatgpt", "claude"]
    claude = root.locator('.my-ai-client[data-client="claude"]')
    assert root.get_by_text("Тестируем доступ к другим моделям", exact=True).count() == 0
    assert "Проверяем подключение" in claude.inner_text()
    assert claude.locator("summary, button, a, code, [tabindex]").count() == 0


@pytest.mark.parametrize(("width", "theme", "fresh"), [
    (320, "dark", True), (375, "light", True), (390, "light", True), (320, "dark", False), (1440, "light", False),
])
def test_ai_entry_from_pwa_settings(stand, monkeypatch, width, theme, fresh):
    page, origin = open_shell(stand, monkeypatch, width, theme, fresh)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
    page.goto(origin + "/app")
    page.get_by_role("tab", name="Ещё", exact=True).click()
    entry = page.get_by_role("button", name="Подключить AI-агента", exact=True)
    entry.wait_for()
    page.wait_for_load_state("networkidle")
    assert entry.evaluate("""button => {
      const actions = [...button.closest('.mf-list, .mr-grid').querySelectorAll('button')]
        .map(el => el.dataset.act);
      const i = actions.indexOf('myAI');
      return actions[i - 1] === 'look' && actions[i + 1] === 'security';
    }""")
    if width == 320:
        assert_model_entry_fits_at_double_font(entry)
    entry.focus()
    entry.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
    capture(page, f"settings-{width}-{theme}-{"fresh" if fresh else "classic"}")
    page.locator('[data-act="look"]:visible').click()
    reference = page.locator(".backrow button:visible").last
    icon_style = "el => [el.firstElementChild.textContent, getComputedStyle(el.firstElementChild).color]"
    appearance_icon = reference.evaluate(icon_style)
    reference.click()
    reference.wait_for(state="hidden")
    entry.click()
    page.wait_for_url(origin + "/my-ai/")
    page.get_by_role("heading", level=1, name="Подключение AI-агента").wait_for()
    card = page.locator('details[data-client="chatgpt"]')
    assert "Можно подключить" in card.locator(":scope > summary").inner_text()
    assert_ai_model_selection(page)
    capture(page, f"selection-{width}-{theme}-{'fresh' if fresh else 'classic'}")
    card.locator(":scope > summary").click()
    assert card.locator("ol li").count() == 3
    plugins_url = "https://chatgpt.com/plugins?no_universal_links=1"
    plugins = card.get_by_role("link", name="Открыть плагины ChatGPT")
    assert plugins.get_attribute("href") == plugins_url
    assert plugins.get_attribute("target") == "_blank"
    browser_copy = card.get_by_role("button", name="Скопировать ссылку для браузера")
    assert not browser_copy.is_visible()
    assert card.get_by_text("URL-адрес сервера MCP", exact=True).is_visible()
    card.get_by_role("button", name="Скопировать адрес MCP").click()
    assert page.evaluate("navigator.clipboard.readText()") == origin + "/mcp"
    card.get_by_text("Если открылось приложение", exact=True).click()
    browser_copy.click()
    assert page.evaluate("navigator.clipboard.readText()") == plugins_url
    card.get_by_text("Если открылось приложение", exact=True).click()
    assert_ai_model_selection(page)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    capture(page, f"chatgpt-card-{width}-{theme}-{'fresh' if fresh else 'classic'}")
    back = page.get_by_role("button", name="Назад", exact=True)
    assert back.evaluate(icon_style) == appearance_icon
    back.focus()
    page.keyboard.press("Enter")
    page.wait_for_url(origin + "/app?tab=more")
    entry.wait_for()


def test_ai_entry_from_mini_app_menu_and_deep_link(stand, monkeypatch):
    page, origin = open_shell(stand, monkeypatch, 320, "dark")
    telegram_init = _make_init_data(user={"id": 222, "first_name": "Тест"})
    page.add_init_script(TG_STUB % json.dumps(telegram_init))
    page.goto(origin + "/")
    page.locator("#more-btn").click()
    entry = page.get_by_role("button", name="Подключить AI-агента", exact=True)
    entry.wait_for()
    assert_model_entry_fits_at_double_font(entry)
    entry.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
    capture(page, "mini-app-entry-320-dark")
    entry.click()
    dialog = page.get_by_role("dialog", name="Подключение AI-агента")
    heading = dialog.get_by_role("heading", level=1)
    assert heading.evaluate("""el => {
      const word = el.firstChild;
      const range = document.createRange();
      range.setStart(word, 0);
      range.setEnd(word, word.textContent.trimEnd().length);
      return range.getClientRects().length === 1;
    }""")
    chatgpt = dialog.locator('details[data-client="chatgpt"] > summary')
    assert_ai_model_selection(dialog)
    capture(page, "mini-app-selection-320-dark")
    chatgpt.click()
    dialog.get_by_role("button", name="Скопировать адрес MCP").wait_for()
    assert not dialog.get_by_role("button", name="Скопировать ссылку для браузера").is_visible()
    plugins = dialog.get_by_role("link", name="Открыть плагины ChatGPT")
    assert plugins.get_attribute("href") == "https://chatgpt.com/plugins?no_universal_links=1"
    assert_ai_model_selection(dialog)
    capture(page, "mini-app-menu-320-dark")
    dialog.get_by_role("button", name="Закрыть").click()
    page.goto(origin + "/?tab=my-ai")
    chatgpt.wait_for()
    assert dialog.is_visible()
    assert_ai_model_selection(dialog)


@pytest.mark.parametrize("mini", [False, True])
def test_agent_hint_after_chat_opens_once_and_stays_out_of_history(stand, monkeypatch, mini):
    from tests.test_webapp_auth import BOT_TOKEN
    from webapp import deps

    page, origin = open_shell(stand, monkeypatch, 390, "light")
    page.route("**/subjects", lambda r: r.fulfill(json={"subjects": [], "quota": None}))
    page.route("**/chat", lambda r: r.fulfill(json={"content": "Учебный ответ", "agent_hint": True}))
    if mini:
        monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
        page.add_init_script(TG_STUB % json.dumps(_make_init_data()))
        page.goto(origin + "/")
        page.evaluate("switchTab('chat')")
        field = page.locator("#chat-input")
        submit = page.locator("#chat-send")
    else:
        page.goto(origin + "/app")
        page.get_by_role("tab", name="Учёба", exact=True).click()
        page.get_by_role("button", name=re.compile("Kapi ИИ")).click()
        field = page.get_by_role("textbox", name="Вопрос")
        submit = page.get_by_role("button", name="Отправить", exact=True)
    hint = page.locator('aside[aria-label="Подсказка о личном ИИ"]')
    assert hint.count() == 0
    field.fill("Первый вопрос")
    submit.click()
    hint.wait_for()
    assert "Что мне сдавать на этой неделе" in hint.inner_text()
    assert "Спроси своего ИИ" not in page.evaluate("JSON.stringify(localStorage)")
    assert hint.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    if mini:
        hint.get_by_text("Закрыть").click()
        field.fill("Другой вопрос")
        with page.expect_response("**/my-ai/hint") as reply:
            submit.click()
        assert reply.value.json() == {"ok": False}
        assert hint.count() == 0
    else:
        hint.get_by_text("Как подключить").click()
        page.wait_for_url(origin + "/my-ai/")
        page.locator('[data-client="chatgpt"]').wait_for()


def configure_claude_only(monkeypatch, ready=True):
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({
        "claude": {
            "manual": True,
            "manual_ready": ready,
            "redirects": ["https://claude.ai/api/mcp/auth_callback"],
        },
    }))


def text_contrast(element):
    # Классическая карточка полупрозрачна: берём итоговый фон с реального рендера.
    with Image.open(BytesIO(element.screenshot())) as image:
        background = max(image.convert("RGB").getcolors(image.width * image.height))[1]
    foreground = ImageColor.getrgb(element.evaluate("el => getComputedStyle(el).color"))

    def luminance(rgb):
        channels = [v / 255 for v in rgb]
        r, g, b = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
        return .2126 * r + .7152 * g + .0722 * b

    low, high = sorted((luminance(background), luminance(foreground)))
    return (high + .05) / (low + .05)


@pytest.mark.parametrize(("surface", "theme"), [
    ("fresh", "light"), ("classic", "dark"), ("mini", "light"), ("mini", "dark"),
])
def test_claude_manual_setup_from_menu(stand, monkeypatch, surface, theme):
    page, origin = open_shell(stand, monkeypatch, 320, theme, fresh=surface != "classic")
    configure_claude_only(monkeypatch)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
    if surface == "mini":
        telegram_init = _make_init_data(user={"id": 222, "first_name": "Тест"})
        palette = {"bg_color": "#ffffff", "text_color": "#17212b"} if theme == "light" else {
            "bg_color": "#17212b", "text_color": "#ffffff",
        }
        telegram = {"colorScheme": theme, "themeParams": palette}
        page.add_init_script(TG_STUB % json.dumps(telegram_init) +
                             "\nObject.assign(window.Telegram.WebApp, " + json.dumps(telegram) + ");")
        page.goto(origin + "/")
        assert page.locator("html").get_attribute("data-theme") == theme
        page.locator("#more-btn").click()
    else:
        page.goto(origin + "/app")
        page.get_by_role("tab", name="Ещё", exact=True).click()
    entry = page.get_by_role("button", name="Подключить AI-агента", exact=True)
    entry.wait_for()
    if surface != "mini":
        page.wait_for_load_state("networkidle")
    assert_model_entry_fits_at_double_font(entry)
    entry.click()

    panel = page.get_by_role("dialog", name="Подключение AI-агента") if surface == "mini" else page.locator("#panel")
    claude = panel.locator('details[data-client="claude"]')
    claude.get_by_text("Можно подключить", exact=True).click()
    panel.get_by_text(re.compile("При подключении уже отмечено чтение этих данных")).wait_for()
    panel.get_by_text(re.compile("Файлы разрешаешь отдельно")).wait_for()
    panel.get_by_text(re.compile("если её включили для сервиса")).wait_for()
    assert claude.locator("ol > li").count() == 3
    settings = claude.get_by_role("link", name="Открыть настройки Claude", exact=True)
    copy_settings = claude.get_by_role("button", name="Скопировать ссылку", exact=True)
    assert settings.get_attribute("href") == CLAUDE_SETTINGS_URL
    assert settings.evaluate("el => getComputedStyle(el).backgroundColor") != copy_settings.evaluate(
        "el => getComputedStyle(el).backgroundColor"
    )
    assert text_contrast(settings) >= 4.5
    assert "Automatic registration (DCR)" in claude.inner_text()
    assert "Use your own OAuth client" in claude.inner_text()
    assert "Client Secret оставь пустым" in claude.inner_text()
    assert claude.locator("code").all_text_contents() == [CLAUDE_SETTINGS_URL, origin + "/mcp", "claude"]
    assert panel.get_by_role("link", name="Открыть плагины ChatGPT").count() == 0

    panel.evaluate("""root => {
      const text = [...root.querySelectorAll('li, p, code, button, a')];
      const sizes = text.map(el => parseFloat(getComputedStyle(el).fontSize));
      text.forEach((el, index) => { el.style.fontSize = sizes[index] * 2 + 'px'; });
    }""")
    assert panel.evaluate("root => root.scrollWidth <= root.clientWidth + 1")
    settings.scroll_into_view_if_needed()
    assert settings.bounding_box()["height"] >= 44
    controls = claude.locator("li a, li button")
    assert controls.count() == 4
    assert controls.evaluate_all("""controls => controls.flatMap(control => {
      const text = control.firstChild;
      return [...text.textContent.matchAll(/[^ ]+/g)].filter(word => {
        const range = new Range();
        range.setStart(text, word.index);
        range.setEnd(text, word.index + word[0].length);
        return range.getClientRects().length !== 1;
      }).map(word => [text.textContent, word[0]]);
    })""") == []
    capture(page, f"claude-open-settings-320-{surface}-{theme}-200")
    page.context.route(CLAUDE_SETTINGS_URL.split("#")[0],
                       lambda route: route.fulfill(status=200, body="Claude settings fixture"))
    with page.context.expect_page() as opened:
        settings.click()
    popup = opened.value
    popup.wait_for_url(CLAUDE_SETTINGS_URL)
    assert popup.locator("body").inner_text() == "Claude settings fixture"
    popup.close()
    page.bring_to_front()
    for label, value, feedback in (
        ("Скопировать ссылку", CLAUDE_SETTINGS_URL, "Ссылка на настройки Claude скопирована."),
        ("Скопировать адрес", origin + "/mcp", "Адрес скопирован."),
        ("Скопировать Client ID", "claude", "Client ID скопирован."),
    ):
        claude.get_by_role("button", name=label, exact=True).click()
        status = claude.get_by_role("status").filter(has_text=feedback)
        status.wait_for()
        assert page.evaluate("navigator.clipboard.readText()") == value
        assert text_contrast(status) >= 4.5
    capture(page, f"claude-manual-320-{surface}-{theme}-200")


@pytest.mark.parametrize("ready", [False, True])
def test_claude_manual_setup_on_direct_url(stand, monkeypatch, ready):
    _, open_page, _, origin = stand
    configure_claude_only(monkeypatch, ready)
    page = open_page(320)
    page.goto(origin + "/my-ai/")
    claude = page.locator('[data-client="claude"]')
    if not ready:
        claude.get_by_text("Проверяем подключение", exact=True).wait_for()
        assert claude.locator("summary, a, button, code").count() == 0
        capture(page, "claude-default-320")
        return

    claude.get_by_text("Можно подключить", exact=True).click()
    page.evaluate("""() => {
      navigator.clipboard.writeText = async () => { throw new Error("clipboard blocked"); };
    }""")
    claude.get_by_role("button", name="Скопировать Client ID").click()
    claude.get_by_text("Не удалось скопировать. Выдели значение и скопируй вручную.", exact=True).wait_for()
    client_id = claude.get_by_text("claude", exact=True).and_(claude.locator("code"))
    assert client_id.evaluate("el => getComputedStyle(el).userSelect") == "text"
    assert client_id.evaluate("""el => {
      const range = new Range();
      range.selectNodeContents(el);
      getSelection().removeAllRanges();
      getSelection().addRange(range);
      return getSelection().toString();
    }""") == "claude"
    settings_step = claude.locator("ol > li").first
    settings_step.get_by_role("button", name="Скопировать ссылку", exact=True).click()
    settings_step.get_by_role("status").filter(has_text="Не удалось скопировать").wait_for()
    settings_url = settings_step.locator("code")
    assert settings_url.inner_text() == CLAUDE_SETTINGS_URL
    assert settings_url.evaluate("el => getComputedStyle(el).userSelect") == "text"
    capture(page, "claude-manual-copy-fallback-320")


@pytest.mark.parametrize(("state", "mini_app"), [("closed", False), ("not_ready", False), ("unknown", True)])
def test_model_entry_keeps_its_label_without_confirmed_readiness(stand, monkeypatch, state, mini_app):
    page, origin = open_shell(stand, monkeypatch, 320, "light")
    if state == "closed":
        monkeypatch.delenv("PERSONAL_AI_REVIEWERS")
    elif state == "not_ready":
        monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({"claude": {"manual": True}}))
    else:
        page.route("**/api/**/my-ai", lambda route: route.fulfill(status=503, json={}))
    if mini_app:
        telegram_init = _make_init_data(user={"id": 222, "first_name": "Тест"})
        page.add_init_script(TG_STUB % json.dumps(telegram_init))
        page.goto(origin + "/")
    else:
        page.goto(origin + "/app")

    if mini_app:
        page.locator("#more-btn").click()
    else:
        page.get_by_role("tab", name="Ещё", exact=True).click()
    page.get_by_role("button", name="Подключить AI-агента", exact=True).wait_for()
    assert page.get_by_role("button", name="ИИ-помощники", exact=True).count() == 0


@pytest.mark.parametrize("mini_app", [False, True])
def test_only_hidden_grant_opens_management_from_more(accounts_with_access, stand, monkeypatch, mini_app):
    page, origin = open_shell(stand, monkeypatch, 320, "light")
    if mini_app:
        telegram_init = _make_init_data(user={"id": 222, "first_name": "Тест"})
        page.add_init_script(TG_STUB % json.dumps(telegram_init))
        page.goto(origin + "/")
        menu = page.locator("#more-btn")
    else:
        page.goto(origin + "/app")
        menu = page.get_by_role("tab", name="Ещё", exact=True)

    menu.click()
    entry = page.get_by_role("button", name="Подключить AI-агента", exact=True)
    entry.click()
    issued = page.get_by_role("heading", name="Выданный доступ").locator("..")
    issued.locator('details[data-client="qwen"] > summary').click()
    capture(page, f"issued-access-{'mini-app' if mini_app else 'pwa'}")
    issued.get_by_role("button", name="Отозвать подключение").click()
    issued.wait_for(state="detached")
    if mini_app:
        page.get_by_role("button", name="Закрыть", exact=True).click()
    else:
        page.go_back()
    menu.click()
    page.get_by_role("button", name="Подключить AI-агента", exact=True).wait_for()


@pytest.fixture
async def limited_model_access(account):
    redirect = "https://oauth-client.test/fixture"
    for provider in ("claude", "qwen", "legacy-fixture"):
        code = await ai_connections.issue(222, provider, redirect, CHALLENGE, "study.read settings.write")
        await ai_connections.exchange(provider, code, redirect, CHALLENGE)


def test_ai_management_keeps_grants_for_nonpublic_models(limited_model_access, stand, monkeypatch):
    client, _, account, issuer = stand
    page, _ = open_shell(stand, monkeypatch, 375, "dark")
    page.goto(issuer + "/my-ai/")
    claude = page.locator('.my-ai-client[data-client="claude"]')
    claude.locator(":scope > summary").click()
    assert "Подключено" in claude.locator(":scope > summary").inner_text()
    section_heading = page.get_by_role("heading", name="Выданный доступ")
    section = section_heading.locator("..")
    assert set(section.locator("details").evaluate_all(
        "cards => cards.map(card => card.dataset.client)"
    )) == {"qwen", "legacy-fixture"}
    for card in (claude, section.locator('details[data-client="qwen"]')):
        assert card.locator("a, code").count() == 0
    old = section.locator('details[data-client="legacy-fixture"]')
    old.get_by_text("legacy-fixture", exact=True).click()
    old.get_by_text(re.compile("Выданные права")).wait_for()
    old.get_by_role("button", name="Отозвать подключение").click()
    old.wait_for(state="detached")
    overview = client.get("/api/v1/my-ai", headers={"Authorization": f"Bearer {account}"}).json()
    assert {grant["client"] for grant in overview["connections"]} == {"claude", "qwen"}
    page.locator("#panel > h1:focus").wait_for()
    claude.get_by_role("button", name="Отозвать подключение").click()
    claude.get_by_text("Проверяем подключение", exact=True).wait_for()
    assert claude.locator("button, a, code").count() == 0


def test_claude_manual_setup_keeps_existing_grant_manageable(limited_model_access, stand, monkeypatch):
    client, _, account, issuer = stand
    page, _ = open_shell(stand, monkeypatch, 320, "dark")
    configure_claude_only(monkeypatch)
    page.goto(issuer + "/app")
    page.get_by_role("tab", name="Ещё", exact=True).click()
    page.get_by_role("button", name="Подключить AI-агента", exact=True).click()
    claude = page.locator('details[data-client="claude"]')
    claude.get_by_text("Подключено", exact=True).click()
    assert claude.locator("a, code").count() == 0
    items = claude.get_by_role("listitem")
    assert set(items.all_text_contents()) == {"Расписание, дедлайны и баллы", "Изменение личных целей и напоминаний"}
    assert items.evaluate_all("""els => els.every((el, i) =>
        el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1 &&
        (!i || el.getBoundingClientRect().top >= els[i - 1].getBoundingClientRect().bottom))""")
    claude.get_by_role("button", name=re.compile("Отключить.*напоминани")).click()
    claude.get_by_role("listitem").filter(has_text="Изменение личных целей и напоминаний").wait_for(state="detached")
    claude.get_by_role("listitem").filter(has_text="Расписание, дедлайны и баллы").wait_for()
    grants = client.get("/api/v1/my-ai", headers={"Authorization": f"Bearer {account}"}).json()["connections"]
    assert next(grant for grant in grants if grant["client"] == "claude")["scopes"] == "study.read"
    claude.get_by_role("button", name="Отозвать подключение").click()
    claude.get_by_text("Можно подключить", exact=True).wait_for()
    claude.get_by_role("link", name="Открыть настройки Claude").wait_for()


@pytest.fixture
async def saved_chatgpt_access(db, account):
    await db.add_deadline("Учебный пример", "Проверить эскиз", "2099-03-15", None, 222)
    redirect = "https://oauth-client.test/fixture"
    code = await ai_connections.issue(222, "chatgpt", redirect, CHALLENGE, "study.read")
    return await ai_connections.exchange("chatgpt", code, redirect, CHALLENGE)


@pytest.mark.consent_real
def test_saved_read_access_survives_view_and_cancel(saved_chatgpt_access, stand, monkeypatch):
    client, _, account, issuer = stand
    page, _ = open_shell(stand, monkeypatch, 375, "dark")
    headers = {"Authorization": f"Bearer {account}"}

    def read_deadline():
        rows = call(client, saved_chatgpt_access, "find_deadlines", query="Проверить эскиз")
        assert len(rows) == 1 and rows[0]["due_date"] == "2099-03-15"
        assert client.get("/api/v1/my-ai", headers=headers).json()["connections"][0]["scopes"] == "study.read"

    read_deadline()
    page.goto(issuer + "/app")
    page.get_by_role("tab", name="Ещё", exact=True).click()
    page.get_by_role("button", name="Подключить AI-агента", exact=True).click()
    card = page.locator('details[data-client="chatgpt"] > summary')
    card.click()
    assert "Подключено" in card.inner_text()
    guide = page.get_by_text("Как подключить ещё раз", exact=True)
    copy = page.get_by_role("button", name="Скопировать адрес MCP")
    assert not copy.is_visible()
    capture(page, "oauth-existing-chatgpt-fixture")
    guide.click()
    assert copy.is_visible()
    page.get_by_text(re.compile("Повторное подключение заменит предыдущий доступ")).wait_for()
    open_consent(page, issuer, scopes=("study.read", "settings.write"), provider="chatgpt")
    consent_controls(page)[1].wait_for(state="visible")
    assert page.get_by_role("checkbox").count() == 2
    assert page.get_by_text(re.compile("читать файлы и сохранять копии|включена сдача")).count() == 0
    page.get_by_text(re.compile("Права можно отозвать в разделе «Подключение AI-агента»")).wait_for()
    page.get_by_text(re.compile("«Ещё» → «Подключить AI-агента», выбери ChatGPT")).wait_for()
    page.get_by_text(re.compile("Чтобы добавить права, повтори подключение из сервиса")).wait_for()
    page.get_by_text(re.compile("читает без вопросов и спрашивает перед изменениями")).wait_for()
    help_link = page.get_by_role("link", name="О разрешениях ChatGPT")
    assert help_link.get_attribute("href") == "https://help.openai.com/en/articles/20001495-managing-app-permissions-in-chatgpt"
    page.get_by_role("button", name="Отмена", exact=True).click()
    assert callback_query(page, issuer)["error"] == ["access_denied"]
    read_deadline()

def test_back_from_new_tab_returns_to_settings(stand):
    _, open_page, _, origin = stand
    source = open_page()
    source.goto(origin + "/my-ai/")
    with source.context.expect_page() as opened:
        source.evaluate("""() => {
          const link = document.createElement("a");
          link.href = "/my-ai/";
          link.target = "_blank";
          document.body.append(link);
          link.click();
        }""")
    page = opened.value
    page.get_by_role("button", name="Назад", exact=True).click()
    page.wait_for_url(origin + "/app?tab=more")
    assert source.url == origin + "/my-ai/"

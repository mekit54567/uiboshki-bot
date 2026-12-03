"""Browser + MCP submission pilot with an in-memory synthetic Moodle transport."""

import asyncio
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from email.parser import BytesParser
from email.policy import default
from io import BytesIO
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
import pytest
from docx import Document

from database import ai_connections
from database.sessions import create_session
from kapibara.core import config
from kapibara.features.sdo import accounts, grades, submit
from tests.test_my_ai_browser import CALLBACK_PATH, CHALLENGE, VERIFIER, account, capture, chromium, stand  # noqa: F401
from tests.test_personal_ai import call
from tests.test_sdo_submit import EDIT_PAGE

UID = 222  # Synthetic browser account from the stand fixture.
CMID = 4242
NAME = "pilot-answer.docx"
TITLE = "Синтетическое задание пилота"
MOODLE = "https://moodle.fixture.invalid"
COOKIE = "syntheticmoodlesessionfortest"
REPLACEMENT_COOKIE = "syntheticreplacementmoodlesession"
SHARED_COOKIE = "syntheticsharedmoodlesentinel"
DRAFT_LIST = "/repository/draftfiles_ajax.php"
SAVED_STATUS = "Отправлено для оценивания"
MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def run_async(fn, *args, **kwargs):
    # Playwright sync already runs an event loop in the test thread.
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(lambda: asyncio.run(fn(*args, **kwargs))).result()


class Moodle:
    def __init__(self):
        self.uploads = []
        self.saves = []
        self.saved = {}
        self.reads = []
        self.unexpected = []
        self.draft = {}
        self.draft_reads = []
        self.cookies = []
        self.mutations = []
        self.existing_text = False
        self.incomplete_draft = False
        self.edit = EDIT_PAGE.replace("https://online-edu.mirea.ru", MOODLE)

    def assignment(self):
        status = SAVED_STATUS if self.saves else "Нет ответа"
        css = "submissionstatussubmitted" if self.saves else ""
        links = "".join(
            f'<li><a href="{MOODLE}/pluginfile.php/190/assignsubmission_file/submission_files/1/{name}">{name}</a></li>'
            for name in self.saved
        )
        text_row = "<tr><th>Ответ в виде текста</th><td>Старый учебный текст</td></tr>" if self.existing_text else ""
        files_row = f"<tr><th>Файлы ответа</th><td><ul>{links}</ul></td></tr>" if links else ""
        return f"""
          <div id="region-main"><div role="main"><h2>{TITLE}</h2>
          <div class="submissionstatustable"><table>
          <tr><th>Состояние ответа на задание</th><td class="{css}">{status}</td></tr>
          <tr><th>Состояние оценивания</th><td>Не оценено</td></tr>
          {text_row}{files_row}</table></div>
          <a href="?id={CMID}&amp;action=editsubmission">Редактировать ответ</a>
          </div></div>"""

    async def request(self, request):
        path = request.url.path
        query = request.url.params
        method = request.method
        read_only_draft = method == "POST" and path == DRAFT_LIST and query.get("action") == "list"
        if method not in ("GET", "HEAD") and not read_only_draft:
            self.mutations.append((method, path))
        self.cookies.append(request.headers.get("cookie"))
        assert request.url.host == "moodle.fixture.invalid"
        assert self.cookies[-1] == f"MoodleSession={COOKIE}"
        if read_only_draft:
            fields = parse_qs((await request.aread()).decode())
            assert fields["itemid"] == ["555"] and fields["filepath"] == ["/"]
            assert fields["sesskey"] == ["SK123"] and fields["client_id"] == ["6511ab3c9d1e2"]
            payload = {
                "path": [{"path": "/"}], "tree": {"children": []},
                "filecount": len(self.draft), "filesize": sum(map(len, self.draft.values())),
            }
            self.draft_reads.append(tuple(self.draft))
            if not self.incomplete_draft:
                payload["list"] = [
                    {"filename": name, "filepath": "/", "size": len(content), "type": "file", "isref": False,
                     "url": f"{MOODLE}/draftfile.php/9001/user/draft/555/{name}"}
                    for name, content in self.draft.items()
                ]
            return httpx.Response(200, json=payload)
        if method == "GET" and path.startswith("/draftfile.php/9001/user/draft/555/"):
            return httpx.Response(200, content=self.draft[path.rsplit("/", 1)[-1]])
        if method == "GET" and path == "/mod/assign/view.php":
            assert query["id"] == str(CMID)
            if query.get("action") == "editsubmission":
                return httpx.Response(200, text=self.edit)
            assert not query.get("action")
            return httpx.Response(200, text=self.assignment())
        if method == "POST" and path == "/repository/repository_ajax.php" and query.get("action") == "upload":
            message = BytesParser(policy=default).parsebytes(
                b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + await request.aread()
            )
            fields = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
            assert fields["itemid"].get_payload(decode=True) == b"555"
            assert fields["sesskey"].get_payload(decode=True) == b"SK123"
            binary = fields["repo_upload_file"]
            content = binary.get_payload(decode=True)
            self.uploads.append((binary.get_filename(), content))
            self.draft[binary.get_filename()] = content
            return httpx.Response(200, json={"url": "fixture", "id": 555, "file": NAME})
        if method == "POST" and path == "/mod/assign/view.php":
            fields = parse_qs((await request.aread()).decode())
            assert fields["id"] == [str(CMID)] and fields["action"] == ["savesubmission"]
            assert fields["files_filemanager"] == ["555"]
            self.saves.append(fields)
            self.saved.update(self.draft)
            self.draft.clear()
            return httpx.Response(200, text=self.assignment())
        if method == "GET" and path.startswith("/pluginfile.php/190/assignsubmission_file/submission_files/1/"):
            filename = path.rsplit("/", 1)[-1]
            force = query.get("forcedownload")
            assert force in (None, "1")
            self.reads.append((filename, force))
            return httpx.Response(200, content=self.saved[filename], headers={"content-type": MIME})
        self.unexpected.append((method, request.url.path, dict(query)))
        raise AssertionError(f"Unexpected synthetic Moodle request: {method} {path}")


def assert_mobile_layout(page, selectors):
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth && innerWidth === 320")
    previous_bottom = 0
    for selector in selectors:
        item = page.locator(selector)
        item.scroll_into_view_if_needed()
        box = item.evaluate("""el => {
          const r = el.getBoundingClientRect();
          return {top: r.top + scrollY, bottom: r.bottom + scrollY, left: r.left, right: r.right};
        }""")
        assert box["top"] >= previous_bottom - 1 and 0 <= box["left"] < box["right"] <= 320
        previous_bottom = box["bottom"]


@pytest.mark.consent_real
@pytest.mark.parametrize(("scenario", "theme", "scale"), [
    ("success", "light", 1), ("success", "dark", 1), ("success", "light", 2), ("success", "dark", 2),
    *((scenario, "light", 1) for scenario in (
        "cancel", "wrong_assignment", "wrong_action", "nonempty_draft", "saved_text",
        "incomplete_draft", "lost_personal_session", "changed_personal_session",
    )),
])
def test_browser_approves_one_real_mcp_staged_file(
    db, stand, monkeypatch, scenario, theme, scale,  # noqa: F811 - imported pytest fixture
):
    from playwright.sync_api import expect

    client, new_page, browser_token, origin = stand
    callback = origin + CALLBACK_PATH
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({"chatgpt": {"redirects": [callback]}}))
    now = int(time.time())
    permit = {"user_id": UID, "cmid": CMID, "starts_at": now - 5, "expires_at": now + 300}
    monkeypatch.setenv("PERSONAL_AI_SUBMIT_PILOT", json.dumps(permit))
    run_async(db.save_sdo_session, UID, accounts.encrypt(COOKIE))
    monkeypatch.setattr(accounts, "SDO_SESSION_COOKIE", SHARED_COOKIE)
    monkeypatch.setattr(accounts, "is_starosta", lambda user_id: user_id == UID)

    moodle = Moodle()
    for module in (config, grades, submit):
        monkeypatch.setattr(module, "SDO_BASE_URL", MOODLE)
    original_client = httpx.AsyncClient

    def local_moodle(*args, **kwargs):
        return original_client(*args, **(kwargs | {"transport": httpx.MockTransport(moodle.request)}))

    monkeypatch.setattr(httpx, "AsyncClient", local_moodle)

    page = new_page(320, theme)
    params = {
        "client_id": "chatgpt", "redirect_uri": callback, "response_type": "code",
        "scope": "study.read files.read submit.write", "code_challenge_method": "S256",
        "code_challenge": CHALLENGE, "state": "synthetic-browser",
    }
    page.goto(origin + "/ai/authorize?" + urlencode(params))
    submit_right = page.locator('input[type="checkbox"][value="submit.write"]')
    expect(submit_right).to_be_visible()
    expect(submit_right).not_to_be_checked()
    expect(page.get_by_text(f"Только для задания №{CMID}.", exact=False)).to_be_visible()
    submit_right.check()
    page.locator('input[type="checkbox"][value="files.read"]').check()
    page.get_by_role("button", name="Привязать", exact=True).click()
    page.wait_for_url(callback + "?**")
    oauth_response = parse_qs(urlsplit(page.url).query)
    assert oauth_response["state"] == ["synthetic-browser"] and oauth_response["iss"] == [origin]

    exchange = client.post("/ai/token", data={
        "grant_type": "authorization_code", "client_id": "chatgpt", "redirect_uri": callback,
        "code": oauth_response["code"][0], "code_verifier": VERIFIER,
    })
    assert exchange.status_code == 200, exchange.text
    token = exchange.json()
    assert set(token["scope"].split()) == set(params["scope"].split())
    grant = run_async(ai_connections.grant, token=token["access_token"])
    assert grant["pilot_tag"] and grant["scope_chosen_at"]
    monkeypatch.setenv("PERSONAL_AI_SUBMIT_PILOT", json.dumps(dict(permit, grant_id=grant["id"])))

    doc = Document()
    doc.add_heading("Синтетический ответ пилота", level=1)
    doc.add_paragraph("Проверяем точное соответствие байтов.")
    buffer = BytesIO()
    doc.save(buffer)
    body = buffer.getvalue()
    sha = hashlib.sha256(body).hexdigest()
    prepared = call(client, token, "prepare_upload", cmid=CMID, name=NAME, operation_id=str(uuid4()))
    assert prepared["state"] == "awaiting_upload" and prepared["upload_url"].startswith(origin + "/ai/upload/")
    staged = client.put(urlsplit(prepared["upload_url"]).path, content=body)
    assert staged.status_code == 200, staged.text
    stage = staged.json()
    assert stage["state"] == "awaiting_confirmation" and stage["operation_id"] == prepared["upload_operation"]
    assert stage["confirmation_url"] == origin + "/my-ai/submission/#" + stage["operation_id"]
    assert not moodle.mutations

    approval = "/api/v1/my-ai/submission/" + stage["operation_id"]
    with page.expect_response(lambda response: response.url == origin + approval) as details:
        page.goto(stage["confirmation_url"])
    metadata = details.value.json()
    assert metadata["cmid"] == CMID and metadata["title"] == TITLE and metadata["name"] == NAME
    assert metadata["size"] == len(body) and metadata["sha256"] == sha and metadata["state"] == "awaiting_confirmation"
    assert isinstance(metadata["review_token"], str) and metadata["review_token"].strip()
    expect(page.get_by_text(TITLE, exact=True)).to_be_visible()
    expect(page.get_by_text(NAME, exact=True)).to_be_visible()
    heading = page.get_by_role("heading", level=1)
    expect(heading).to_have_text("Сдача работы")
    expect(page.locator("#details > dl dt")).to_have_text(["Аккаунт", "Задание", "Файл", "Размер"])
    expect(page.get_by_text(sha, exact=True)).to_be_hidden()
    expect(page.get_by_text(str(CMID), exact=True)).to_be_hidden()
    toggle = page.get_by_text("Технические детали", exact=True)
    shot = f"320-{theme}" + ("-200" if scale == 2 else "")
    if scenario == "success":
        expect(page.locator("html")).to_have_attribute("data-dark", "1" if theme == "dark" else "0")
        if scale == 2:
            body_size = page.locator("body").evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
            title_size = heading.evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
            page.locator("body").evaluate("(el, size) => el.style.fontSize = size + 'px'", body_size * 2)
            heading.evaluate("(el, size) => el.style.fontSize = size + 'px'", title_size * 2)
            assert heading.evaluate("el => parseFloat(getComputedStyle(el).fontSize)") == pytest.approx(title_size * 2)
            assert toggle.evaluate("el => parseFloat(getComputedStyle(el).fontSize)") == pytest.approx(body_size * 2)
        assert_mobile_layout(page, ["h1", "#details > dl", "summary", "#status", ".my-ai-review-deadline",
                                    "#actions button:first-of-type", "#actions .my-ai-primary", "#actions a"])
        capture(page, f"confirmation-{shot}")
    toggle.focus()
    toggle.press("Enter")
    expect(page.get_by_text(sha, exact=True)).to_be_visible()
    expect(page.get_by_text(str(CMID), exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    toggle.press("Space")
    expect(page.get_by_text(sha, exact=True)).to_be_hidden()
    with page.expect_download() as original:
        page.get_by_role("button", name="Скачать файл для проверки").click()
    assert original.value.suggested_filename == NAME and original.value.path().read_bytes() == body
    assert not moodle.mutations

    if scenario == "cancel":
        posts = []
        page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
        page.get_by_role("link", name="Отмена", exact=True).click()
        page.wait_for_url(origin + "/app")
        current = client.get(approval, headers={"Authorization": "Bearer " + browser_token})
        assert current.status_code == 200 and current.json()["state"] == "awaiting_confirmation"
        assert origin + approval + "/confirm" not in posts
        assert not moodle.mutations
        return

    if scenario == "success":
        other_device = run_async(create_session, UID, "Второй синтетический браузер")
        stale = client.post(
            approval + "/confirm",
            headers={"Authorization": "Bearer " + other_device, "Origin": origin},
            json={"sha256": sha, "review_token": metadata["review_token"]},
        )
        assert stale.status_code == 409
        assert not moodle.mutations

    draft_read_count = len(moodle.draft_reads)
    moodle_request_count = len(moodle.cookies)
    if scenario in ("wrong_assignment", "wrong_action"):
        original = moodle.edit
        if scenario == "wrong_assignment":
            moodle.edit = original.replace(f'name="id" type="hidden" value="{CMID}"',
                                           f'name="id" type="hidden" value="{CMID + 1}"')
        else:
            moodle.edit = original.replace('name="action" type="hidden" value="savesubmission"',
                                           'name="action" type="hidden" value="remove"')
        assert moodle.edit != original
    elif scenario == "nonempty_draft":
        moodle.draft["existing-synthetic.docx"] = b"A prior synthetic draft"
    elif scenario == "saved_text":
        moodle.existing_text = True
    elif scenario == "incomplete_draft":
        moodle.incomplete_draft = True
    elif scenario == "lost_personal_session":
        run_async(db.delete_sdo_session, UID)
    elif scenario == "changed_personal_session":
        run_async(db.save_sdo_session, UID, accounts.encrypt(REPLACEMENT_COOKIE))

    with page.expect_response(lambda response: response.url == origin + approval + "/confirm") as confirmed:
        page.get_by_role("button", name="Сдать этот файл", exact=True).click()
    assert confirmed.value.request.header_value("authorization") == "Bearer " + browser_token
    assert confirmed.value.request.header_value("origin") == origin
    assert confirmed.value.request.post_data_json == {"sha256": sha, "review_token": metadata["review_token"]}
    if scenario != "success":
        if scenario in ("lost_personal_session", "changed_personal_session"):
            assert confirmed.value.status in (403, 404, 409), confirmed.value.text()
            assert len(moodle.cookies) == moodle_request_count
        else:
            assert confirmed.value.status == 400, confirmed.value.text()
        expect(heading).not_to_have_text("Работа сдана")
        assert not moodle.mutations and not moodle.unexpected
        assert set(moodle.cookies) == {f"MoodleSession={COOKIE}"}
        if scenario in ("nonempty_draft", "incomplete_draft"):
            assert len(moodle.draft_reads) > draft_read_count, "the current draft must be checked before any write"
        return

    assert confirmed.value.ok
    expect(heading).to_have_text("Работа сдана")
    expect(heading).to_be_focused()
    expect(page).to_have_title("Работа сдана · Капибара")
    expect(page.get_by_role("status")).to_have_text("СДО подтвердила получение файла.")
    expect(page.get_by_text("Подтвердить до", exact=False)).to_have_count(0)
    expect(page.get_by_role("button", name="Сдать этот файл")).to_have_count(0)
    expect(page.get_by_role("link", name="Отмена")).to_have_count(0)
    assert_mobile_layout(page, ["h1", "#status", "#details > dl", "summary", "main > p:last-child a"])
    assert confirmed.value.json()["state"] == "submitted"
    capture(page, f"receipt-{shot}")
    page.reload()
    expect(heading).to_have_text("Работа сдана")
    expect(page.get_by_text("Подтвердить до", exact=False)).to_have_count(0)
    expect(page.locator("#actions > *")).to_have_count(0)
    assert moodle.uploads == [(NAME, body)] and len(moodle.saves) == 1

    assignment = call(client, token, "assignment", cmid=CMID)
    assert assignment["submitted"]
    assert [item["name"] for item in assignment["mine"]] == [NAME]
    url = assignment["mine"][0]["download_url"]
    assert url.startswith(origin + "/ai/download/")
    read_count = len(moodle.reads)
    saved = client.get(urlsplit(url).path)
    assert saved.status_code == 200 and saved.headers["content-type"] == MIME
    assert saved.content == body and moodle.reads[read_count:] == [(NAME, "1")]
    assert moodle.uploads == [(NAME, body)] and len(moodle.saves) == 1 and not moodle.unexpected
    assert moodle.draft_reads and moodle.draft_reads[0] == () and (NAME,) in moodle.draft_reads
    assert set(moodle.cookies) == {f"MoodleSession={COOKIE}"}

    headers = {"Authorization": "Bearer " + browser_token, "Origin": origin}
    confirmation = {"sha256": sha, "review_token": metadata["review_token"]}
    request_count = len(moodle.cookies)
    receipt = client.post(approval + "/confirm", headers=headers, json=confirmation)
    assert receipt.status_code == 200 and receipt.json()["state"] == "submitted"
    assert len(moodle.cookies) == request_count

    run_async(db.save_sdo_session, UID, accounts.encrypt(REPLACEMENT_COOKIE))
    assert client.get(approval, headers=headers).status_code == 404
    assert client.post(approval + "/confirm", headers=headers, json=confirmation).status_code == 404
    assert len(moodle.cookies) == request_count
    assert moodle.uploads == [(NAME, body)] and len(moodle.saves) == 1

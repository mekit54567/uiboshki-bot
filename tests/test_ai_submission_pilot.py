"""Integration boundaries for the opt-in ChatGPT submission pilot (synthetic only)."""

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from database import ai_connections as grants
from database.sessions import create_session
from kapibara.features.privacy import privacy
from kapibara.features.sdo import accounts
from tests.test_personal_ai import call, rpc
from webapp.routes import ai_connect, ai_tools
from webapp.server import app

ISSUER = "https://capybara.qa.invalid"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
OTHER_CALLBACK = "https://qwen.qa.invalid/callback"
REVIEWER, OTHER = 22005, 22006
CMID = 15015
NAME = "answer.docx"
BODY = b"Synthetic fixture bytes for the one-file pilot."
DIGEST = hashlib.sha256(BODY).hexdigest()
SCOPES = ["study.read", "files.read", "submit.write"]
PILOT = "PERSONAL_AI_SUBMIT_PILOT"
CONFIRMED_SUBMISSION = "PERSONAL_AI_CHATGPT_CONFIRM_SUBMISSION"
APPROVALS = "/api/v1/my-ai/submission"
WRITE_TOOLS = {"prepare_upload", "submit_bytes", "submit_file"}


class PilotHarness:
    def __init__(self, client, monkeypatch, sessions, writes):
        self.client = client
        self.monkeypatch = monkeypatch
        self.sessions = sessions
        self.writes = writes
        self.enrollment = {}
        self.review_tokens = {}

    def app_headers(self, uid=REVIEWER, origin=ISSUER):
        return {"Authorization": "Bearer " + self.sessions[uid], "Origin": origin, "X-App": "web"}

    def configure_providers(self, chatgpt_submit=False):
        self.monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({
            "chatgpt": {"redirects": [CALLBACK], "submit": chatgpt_submit},
            "qwen": {"redirects": [OTHER_CALLBACK], "submit": True},
        }))

    def authorize(self, uid=REVIEWER, provider="chatgpt", requested=SCOPES, chosen=None, with_tag=False, expected_status=200):
        verifier = "a" * 64
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        callback = CALLBACK if provider == "chatgpt" else OTHER_CALLBACK
        params = {
            "client_id": provider, "redirect_uri": callback, "response_type": "code",
            "code_challenge": challenge, "code_challenge_method": "S256",
            "scope": " ".join(requested), "state": "fixture",
        }
        redirect = self.client.get("/ai/authorize", params=params, follow_redirects=False)
        assert redirect.status_code == 307
        body = {"params": params, "scopes": requested if chosen is None else chosen}
        if with_tag:
            overview = self.client.get("/api/v1/my-ai", headers=self.app_headers(uid))
            assert overview.status_code == 200
            body["pilot_tag"] = overview.json()["submission_pilot"]["tag"]
        response = self.client.post("/api/v1/my-ai/consent", headers=self.app_headers(uid), json=body)
        assert response.status_code == expected_status
        if expected_status != 200:
            assert "redirect" not in response.json()
            return None
        location = urlsplit(response.json()["redirect"])
        assert location._replace(query="").geturl() == callback
        code = parse_qs(location.query)["code"][0]
        exchanged = self.client.post("/ai/token", data={
            "grant_type": "authorization_code", "client_id": provider, "redirect_uri": callback,
            "code": code, "code_verifier": verifier,
        })
        assert exchanged.status_code == 200
        return exchanged.json()

    def enrollment_config(self, **changes):
        now = int(time.time())
        self.enrollment = {"user_id": REVIEWER, "grant_id": None, "cmid": CMID,
                           "starts_at": now - 5, "expires_at": now + 300}
        self.enrollment.update(changes)
        self.monkeypatch.setenv(PILOT, json.dumps(self.enrollment))

    def enroll_chatgpt(self, *, chosen=None, with_tag=True):
        self.enrollment_config()
        return self.authorize(chosen=chosen, with_tag=with_tag)

    async def permit(self, token, **changes):
        grant = await grants.grant(token=token["access_token"])
        config = dict(self.enrollment, grant_id=grant["id"])
        config.update(changes)
        self.monkeypatch.setenv(PILOT, json.dumps(config))
        return config

    def list_writes(self, token):
        return {entry["name"] for entry in rpc(self.client, token, "tools/list", {}).json()["result"]["tools"]} & WRITE_TOOLS

    def prepare(self, token, **changes):
        args = {"cmid": CMID, "name": NAME, "operation_id": str(uuid4())}
        args.update(changes)
        return call(self.client, token, "prepare_upload", **args)

    def put(self, prepared, body=BODY):
        upload = urlsplit(prepared["upload_url"])
        assert f"{upload.scheme}://{upload.netloc}" == ISSUER and upload.path.startswith("/ai/upload/")
        return self.client.put(upload.path, content=body)

    def stage(self, token):
        prepared = self.prepare(token)
        result = self.put(prepared)
        assert result.status_code == 200
        assert result.json()["state"] == "awaiting_confirmation"
        url = urlsplit(result.json()["confirmation_url"])
        assert f"{url.scheme}://{url.netloc}" == ISSUER and url.path == "/my-ai/submission/"
        assert url.fragment == prepared["upload_operation"] and url.fragment != prepared["operation_id"]
        duplicate = self.put(prepared)
        assert duplicate.status_code == 200
        assert duplicate.json()["confirmation_url"] == result.json()["confirmation_url"]
        assert_http_denied(self.put(prepared, body=BODY + b"second version"))
        assert self.writes == []
        path = f"{APPROVALS}/{url.fragment}"
        review = self.client.get(path, headers=self.app_headers())
        assert review.status_code == 200
        self.review_tokens[path] = review.json()["review_token"]
        assert self.review_tokens[path]
        return path

    def confirm(self, path, *, uid=REVIEWER, origin=ISSUER, digest=DIGEST, headers=None, review_token=...):
        marker = self.review_tokens[path] if review_token is ... else review_token
        body = {"sha256": digest}
        if marker is not None:
            body["review_token"] = marker
        return self.client.post(path + "/confirm", headers=headers if headers is not None else self.app_headers(uid, origin),
                                json=body)


@pytest.fixture
async def pilot(db, monkeypatch):
    monkeypatch.setattr(ai_connect.deps, "WEBAPP_URL", ISSUER)
    monkeypatch.delenv(PILOT, raising=False)
    monkeypatch.delenv(CONFIRMED_SUBMISSION, raising=False)
    monkeypatch.delenv("PERSONAL_AI_LAUNCH_AT", raising=False)
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", f"{REVIEWER},{OTHER}")
    sessions = {}
    for uid in (REVIEWER, OTHER):
        await db.upsert_user(uid, "", f"Synthetic {uid}")
        await privacy.give(uid, "pd", "test")
        await db.save_sdo_session(uid, accounts.encrypt(f"synthetic-personal-{uid}"))
        sessions[uid] = await create_session(uid, "test browser")

    writes = []

    def no_network(*_args, **_kwargs):
        pytest.fail("Unexpected external HTTP transport in pilot test")

    async def downstream(body, user, *, before_write=None):
        if before_write is not None:
            assert await before_write() == f"synthetic-personal-{REVIEWER}"
        assert body.cmid == CMID and user["id"] == REVIEWER and user["via"] == "personal_ai"
        assert not body.replace and len(body.files) == 1
        attachment = body.files[0]
        assert attachment.name == NAME and base64.b64decode(attachment.data) == BODY
        writes.append(user["id"])
        return {"state": "submitted", "status": "Отправлено для оценивания"}

    async def task(cmid, cookie):
        assert cmid == CMID and cookie == f"synthetic-personal-{REVIEWER}"
        return {"title": "Синтетическое задание", "course": "Синтетический курс", "can_submit": True,
                "files": [], "mine": [], "submitted": False, "draft": False, "status": "Нет ответа"}

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(ai_tools.sdo, "api_sdo_submit", downstream)
    monkeypatch.setattr(ai_tools.sdo, "submit_checked", downstream)
    async def formats(cookie, cmid, name):
        assert cookie == f"synthetic-personal-{REVIEWER}" and cmid == CMID

    monkeypatch.setattr(ai_tools.ai_pilot.submit, "check_pilot_upload", formats)
    monkeypatch.setattr(ai_tools.ai_pilot, "task_summary", task)
    with TestClient(app, base_url=ISSUER) as client:
        harness = PilotHarness(client, monkeypatch, sessions, writes)
        harness.configure_providers()
        yield harness


def assert_http_denied(response):
    assert response.status_code in (400, 401, 403, 404, 409, 410, 422)


def assert_call_denied(pilot, token, tool, **arguments):
    response = rpc(pilot.client, token, "tools/call", {"name": tool, "arguments": arguments})
    if response.is_success:
        message = response.json()
        assert "error" in message or message["result"].get("isError") is True
    else:
        assert_http_denied(response)


def test_confirmed_submission_requires_new_opt_in_and_blocks_direct_writes(pilot):
    pilot.configure_providers(chatgpt_submit=True)
    legacy = pilot.authorize()
    old_upload = pilot.prepare(legacy)
    pilot.monkeypatch.setenv(CONFIRMED_SUBMISSION, "1")
    assert pilot.list_writes(legacy) == set()
    assert_http_denied(pilot.put(old_upload))

    read_only = pilot.authorize(requested=SCOPES[:-1])
    assert pilot.list_writes(read_only) == set()
    confirmed = pilot.authorize(requested=SCOPES[:-1], chosen=SCOPES)
    assert set(confirmed["scope"].split()) == set(SCOPES)
    assert pilot.list_writes(confirmed) == {"prepare_upload", "submit_file"}
    assert_call_denied(pilot, confirmed, "submit_bytes", cmid=CMID, operation_id=str(uuid4()),
                       files=[{"name": NAME, "data": base64.b64encode(BODY).decode()}])
    file = {"file_id": "file-test", "download_url": "https://files.oaiusercontent.com/file-test"}
    assert_call_denied(pilot, confirmed, "submit_file", cmid=CMID, name=NAME, file=file,
                       replace=True, operation_id=str(uuid4()))

    path = pilot.stage(confirmed)
    pilot.monkeypatch.delenv(CONFIRMED_SUBMISSION)
    assert pilot.list_writes(confirmed) == set()
    assert_http_denied(pilot.confirm(path))
    assert pilot.writes == []


def test_confirmed_chatgpt_can_prepare_another_assignment_after_finishing(pilot, monkeypatch):
    async def formats(cookie, cmid, name):
        assert cookie == f"synthetic-personal-{REVIEWER}" and cmid in (CMID, CMID + 1)

    monkeypatch.setattr(ai_tools.ai_pilot.submit, "check_pilot_upload", formats)
    pilot.monkeypatch.setenv(CONFIRMED_SUBMISSION, "1")
    token = pilot.authorize(requested=SCOPES[:-1], chosen=SCOPES)
    path = pilot.stage(token)
    next_assignment = pilot.prepare(token, cmid=CMID + 1)
    assert_http_denied(pilot.put(next_assignment))
    assert pilot.confirm(path).json()["state"] == "submitted"
    assert_http_denied(pilot.put(pilot.prepare(token)))
    second = pilot.put(next_assignment)
    assert second.status_code == 200 and second.json()["state"] == "awaiting_confirmation"
    assert call(pilot.client, token, "operation_status", operation_id=path.rsplit("/", 1)[-1])["state"] == "submitted"
    assert pilot.writes == [REVIEWER]


@pytest.mark.consent_real
async def test_pilot_offer_is_limited_to_prepare_and_current_target(pilot):
    token = pilot.enroll_chatgpt()
    assert pilot.list_writes(token) == set()
    await pilot.permit(token)
    # An accidental global provider flag must not reopen direct execution.
    pilot.configure_providers(chatgpt_submit=True)
    assert pilot.list_writes(token) == {"prepare_upload"}
    assert_call_denied(pilot, token, "prepare_upload", cmid=CMID + 1, name=NAME, operation_id=str(uuid4()))
    assert_call_denied(pilot, token, "prepare_upload", cmid=CMID, name=NAME, replace=True, operation_id=str(uuid4()))
    assert_call_denied(pilot, token, "submit_bytes", cmid=CMID, operation_id=str(uuid4()),
                       files=[{"name": NAME, "data": base64.b64encode(BODY).decode()}])
    assert_call_denied(pilot, token, "submit_file", cmid=CMID, name=NAME, operation_id=str(uuid4()),
                       file={"file_id": "synthetic", "download_url": "https://never-fetch.qa.invalid/answer.docx"})
    assert pilot.writes == []


@pytest.mark.consent_real
@pytest.mark.parametrize("invalid", ["user", "grant", "expired", "future", "too_long", "boolean", "string"])
async def test_invalid_permit_neither_advertises_nor_prepares(pilot, invalid):
    token = pilot.enroll_chatgpt()
    now = int(time.time())
    changes = {
        "user": {"user_id": OTHER}, "grant": {"grant_id": 999999},
        "expired": {"starts_at": now - 300, "expires_at": now - 1},
        "future": {"starts_at": now + 10, "expires_at": now + 200},
        "too_long": {"expires_at": now + 86401}, "boolean": {"user_id": True}, "string": {"cmid": str(CMID)},
    }
    await pilot.permit(token, **changes[invalid])
    assert pilot.list_writes(token) == set()
    assert_call_denied(pilot, token, "prepare_upload", cmid=CMID, name=NAME, operation_id=str(uuid4()))
    assert pilot.writes == []


@pytest.mark.consent_real
async def test_pilot_needs_explicit_scope_on_the_pinned_grant(pilot):
    token = pilot.enroll_chatgpt(chosen=["study.read", "files.read"])
    await pilot.permit(token)
    assert pilot.list_writes(token) == set()
    assert_call_denied(pilot, token, "prepare_upload", cmid=CMID, name=NAME, operation_id=str(uuid4()))
    assert pilot.writes == []


@pytest.mark.consent_real
def test_enrollment_rejects_write_consent_without_tag(pilot):
    pilot.enrollment_config()
    pilot.authorize(expected_status=403)
    overview = pilot.client.get("/api/v1/my-ai", headers=pilot.app_headers())
    assert overview.status_code == 200 and overview.json()["connections"] == []
    assert pilot.writes == []


@pytest.mark.consent_real
async def test_ordinary_chatgpt_grant_cannot_gain_pilot_after_it_is_pinned(pilot):
    token = pilot.authorize()
    pilot.enrollment_config()
    await pilot.permit(token)
    assert pilot.list_writes(token) == set()
    assert_call_denied(pilot, token, "prepare_upload", cmid=CMID, name=NAME, operation_id=str(uuid4()))
    assert pilot.writes == []


@pytest.mark.consent_real
async def test_pilot_rejects_consent_from_another_window(pilot):
    token = pilot.enroll_chatgpt()
    await pilot.permit(token, starts_at=pilot.enrollment["starts_at"] - 60, expires_at=pilot.enrollment["expires_at"] - 10)
    assert pilot.list_writes(token) == set()
    assert_call_denied(pilot, token, "prepare_upload", cmid=CMID, name=NAME, operation_id=str(uuid4()))
    assert pilot.writes == []


@pytest.mark.consent_real
async def test_pilot_confirmation_binds_browser_account_origin_and_digest(pilot):
    token = pilot.enroll_chatgpt()
    await pilot.permit(token)
    path = pilot.stage(token)
    for suffix in ("", "/file"):
        assert_http_denied(pilot.client.get(path + suffix, headers=pilot.app_headers(OTHER)))
        assert_http_denied(pilot.client.get(path + suffix, headers={"Authorization": "Bearer " + token["access_token"]}))
    info = pilot.client.get(path, headers=pilot.app_headers())
    assert info.status_code == 200
    assert info.json()["sha256"] == DIGEST
    preview = pilot.client.get(path + "/file", headers=pilot.app_headers())
    assert preview.status_code == 200 and preview.content == BODY
    assert "no-store" in preview.headers["cache-control"]
    assert_http_denied(pilot.confirm(path, uid=OTHER))
    assert_http_denied(pilot.confirm(path, origin="https://foreign.qa.invalid"))
    assert_http_denied(pilot.confirm(path, digest="0" * 64))
    assert pilot.writes == []

    confirmed = pilot.confirm(path)
    assert confirmed.status_code == 200 and confirmed.json()["state"] == "submitted"
    assert pilot.writes == [REVIEWER]
    again = pilot.confirm(path)
    if again.is_success:
        assert again.json()["state"] == "submitted"
    else:
        assert_http_denied(again)
    assert_http_denied(pilot.confirm(path, digest="0" * 64))
    assert pilot.writes == [REVIEWER]


@pytest.mark.consent_real
async def test_pilot_review_marker_binds_operation_and_browser_session(pilot):
    token = pilot.enroll_chatgpt()
    await pilot.permit(token)
    first = pilot.stage(token)
    old_marker = pilot.review_tokens[first]
    replacement = pilot.enroll_chatgpt()
    await pilot.permit(replacement)
    current = pilot.stage(replacement)
    assert current != first and pilot.review_tokens[current] != old_marker
    assert_http_denied(pilot.confirm(current, review_token=None))
    assert_http_denied(pilot.confirm(current, review_token=old_marker))
    new_session = await create_session(REVIEWER, "another browser")
    second_headers = {**pilot.app_headers(), "Authorization": "Bearer " + new_session}
    assert_http_denied(pilot.confirm(current, headers=second_headers))
    assert pilot.writes == []

    second_review = pilot.client.get(current, headers=second_headers)
    assert second_review.status_code == 200
    second_marker = second_review.json()["review_token"]
    assert second_marker != pilot.review_tokens[current]
    response = pilot.confirm(current, headers=second_headers, review_token=second_marker)
    assert response.status_code == 200 and response.json()["state"] == "submitted"
    assert pilot.writes == [REVIEWER]


@pytest.mark.consent_real
async def test_pilot_requires_live_scope_at_put(pilot):
    token = pilot.enroll_chatgpt()
    await pilot.permit(token)
    prepared = pilot.prepare(token)
    assert pilot.client.delete("/api/v1/my-ai/chatgpt?remove_scope=submit.write", headers=pilot.app_headers()).is_success
    assert_http_denied(pilot.put(prepared))
    assert pilot.writes == []


@pytest.mark.consent_real
@pytest.mark.parametrize("change", ["drop_permit", "revoke_scope", "revoke_grant", "regain_new_grant", "expires"])
async def test_pilot_requires_current_permit_and_grant_after_staging(pilot, change):
    token = pilot.enroll_chatgpt()
    await pilot.permit(token)
    path = pilot.stage(token)
    if change == "drop_permit":
        pilot.monkeypatch.delenv(PILOT)
        pilot.configure_providers(chatgpt_submit=True)
        assert pilot.list_writes(token) == set()
        assert_call_denied(pilot, token, "submit_bytes", cmid=CMID, operation_id=str(uuid4()),
                           files=[{"name": NAME, "data": base64.b64encode(BODY).decode()}])
    elif change == "revoke_scope":
        assert pilot.client.delete("/api/v1/my-ai/chatgpt?remove_scope=submit.write", headers=pilot.app_headers()).is_success
    elif change == "revoke_grant":
        assert pilot.client.delete("/api/v1/my-ai/chatgpt", headers=pilot.app_headers()).is_success
    elif change == "regain_new_grant":
        replacement = pilot.enroll_chatgpt()
        await pilot.permit(replacement)
    elif change == "expires":
        await pilot.permit(token, starts_at=int(time.time()) - 100, expires_at=int(time.time()) - 1)
    assert_http_denied(pilot.client.get(path + "/file", headers=pilot.app_headers()))
    assert_http_denied(pilot.confirm(path))
    assert pilot.writes == []


@pytest.mark.consent_real
@pytest.mark.parametrize("change", ["unlink", "relink_same_cookie", "expired", "unreadable", "changed_cookie"])
async def test_prepared_url_requires_original_personal_login(pilot, db, change):
    token = pilot.enroll_chatgpt()
    await pilot.permit(token)
    key = str(uuid4())
    prepared = pilot.prepare(token, operation_id=key)
    if change == "unlink":
        await db.delete_sdo_session(REVIEWER)
    elif change == "relink_same_cookie":
        await db.save_sdo_session(REVIEWER, accounts.encrypt(f"synthetic-personal-{REVIEWER}"))
    elif change == "expired":
        await db.set_sdo_status(REVIEWER, "expired")
    elif change == "changed_cookie":
        await db.update_sdo_cookie(REVIEWER, accounts.encrypt("another-synthetic-login"))
    else:
        await db.update_sdo_cookie(REVIEWER, "unreadable-test-value")
    assert_http_denied(pilot.put(prepared))
    assert_call_denied(pilot, token, "prepare_upload", cmid=CMID, name=NAME, operation_id=key)
    assert pilot.writes == []


@pytest.mark.consent_real
async def test_personal_cookie_rotation_preserves_only_the_same_session_at_confirmation(pilot, db):
    token = pilot.enroll_chatgpt()
    await pilot.permit(token)
    path = pilot.stage(token)
    await db.update_sdo_cookie(REVIEWER, accounts.encrypt(f"synthetic-personal-{REVIEWER}"))
    assert pilot.client.get(path, headers=pilot.app_headers()).is_success
    await db.update_sdo_cookie(REVIEWER, accounts.encrypt("another-synthetic-login"))
    assert_http_denied(pilot.client.get(path + "/file", headers=pilot.app_headers()))
    assert_http_denied(pilot.confirm(path))
    assert pilot.writes == []


@pytest.mark.consent_real
async def test_unbound_pilot_ticket_from_earlier_release_requires_new_preparation(pilot):
    token = pilot.enroll_chatgpt()
    await pilot.permit(token)
    grant = await grants.grant(token=token["access_token"])
    fields = ["pilot_upload", grant["id"], CMID, NAME, False, str(uuid4())]
    ticket = ai_tools.cipher().encrypt(json.dumps(fields).encode()).decode()
    assert pilot.client.put("/ai/upload/" + ticket, content=BODY).status_code == 410
    assert pilot.writes == []


@pytest.mark.consent_real
async def test_legacy_chatgpt_ticket_cannot_submit_in_pilot(pilot):
    pilot.configure_providers(chatgpt_submit=True)
    token = pilot.authorize()
    old = pilot.prepare(token)
    pilot.enrollment_config()
    assert_http_denied(pilot.put(old))
    new_token = pilot.authorize(with_tag=True)
    await pilot.permit(new_token)
    assert_http_denied(pilot.put(old))
    assert pilot.writes == []


@pytest.mark.consent_real
async def test_ordinary_provider_submission_unchanged_during_chatgpt_pilot(pilot):
    chatgpt = pilot.enroll_chatgpt()
    await pilot.permit(chatgpt)
    ordinary = pilot.authorize(provider="qwen")
    assert pilot.list_writes(ordinary) == WRITE_TOOLS
    reply = pilot.put(pilot.prepare(ordinary))
    assert reply.status_code == 200 and reply.json()["state"] == "submitted"
    assert pilot.writes == [REVIEWER]

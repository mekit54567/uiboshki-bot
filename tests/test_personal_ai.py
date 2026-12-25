"""OAuth → MCP → учебные данные / файлы / сдача → отзыв, на временной базе."""

import asyncio
import base64
import hashlib
import io
import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zipfile import ZipFile

import pytest
import xlsxwriter
from fastapi.responses import Response
from fastapi.testclient import TestClient

from database import ai_connections as store
from database.sessions import create_session
from kapibara.features.deadlines.names import pretty
from kapibara.features.privacy import privacy
from webapp.routes import ai_connect, ai_tools
from webapp.server import app

CALLBACK = "https://provider.example/oauth/done"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"


async def test_iphone_management_without_provider_configuration(db, monkeypatch):
    for name in ("PERSONAL_AI_CLIENTS", "PERSONAL_AI_LAUNCH_AT", "PERSONAL_AI_PROMO_END_AT", "PERSONAL_AI_REVIEWERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ai_connect.deps, "WEBAPP_URL", "https://www.uiboshki.ru/app?from=bot")
    await db.upsert_user(222, "student", "Студент")
    await privacy.give(222, "pd", "test")
    token = await create_session(222, "iPhone")
    with TestClient(app) as c:
        assert c.get("/api/v1/my-ai").status_code == 401
        r = c.get("/api/v1/my-ai", headers={"Authorization": "Bearer " + token, "X-App": "ios"})
        assert r.status_code == 200
        data = r.json()
        assert data["account"] == "Студент" and not data["eligible"]
        assert {p["id"] for p in data["clients"]} == set(ai_connect.NAMES)
        assert next(c for c in data["clients"] if c["id"] == "claude")["manual_ready"] is False
        assert data["connections"] == [] and data["history"] == []
        assert data["mcp_url"] == "https://www.uiboshki.ru/mcp"
        assert c.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == data["mcp_url"]


@pytest.mark.parametrize("override", [
    {"manual_ready": False}, {"manual_ready": "true"}, {"manual": "true"},
    {"redirects": []}, {"redirects": [CLAUDE_CALLBACK + "/"]},
    {"redirects": CLAUDE_CALLBACK}, {"secret": "fixture-only"},
])
def test_claude_guide_requires_opt_in_and_public_client(override):
    cfg = {"manual": True, "manual_ready": True, "redirects": [CLAUDE_CALLBACK]}
    assert not ai_connect._claude_manual_ready(cfg | override)


@pytest.mark.parametrize("method", [None, "none", "client_secret_basic", "client_secret_post"])
async def test_claude_manual_or_registered_client_keeps_read_access_until_revoked(db, monkeypatch, method):
    cfg = {"manual": True, "redirects": [CLAUDE_CALLBACK], "listing": "https://example.test/listing"}
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", "222")
    monkeypatch.setattr(ai_connect.deps, "WEBAPP_URL", "https://fixture.example/app")
    await db.upsert_user(222, "student", "Студент")
    await privacy.give(222, "pd", "test")
    await db.add_deadline("Учебный пример", "Практика", "2099-03-15", None, 222)
    headers = {"Authorization": "Bearer " + await create_session(222, "browser")}
    verifier = "a" * 64
    params = {
        "client_id": "claude", "redirect_uri": CLAUDE_CALLBACK, "response_type": "code",
        "scope": "study.read", "code_challenge_method": "S256",
        "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
    }
    with TestClient(app) as c:
        def overview():
            monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({"claude": cfg}))
            return c.get("/api/v1/my-ai", headers=headers).json()

        def guide(data):
            return next(client for client in data["clients"] if client["id"] == "claude")["manual_ready"]

        assert guide(overview()) is False
        cfg["manual_ready"] = True
        data = overview()
        assert guide(data) is True and data["mcp_url"] == "https://fixture.example/mcp"
        if method:
            reg = c.post("/ai/register", json={
                "client_name": "Claude", "redirect_uris": [CLAUDE_CALLBACK],
                "token_endpoint_auth_method": method, "grant_types": ["authorization_code", "refresh_token"],
            })
            assert reg.status_code == 201
            assert reg.json()["client_id"] == params["client_id"]
            assert reg.json()["token_endpoint_auth_method"] == "none"
            assert "client_secret" not in reg.json()
        assert c.get("/ai/authorize", params=params, follow_redirects=False).status_code == 307
        accepted = c.post("/api/v1/my-ai/consent", json={"params": params, "scopes": ["study.read"]}, headers=headers)
        dest = urlsplit(accepted.json()["redirect"])
        assert dest._replace(query="").geturl() == CLAUDE_CALLBACK
        tokens = c.post("/ai/token", data={
            "grant_type": "authorization_code", "client_id": "claude", "redirect_uri": CLAUDE_CALLBACK,
            "code": parse_qs(dest.query)["code"][0], "code_verifier": verifier,
        }).json()
        assert tokens["scope"] == "study.read"
        cfg["manual_ready"] = False
        data = overview()
        assert guide(data) is False and data["connections"][0]["client"] == "claude"
        assert call(c, tokens, "find_deadlines", query="Практика")[0]["due_date"] == "2099-03-15"
        assert c.delete("/api/v1/my-ai/claude", headers=headers).is_success
        assert rpc(c, tokens, "tools/call", {"name": "find_deadlines", "arguments": {}}).status_code == 401
        assert overview()["connections"] == []


@pytest.mark.parametrize("override,redirects,method", [
    ({}, [CLAUDE_CALLBACK + "/"], "client_secret_post"),
    ({}, [CLAUDE_CALLBACK, CALLBACK], "client_secret_basic"),
    ({"secret": "fixture-only"}, [CLAUDE_CALLBACK], "client_secret_basic"),
    ({"secret": "fixture-only"}, [CLAUDE_CALLBACK], "none"),
    ({}, [CLAUDE_CALLBACK], "private_key_jwt"),
])
def test_claude_dcr_never_adds_callbacks_or_exposes_confidential_clients(monkeypatch, override, redirects, method):
    cfg = {"redirects": [CLAUDE_CALLBACK]} | override
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({"claude": cfg}))
    with TestClient(app) as c:
        response = c.post("/ai/register", json={"redirect_uris": redirects, "token_endpoint_auth_method": method})
        assert response.status_code == 400
        assert "client_id" not in response.json() and "client_secret" not in response.json()


async def test_chatgpt_discovers_issuer_and_uses_registered_stable_callback(db, monkeypatch):
    issuer = "https://www.uiboshki.ru"
    callback = "https://chatgpt.com/connector_platform_oauth_redirect"
    monkeypatch.setattr(ai_connect.deps, "WEBAPP_URL", issuer)
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps({
        "chatgpt": {"redirects": [callback], "manual": True, "submit": False},
    }))
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", "222")
    await db.upsert_user(222, "student", "Студент")
    await privacy.give(222, "pd", "test")
    session = await create_session(222, "browser")
    headers = {"Authorization": "Bearer " + session}
    verifier = "a" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    with TestClient(app) as c:
        metadata = c.get("/.well-known/oauth-authorization-server").json()
        resource = c.get("/.well-known/oauth-protected-resource/mcp").json()
        assert resource["authorization_servers"] == [metadata["issuer"]] == [issuer]
        assert metadata["authorization_response_iss_parameter_supported"] is True
        rejected = c.post("/ai/register", json={"redirect_uris": [callback + "/unexpected"]})
        assert rejected.status_code == 400
        client = c.post("/ai/register", json={"redirect_uris": [callback], "token_endpoint_auth_method": "none"})
        assert client.status_code == 201
        assert client.json()["client_id"] == "chatgpt"
        params = {
            "client_id": client.json()["client_id"],
            "redirect_uri": callback,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": resource["resource"],
            "scope": "study.read",
            "state": "opaque+value",
        }
        bad = c.get("/ai/authorize", params=dict(params, redirect_uri=callback + "/unexpected"), follow_redirects=False)
        assert bad.status_code == 400 and "location" not in bad.headers
        bad_scope = c.get("/ai/authorize", params=dict(params, scope="unrecognized"), follow_redirects=False)
        assert bad_scope.is_redirect
        assert parse_qs(urlsplit(bad_scope.headers["location"]).query) == {
            "error": ["invalid_scope"], "state": ["opaque+value"], "iss": [issuer],
        }

        rejected_consent = c.post("/api/v1/my-ai/consent", json={"params": params, "scopes": []}, headers=headers)
        denied = urlsplit(rejected_consent.json()["redirect"])
        assert denied._replace(query="").geturl() == callback
        assert parse_qs(denied.query) == {"error": ["access_denied"], "state": ["opaque+value"], "iss": [issuer]}
        granted = c.post("/api/v1/my-ai/consent", json={"params": params, "scopes": ["study.read"]}, headers=headers)
        dest = urlsplit(granted.json()["redirect"])
        reply = parse_qs(dest.query)
        assert dest._replace(query="").geturl() == callback
        assert reply["iss"] == [issuer] and reply["state"] == ["opaque+value"]
        tokens = c.post("/ai/token", data={
            "grant_type": "authorization_code", "client_id": "chatgpt", "redirect_uri": callback,
            "code": reply["code"][0], "code_verifier": verifier, "resource": resource["resource"],
        })
        assert tokens.status_code == 200 and tokens.json()["scope"] == "study.read"


@pytest.fixture
async def linked(db, monkeypatch):
    cfg = {"qwen": {"redirects": [CALLBACK], "submit": True}}
    monkeypatch.setenv("PERSONAL_AI_CLIENTS", json.dumps(cfg))
    monkeypatch.setenv("PERSONAL_AI_REVIEWERS", "222")
    await db.upsert_user(222, "student", "Студент")
    await privacy.give(222, "pd", "test")
    session = await create_session(222, "test browser")
    h = {"Authorization": "Bearer " + session}
    verifier = "a" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {
        "client_id": "qwen",
        "redirect_uri": CALLBACK,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": " ".join(ai_connect.RIGHTS),
        "state": "return",
    }
    with TestClient(app) as c:
        assert c.get("/ai/authorize", params=dict(params, redirect_uri="https://other.example/")).status_code == 400
        assert c.get("/ai/authorize", params=params, follow_redirects=False).status_code == 307
        response = c.post("/api/v1/my-ai/consent", json={"params": params, "scopes": ai_connect.RIGHTS}, headers=h)
        dest = urlsplit(response.json()["redirect"])
        query = parse_qs(dest.query)
        assert query["state"] == ["return"] and dest.netloc == "provider.example"
        body = {"code": query["code"][0], "grant_type": "authorization_code", "client_id": "qwen", "redirect_uri": CALLBACK}
        assert c.post("/ai/token", data=dict(body, code_verifier="b" * 64)).status_code == 400
        body["code_verifier"] = verifier
        tokens = c.post("/ai/token", data=body).json()
        assert c.post("/ai/token", data=body).status_code == 400
        yield c, h, tokens


def rpc(c, tokens, method, params):
    return c.post(
        "/mcp",
        headers={"Authorization": "Bearer " + tokens["access_token"]},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )


def call(c, tokens, tool_name, **arguments):
    msg = rpc(c, tokens, "tools/call", {"name": tool_name, "arguments": arguments}).json()["result"]
    assert not msg.get("isError"), msg
    return json.loads(msg["content"][0]["text"])


@pytest.mark.parametrize(("query", "expected"), [
    pytest.param("Работа №4", {"synced", "raw"}, id="number-sign"),
    pytest.param("Работа 4", {"synced", "raw"}, id="plain"),
    pytest.param("Работа № 4", {"synced", "raw"}, id="space-after-sign"),
    pytest.param("Работа№4", {"synced", "raw"}, id="no-spaces"),
    pytest.param("  рАбОтА\t№\u202f4  ", {"synced", "raw"}, id="unicode-whitespace"),
    pytest.param("4", {"synced", "raw"}, id="whole-number"),
    pytest.param("№4", {"synced", "raw"}, id="number-only-with-sign"),
    pytest.param("Работа № 9", {"compact"}, id="synced-without-space"),
    pytest.param("Работа №40", {"forty"}, id="forty"),
    pytest.param("Работа 14", {"fourteen"}, id="fourteen"),
    pytest.param("Работа № 4 (03.12/04.12)", {"synced"}, id="dated-title"),
    pytest.param("03.12/04.12", {"synced"}, id="date-in-title"),
    pytest.param("03x12/04x12", set(), id="literal-punctuation"),
    pytest.param("РАБОТ", {"synced", "raw", "compact", "forty", "fourteen"}, id="text-fragment"),
    pytest.param("ЁМКОСТ", {"raw"}, id="cyrillic-description"),
    pytest.param("2099-09-25", {"forty"}, id="due-date"),
    pytest.param("", {"synced", "raw", "compact", "forty", "fourteen"}, id="empty"),
])
async def test_find_deadlines_number_search(linked, db, query, expected):
    client, _, tokens = linked
    title = pretty("Работа №4 (03.12/04.12)", "")
    assert title == "Работа 4 (03.12/04.12)"
    cards = {
        "synced": (title, "Таблица", "2099-09-21"),
        "raw": ("Работа№\u00a04", "Ёмкость", "2099-09-22"),
        "compact": (pretty("Работа№9", ""), "Без пробела", "2099-09-23"),
        "forty": ("Работа 40", "График", "2099-09-25"),
        "fourteen": ("Работа № 14", "Доклад", "2099-09-26"),
    }
    for key, (subject, description, due_date) in cards.items():
        await db.add_deadline(subject, description, due_date, None, 222,
                              external_id=f"sdo:{key}" if key in {"synced", "compact"} else None)
    await db.add_deadline(title, "Чужой личный дедлайн", "2099-09-21", None, 333, personal=True)
    results = call(client, tokens, "find_deadlines", query=query)
    assert sorted(row["subject"] for row in results) == sorted(cards[key][0] for key in expected)


async def test_telegram_attachment_uses_own_course_and_revocable_links(linked, db, monkeypatch):
    c, h, tokens = linked
    fid = await db.add_file("Лекция 3", "Статистика", "telegram-id", "lecture.pdf", 222)
    other = await db.add_file("Закрытая лекция", "Статистика", "different", "private.pdf", 333, group_id=876)
    await db.save_file_text(fid, "Для расчёта дисперсии используем формулу из лекции.")
    assert rpc(c, tokens, "initialize", {"protocolVersion": "2025-06-18"}).json()["result"]["protocolVersion"] == "2025-06-18"
    sources = call(c, tokens, "course_materials", subject="Статистика")
    assert [s["id"] for s in sources] == [fid]
    assert "дисперсии" in call(c, tokens, "lecture_text", file_id=fid)["text"]
    assert rpc(c, tokens, "tools/call", {"name": "lecture_text", "arguments": {"file_id": other}}).json()["result"]["isError"]

    async def pdf(file_id, *args, viewer=0):
        assert viewer == 0
        assert file_id == fid
        return Response(b"%PDF-lecture")

    monkeypatch.setattr(ai_tools.files, "download_file", pdf)
    path = urlsplit(sources[0]["download_url"]).path
    assert c.get(path).content == b"%PDF-lecture"
    assert c.delete("/api/v1/my-ai/qwen?remove_scope=files.read", headers=h).is_success
    assert c.get(path).status_code == 403
    assert c.delete("/api/v1/my-ai/qwen", headers=h).is_success
    assert rpc(c, tokens, "tools/list", {}).status_code == 401


def workbook(value):
    out = io.BytesIO()
    with xlsxwriter.Workbook(out, {"in_memory": True}) as book:
        book.add_worksheet().write_number("A1", value)
    return out.getvalue()


async def test_assignment_download_and_sandbox_upload_is_idempotent(linked, db, monkeypatch):
    c, h, tokens = linked
    await db.save_sdo_session(222, "fixture")

    async def assignment(cmid, request, module, user):
        assert cmid == 15 and user["id"] == 222
        return {"files": [{"name": "task.xlsx", "dl": "https://app.example/sdl/fixture/task.xlsx"}], "mine": []}

    async def source(ticket, name):
        assert ticket == "fixture"
        return Response(workbook(15))

    submissions = []

    async def submit(body, user):
        assert user["via"] == "personal_ai" and body.cmid == 15
        submissions.append(base64.b64decode(body.files[0].data))
        return {"state": "submitted"}

    monkeypatch.setattr(ai_tools.sdo, "api_sdo_task", assignment)
    monkeypatch.setattr(ai_tools.sdo, "sdo_download", source)
    monkeypatch.setattr(ai_tools.sdo, "api_sdo_submit", submit)
    task = call(c, tokens, "assignment", cmid=15)
    raw = c.get(urlsplit(task["files"][0]["download_url"]).path).content
    assert b"<v>15</v>" in ZipFile(io.BytesIO(raw)).read("xl/worksheets/sheet1.xml")
    action = call(c, tokens, "prepare_upload", cmid=15, name="result.xlsx", operation_id=str(uuid4()))
    url = urlsplit(action["upload_url"]).path
    changed = workbook(42)
    for _ in range(2):
        assert c.put(url, content=changed).json()["state"] == "submitted"
    assert submissions == [changed]
    assert c.put(url, content=workbook(43)).status_code == 409
    assert call(c, tokens, "operation_status", operation_id=action["upload_operation"])["state"] == "submitted"
    c.delete("/api/v1/my-ai/qwen?remove_scope=submit.write", headers=h)
    assert c.put(url, content=changed).status_code == 403


async def test_refresh_rotates_and_promo_ends_for_existing_grant(linked, monkeypatch):
    c, _, tokens = linked
    p = {"client_id": "qwen", "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
    renewed = c.post("/ai/token", data=p).json()
    assert c.post("/ai/token", data=p).status_code == 400
    assert rpc(c, tokens, "tools/list", {}).status_code == 401
    monkeypatch.delenv("PERSONAL_AI_REVIEWERS")
    monkeypatch.setenv("PERSONAL_AI_LAUNCH_AT", str(int(time.time()) - 86400))
    assert rpc(c, renewed, "tools/list", {}).is_success
    monkeypatch.setenv("PERSONAL_AI_LAUNCH_AT", str(int(time.time()) - 31 * 86400))
    assert rpc(c, renewed, "tools/list", {}).status_code == 403

    async def plus(uid):
        return uid == 222

    monkeypatch.setattr(ai_connect, "has_plus", plus)
    assert rpc(c, renewed, "tools/list", {}).is_success


async def test_public_promo_opens_second_account_until_exact_cutoff(linked, db, monkeypatch):
    c, _, first_token = linked
    await db.upsert_user(333, "second", "Второй студент")
    await privacy.give(333, "pd", "test")
    headers = {"Authorization": "Bearer " + await create_session(333, "test browser")}
    end = 1801429200  # 1 февраля 2027, 00:00 МСК.
    clock = SimpleNamespace(now=end - 1)
    monkeypatch.setattr(ai_connect, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.delenv("PERSONAL_AI_LAUNCH_AT", raising=False)
    monkeypatch.delenv("PERSONAL_AI_PROMO_END_AT", raising=False)

    def overview():
        return c.get("/api/v1/my-ai", headers=headers).json()

    assert overview()["eligible"] is False
    monkeypatch.setenv("PERSONAL_AI_PROMO_END_AT", str(end))
    assert overview()["eligible"] is True and overview()["promo_end"] == end
    assert rpc(c, first_token, "tools/list", {}).is_success

    clock.now = end
    assert overview()["eligible"] is False
    assert rpc(c, first_token, "tools/list", {}).is_success

    async def plus(uid):
        return uid == 333

    monkeypatch.setattr(ai_connect, "has_plus", plus)
    assert overview()["eligible"] is True


async def test_parallel_retries_claim_one_write(db):
    claims = await asyncio.gather(*(store.reserve(222, "kimi", "same", "test", "digest") for _ in range(5)))
    assert sum(created for created, _ in claims) == 1

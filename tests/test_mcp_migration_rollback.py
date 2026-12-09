"""Replay the exact pre-#425 source, candidate, and rollback bridge offline."""

import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
LEGACY = "038bb59b0bf312e05439ceb72bc3c3afc345a7e4"
PATCH = ROOT / "tests" / "fixtures" / "mcp_rollback_bridge.patch"
CALLBACK = "https://provider.test/oauth/done"
VERIFIER = "q" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
USERS = {"old": 222, "candidate": 333, "bridge": 444}
PROVIDERS = {"old": "chatgpt", "candidate": "claude", "bridge": "chatgpt"}


def test_mcp_source_rollback_preserves_migrated_data(tmp_path):
    if sys.platform == "win32":
        # Windows checkouts need not carry the full pre-#425 history.
        # Release CI and the target server use Linux.
        import pytest

        pytest.skip("replay uses a full-history Linux checkout")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    with subprocess.Popen(["git", "archive", LEGACY], cwd=ROOT, stdout=subprocess.PIPE) as archive:
        with tarfile.open(fileobj=archive.stdout, mode="r|") as tree:
            tree.extractall(legacy, filter="data")
        assert archive.wait(timeout=30) == 0
    env = {
        "PATH": os.defpath,
        "HOME": str(tmp_path),
        "DATABASE_PATH": str(tmp_path / "rollback-test.sqlite3"),
        "BOT_TOKEN": "123456:TEST-TOKEN-NOT-REAL-AAAAAAAAAAAAAAAAAAA",
        "STAROSTA_ID": "111",
        "GROUP_CHAT_ID": "0",
        "WEBAPP_URL": "https://capybara.test/app",
        "PERSONAL_AI_REVIEWERS": ",".join(map(str, USERS.values())),
        "PERSONAL_AI_CLIENTS": json.dumps({p: {"redirects": [CALLBACK], "submit": False} for p in set(
            PROVIDERS.values(),
        )}),
    }

    def run(root, phase):
        subprocess.run(
            [sys.executable, "-IB", str(Path(__file__).resolve()), phase, str(tmp_path / "state.json")],
            cwd=root, env=env, timeout=60, check=True,
        )

    run(legacy, "old")
    run(ROOT, "candidate")
    run(legacy, "negative")
    subprocess.run(["git", "apply", "--check", str(PATCH)], cwd=legacy, check=True)
    subprocess.run(["git", "apply", str(PATCH)], cwd=legacy, check=True)
    # Pin the tested source patch to the published rollback bridge.
    patched = (legacy / "database" / "ai_connections.py").read_bytes()
    git_blob = f"blob {len(patched)}\0".encode() + patched
    assert hashlib.sha1(git_blob, usedforsecurity=False).hexdigest() == "0fb9a0975841ac955affefaaa26c6a8c42de2d48"
    run(legacy, "bridge")
    run(ROOT, "resume")


def call(http, tokens, name):
    return http.post(
        "/mcp", headers={"Authorization": "Bearer " + tokens["access_token"]},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": name, "arguments": {"query": "Rollback"},
        }},
    )


def read_deadline(http, phase, tokens):
    response = call(http, tokens, "find_deadlines")
    assert response.status_code == 200
    result = response.json()["result"]
    assert not result.get("isError")
    assert any("Rollback " + phase in json.dumps(row, ensure_ascii=False)
               for row in json.loads(result["content"][0]["text"]))


def consent(http, session, provider):
    params = {
        "client_id": provider, "redirect_uri": CALLBACK, "response_type": "code",
        "scope": "study.read", "code_challenge_method": "S256", "code_challenge": CHALLENGE,
    }
    response = http.post("/api/v1/my-ai/consent", json={"params": params, "scopes": ["study.read"]},
                         headers={"Authorization": "Bearer " + session})
    assert response.status_code == 200
    redirect = urlsplit(response.json()["redirect"])
    assert redirect._replace(query="").geturl() == CALLBACK
    tokens = http.post("/ai/token", data={
        "grant_type": "authorization_code", "client_id": provider, "redirect_uri": CALLBACK,
        "code": parse_qs(redirect.query)["code"][0], "code_verifier": VERIFIER,
    })
    assert tokens.status_code == 200 and tokens.json()["scope"] == "study.read"
    return tokens.json()


def schema(db_path):
    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        return {
            table: [row[1] for row in db.execute(f"PRAGMA table_info({table})")] for table in (
                "ai_codes", "ai_operations", "ai_submission_pilot",
            )
        }


async def replay(phase, state_file):
    # The worktree selected by the parent process, never the PYTHONPATH of the candidate.
    sys.path.insert(0, str(Path.cwd()))
    import database
    from database import ai_connections as store
    from database.sessions import create_session
    from fastapi.testclient import TestClient
    from kapibara.features.privacy import privacy
    from webapp.server import app

    await database.init_db()
    columns = schema(database.DATABASE_PATH)
    if phase == "old":
        assert len(columns["ai_codes"]) == 7 and len(columns["ai_operations"]) == 9
        assert columns["ai_submission_pilot"] == []
    else:
        assert columns["ai_codes"][-2:] == ["scope_chosen_at", "pilot_tag"]
        assert columns["ai_operations"][-1] == "pilot_grant_id"
        assert "moodle_binding" in columns["ai_submission_pilot"]

    if phase == "negative":
        # Old application code on migrated data demonstrably cannot issue a code or
        # reserve an operation. Neither is a network action or a Moodle write.
        for table, action in (
            ("ai_codes", lambda: store.issue(444, "chatgpt", CALLBACK, CHALLENGE, "study.read")),
            ("ai_operations", lambda: store.reserve(444, "chatgpt", "negative", "fixture", "digest")),
        ):
            try:
                await action()
            except sqlite3.OperationalError as error:
                assert table in str(error) and "columns" in str(error)
            else:
                raise AssertionError(f"unpatched {table} statement unexpectedly compatible")
        return

    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    with TestClient(app) as http:
        for earlier, tokens in state.items():
            read_deadline(http, earlier, tokens)
            operation = await store.operation_status(USERS[earlier], PROVIDERS[earlier], "op-" + earlier)
            assert operation["state"] == "done"
        if phase != "resume":
            user, provider = USERS[phase], PROVIDERS[phase]
            await database.upsert_user(user, "rollback_fixture", "Rollback fixture")
            await privacy.give(user, "pd", "rollback fixture")
            await database.add_deadline("Rollback " + phase, "Fixture only", "2099-03-15", None, user)
            session = await create_session(user, "rollback fixture")
            state[phase] = consent(http, session, provider)
            read_deadline(http, phase, state[phase])
            created, _ = await store.reserve(user, provider, "op-" + phase, "fixture", phase)
            assert created
            await store.finish(user, provider, "op-" + phase, "done", json.dumps({"fixture": phase}))
            state_file.write_text(json.dumps(state), encoding="utf-8")
        else:
            assert set(state) == set(USERS)
            session = await create_session(USERS["candidate"], "rollback fixture")
            assert http.delete(
                "/api/v1/my-ai/claude", headers={"Authorization": "Bearer " + session},
            ).is_success
            assert call(http, state["candidate"], "find_deadlines").status_code == 401
            read_deadline(http, "old", state["old"])


if __name__ == "__main__":
    asyncio.run(replay(sys.argv[1], Path(sys.argv[2])))

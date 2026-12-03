"""Временная SQLite и конкурирующие заявки пилотной сдачи без сети."""

import asyncio
import time

import aiosqlite

from database import ai_connections as oauth
from database import ai_submission_pilot as pilot
from database import privacy
from database._conn import connect

UID = 222
CLIENT = "qwen"
CALLBACK = "https://example.test/return"
TAG = "test-target"
SHA = "a" * 64
DATA = b"test ciphertext"


async def _grant(*, chosen=True):
    code = await oauth.issue(
        UID, CLIENT, CALLBACK, "challenge", "study.read submit.write",
        scope_chosen_at=100.125 if chosen else None, pilot_tag=TAG if chosen else None,
    )
    tokens = await oauth.exchange(CLIENT, code, CALLBACK, "challenge")
    return tokens, await oauth.grant(token=tokens["access_token"])


async def _stage(grant, operation="one", *, sha=SHA, data=DATA):
    return await pilot.stage(grant, 123, operation, "sample.txt", data, int(time.time()) + 300, size=20, sha256=sha)


async def test_migration_keeps_unmarked_oauth_codes_and_grants(tmp_path):
    async with aiosqlite.connect(tmp_path / "old.db") as conn:
        await conn.executescript("""
            CREATE TABLE ai_codes(hash TEXT PRIMARY KEY);
            INSERT INTO ai_codes VALUES ('untouched');
            CREATE TABLE ai_connections(id INTEGER PRIMARY KEY);
            INSERT INTO ai_connections VALUES (7);
            CREATE TABLE ai_operations(operation TEXT PRIMARY KEY);
            INSERT INTO ai_operations VALUES ('historical');
        """)
        await oauth.migrate(conn)
        await oauth.migrate(conn)
        for table, expected in (("ai_codes", "untouched"), ("ai_connections", 7)):
            row = await (await conn.execute(f"SELECT * FROM {table}")).fetchone()
            assert row == (expected, None, None)
        assert await (await conn.execute("SELECT * FROM ai_operations")).fetchone() == ("historical", None)


async def test_pilot_requires_new_marked_consent_and_preserves_it_on_refresh(db):
    _, old = await _grant(chosen=False)
    assert old["scope_chosen_at"] is None and old["pilot_tag"] is None
    assert await _stage(old) is None
    tokens, grant = await _grant()
    assert grant["scope_chosen_at"] == 100.125 and grant["pilot_tag"] == TAG
    renewed = await oauth.exchange(CLIENT, tokens["refresh_token"], "", "", refresh=True)
    refreshed = await oauth.grant(token=renewed["access_token"])
    assert refreshed["id"] == grant["id"]
    assert refreshed["scope_chosen_at"] == grant["scope_chosen_at"]
    assert refreshed["pilot_tag"] == TAG


async def test_atomic_claim_uses_shared_journal_and_drops_staged_bytes(db):
    _, grant = await _grant()
    staged = await _stage(grant)
    assert staged["state"] == "awaiting_confirmation" and "data" not in staged
    assert await _stage(grant, data=b"randomized ciphertext on retry") == staged
    assert await _stage(grant, sha="b" * 64) is None
    assert await _stage(grant, "different") is None
    assert await pilot.get(UID + 1, "one", with_data=True) is None
    assert (await pilot.get(UID, "one", with_data=True))["data"] == DATA
    assert not await pilot.claim(UID, grant["id"], 123, "one", "wrong")

    results = await asyncio.gather(*(
        pilot.claim(UID, grant["id"], 123, "one", SHA) for _ in range(8)
    ))
    assert results.count(True) == 1
    assert (await pilot.get(UID, "one", with_data=True))["data"] is None
    assert (await _stage(grant))["state"] == "pending"
    assert await oauth.reserve(UID, "claude", "race", "submit_file", "fingerprint", 123) == (False, None)
    await oauth.finish(UID, CLIENT, "one", "unknown", '{"state":"unknown"}')
    assert (await pilot.get(UID, "one"))["state"] == "unknown"
    assert (await oauth.operation_status(UID, CLIENT, "one"))["state"] == "unknown"
    _, replacement = await _grant()
    assert await pilot.get(UID, "one") is None
    assert await _stage(replacement, "different") is None
    assert await oauth.reserve(UID, "claude", "again", "submit_file", "fingerprint", 123) == (False, None)


async def test_expiry_and_revocation_remove_slots_without_allowing_replay(db):
    _, grant = await _grant()
    assert await _stage(grant)
    await oauth.restrict(UID, CLIENT, "study.read")
    assert await pilot.get(UID, "one")
    await oauth.restrict(UID, CLIENT, "submit.write")
    assert await pilot.get(UID, "one", with_data=True) is None
    assert not await pilot.claim(UID, grant["id"], 123, "one", SHA)
    assert await _stage(grant) is None

    _, grant = await _grant()
    assert await _stage(grant)
    assert await pilot.claim(UID, grant["id"], 123, "one", SHA)
    await oauth.finish(UID, CLIENT, "one", "rejected", '{"state":"rejected"}')
    async with connect() as conn:
        await conn.execute("UPDATE ai_submission_pilot SET expires=0")
        await conn.commit()
    assert await pilot.get(UID, "one") is None
    await pilot.cleanup()
    assert await _stage(grant, "different") is None
    async with connect() as conn:
        assert await (await conn.execute("SELECT COUNT(*) FROM ai_submission_pilot")).fetchone() == (0,)

    _, grant = await _grant()
    assert await _stage(grant, "different")
    await privacy.request_erase(UID, "2050-01-01")
    assert await pilot.get(UID, "different", with_data=True) is None
    assert await oauth.grant(grant_id=grant["id"]) is None
    assert await oauth.operation_status(UID, CLIENT, "one") is None


async def test_generic_submit_and_pilot_race_for_one_assignment(db):
    _, grant = await _grant()
    assert await _stage(grant)
    pilot_won, (generic_won, _) = await asyncio.gather(
        pilot.claim(UID, grant["id"], 123, "one", SHA),
        oauth.reserve(UID, "claude", "race", "submit_file", "fingerprint", 123),
    )
    assert pilot_won != generic_won
    if generic_won:
        await oauth.finish(UID, "claude", "race", "unknown", '{"state":"unknown"}')
        assert not await pilot.claim(UID, grant["id"], 123, "one", SHA)


async def test_cleanup_marks_crashed_claim_unknown_without_returning_bytes(db):
    _, grant = await _grant()
    assert await _stage(grant)
    assert await pilot.claim(UID, grant["id"], 123, "one", SHA)
    async with connect() as conn:
        await conn.execute("UPDATE ai_operations SET created=0 WHERE user_id=?", (UID,))
        await conn.commit()
    await pilot.cleanup()
    assert (await pilot.get(UID, "one"))["state"] == "unknown"
    assert (await oauth.operation_status(UID, CLIENT, "one"))["state"] == "unknown"
    assert (await pilot.get(UID, "one", with_data=True))["data"] is None
    assert not await pilot.claim(UID, grant["id"], 123, "one", SHA)

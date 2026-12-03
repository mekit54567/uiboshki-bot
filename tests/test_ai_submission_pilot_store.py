"""Временная SQLite и конкурирующие заявки пилотной сдачи без сети."""

import asyncio
import time

import aiosqlite

from database import ai_connections as oauth
from database import ai_submission_pilot as pilot
from database import privacy, sdo
from database._conn import connect

UID = 222
CLIENT = "qwen"
CALLBACK = "https://example.test/return"
TAG = "test-target"
SHA = "a" * 64
DATA = b"test ciphertext"


async def _grant(*, chosen=True):
    if not await sdo.get_sdo_session(UID):
        await sdo.save_sdo_session(UID, "synthetic")
    code = await oauth.issue(
        UID, CLIENT, CALLBACK, "challenge", "study.read submit.write",
        scope_chosen_at=100.125 if chosen else None, pilot_tag=TAG if chosen else None,
    )
    tokens = await oauth.exchange(CLIENT, code, CALLBACK, "challenge")
    return tokens, await oauth.grant(token=tokens["access_token"])


async def _binding():
    session = await sdo.get_sdo_session(UID)
    return session["link_generation"] + "." + "b" * 64


async def _stage(grant, operation="one", *, sha=SHA, data=DATA):
    return await pilot.stage(
        grant, 123, operation, "sample.txt", data, int(time.time()) + 300, size=20, sha256=sha,
        moodle_binding=await _binding(),
    )


async def _claim(grant, sha=SHA):
    return await pilot.claim(UID, grant["id"], 123, "one", sha, moodle_binding=await _binding())


async def test_migration_keeps_unmarked_oauth_codes_and_grants(tmp_path):
    async with aiosqlite.connect(tmp_path / "old.db") as conn:
        await conn.executescript("""
            CREATE TABLE ai_codes(hash TEXT PRIMARY KEY);
            INSERT INTO ai_codes VALUES ('untouched');
            CREATE TABLE ai_connections(id INTEGER PRIMARY KEY);
            INSERT INTO ai_connections VALUES (7);
            CREATE TABLE ai_operations(operation TEXT PRIMARY KEY);
            INSERT INTO ai_operations VALUES ('historical');
            CREATE TABLE ai_submission_pilot(
                grant_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, operation TEXT NOT NULL,
                expires INTEGER NOT NULL, data BLOB, UNIQUE(user_id,operation)
            );
            INSERT INTO ai_submission_pilot VALUES(7, 222, 'pre-binding', 9999999999, X'1234');
        """)
        await oauth.migrate(conn)
        await oauth.migrate(conn)
        for table, expected in (("ai_codes", "untouched"), ("ai_connections", 7)):
            row = await (await conn.execute(f"SELECT * FROM {table}")).fetchone()
            assert row == (expected, None, None)
        assert await (await conn.execute("SELECT * FROM ai_operations")).fetchone() == ("historical", None)
        assert await (await conn.execute("SELECT * FROM ai_submission_pilot")).fetchone() is None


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
    assert not await _claim(grant, "wrong")

    results = await asyncio.gather(*(
        _claim(grant) for _ in range(8)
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
    assert not await _claim(grant)
    assert await _stage(grant) is None

    _, grant = await _grant()
    assert await _stage(grant)
    assert await _claim(grant)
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
        _claim(grant),
        oauth.reserve(UID, "claude", "race", "submit_file", "fingerprint", 123),
    )
    assert pilot_won != generic_won
    if generic_won:
        await oauth.finish(UID, "claude", "race", "unknown", '{"state":"unknown"}')
        assert not await _claim(grant)


async def test_cleanup_marks_crashed_claim_unknown_without_returning_bytes(db):
    _, grant = await _grant()
    assert await _stage(grant)
    assert await _claim(grant)
    async with connect() as conn:
        await conn.execute("UPDATE ai_operations SET created=0 WHERE user_id=?", (UID,))
        await conn.commit()
    await pilot.cleanup()
    assert (await pilot.get(UID, "one"))["state"] == "unknown"
    assert (await oauth.operation_status(UID, CLIENT, "one"))["state"] == "unknown"
    assert (await pilot.get(UID, "one", with_data=True))["data"] is None
    assert not await _claim(grant)


async def test_personal_moodle_generation_migration_backfills_stable_ids(db):
    async with connect() as conn:
        await conn.executescript("""
            DROP TABLE sdo_sessions;
            CREATE TABLE sdo_sessions(
                user_id INTEGER PRIMARY KEY, cookie_enc TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ok', checked_at TEXT DEFAULT (datetime('now'))
            );
            INSERT INTO sdo_sessions(user_id,cookie_enc) VALUES (222,'first'),(333,'second');
        """)
    await db.init_db()
    first = (await sdo.get_sdo_session(222))["link_generation"]
    second = (await sdo.get_sdo_session(333))["link_generation"]
    assert len(first) == len(second) == 32 and first != second
    await db.init_db()
    assert (await sdo.get_sdo_session(222))["link_generation"] == first
    assert (await sdo.get_sdo_session(333))["link_generation"] == second


async def test_relink_prevents_old_claim_even_after_same_operation_is_restaged(db):
    _, grant = await _grant()
    original = await _stage(grant)
    old = original["moodle_binding"]

    assert await sdo.update_sdo_cookie(UID, "re-encrypted", only_if="synthetic")
    assert await _binding() == old
    assert not await sdo.set_sdo_status(UID, "expired", only_if="synthetic")
    assert (await pilot.get(UID, "one"))["moodle_binding"] == old

    await sdo.save_sdo_session(UID, "new-login")
    assert await pilot.get(UID, "one", with_data=True) is None
    assert await pilot.stage(
        grant, 123, "one", "sample.txt", DATA, int(time.time()) + 300, size=20, sha256=SHA, moodle_binding=old,
    ) is None
    replacement = await _stage(grant)
    assert replacement["moodle_binding"] != old
    assert not await pilot.claim(UID, grant["id"], 123, "one", SHA, moodle_binding=old)
    assert await _claim(grant)

    await sdo.delete_sdo_session(UID)
    await sdo.save_sdo_session(UID, "new-login")
    assert await _binding() != replacement["moodle_binding"]
    assert await pilot.get(UID, "one", with_data=True) is None


async def test_expired_moodle_session_never_restores_staged_file_or_old_binding(db):
    _, grant = await _grant()
    original = await _stage(grant)
    old = original["moodle_binding"]
    assert await sdo.set_sdo_status(UID, "expired", only_if="synthetic")
    expired = await sdo.get_sdo_session(UID)
    assert expired["status"] == "expired" and expired["link_generation"] != old.split(".")[0]
    assert await pilot.get(UID, "one", with_data=True) is None
    assert not await pilot.claim(UID, grant["id"], 123, "one", SHA, moodle_binding=old)
    assert await _stage(grant) is None
    async with connect() as conn:
        assert await (await conn.execute("SELECT COUNT(*) FROM ai_submission_pilot")).fetchone() == (0,)

    assert await sdo.set_sdo_status(UID, "ok", only_if="synthetic")
    assert (await sdo.get_sdo_session(UID))["link_generation"] == expired["link_generation"]
    assert await pilot.get(UID, "one", with_data=True) is None
    assert await pilot.stage(
        grant, 123, "one", "sample.txt", DATA, int(time.time()) + 300, size=20, sha256=SHA, moodle_binding=old,
    ) is None
    assert (await _stage(grant))["moodle_binding"] == await _binding()


async def test_binding_requires_generation_and_full_hmac_for_replay_and_claim(db):
    _, grant = await _grant()
    binding = await _binding()
    generation = binding.split(".")[0]
    expires = int(time.time()) + 300
    for bad in (generation, generation + "." + "g" * 64, generation + "." + "A" * 64):
        assert await pilot.stage(grant, 123, "one", "sample.txt", DATA, expires, size=20, sha256=SHA,
                                 moodle_binding=bad) is None
    assert await _stage(grant)
    different_hmac = generation + "." + "c" * 64
    assert await pilot.stage(grant, 123, "one", "sample.txt", DATA, expires, size=20, sha256=SHA,
                             moodle_binding=different_hmac) is None
    assert not await pilot.claim(UID, grant["id"], 123, "one", SHA, moodle_binding=different_hmac)
    assert await pilot.claim(UID, grant["id"], 123, "one", SHA, moodle_binding=binding)

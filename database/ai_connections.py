"""Доступ внешних ИИ: одноразовые коды, отзываемые разрешения и история."""

import hashlib
import secrets
import time

import aiosqlite

from database._conn import connect


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def secret() -> str:
    return secrets.token_urlsafe(32)


async def migrate(db):
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS ai_connections(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            client TEXT NOT NULL, scopes TEXT NOT NULL, consent_at INTEGER NOT NULL,
            last_used INTEGER, access_hash TEXT UNIQUE, access_until INTEGER,
            refresh_hash TEXT UNIQUE, refresh_until INTEGER,
            UNIQUE(user_id,client));
        CREATE TABLE IF NOT EXISTS ai_codes(
            hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, client TEXT NOT NULL,
            redirect TEXT NOT NULL, challenge TEXT NOT NULL, scopes TEXT NOT NULL,
            expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS ai_operations(
            user_id INTEGER NOT NULL, client TEXT NOT NULL, operation TEXT NOT NULL,
            tool TEXT NOT NULL, fingerprint TEXT NOT NULL, created INTEGER NOT NULL,
            state TEXT NOT NULL, result TEXT, cmid INTEGER, PRIMARY KEY(user_id,client,operation));
        """)


async def issue(uid, client, redirect, challenge, scopes):
    code = secret()
    now = int(time.time())
    async with connect() as db:
        await db.execute("DELETE FROM ai_codes WHERE expires<=? OR (user_id=? AND client=?)", (now, uid, client))
        await db.execute(
            """INSERT INTO ai_codes(hash,user_id,client,redirect,challenge,scopes,expires)
               VALUES(?,?,?,?,?,?,?)""",
            (digest(code), uid, client, redirect, challenge, scopes, now + 180),
        )
        await db.commit()
    return code


async def exchange(client, code, redirect, challenge, refresh=False):
    now = int(time.time())
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        if refresh:
            row = await (
                await db.execute(
                    "SELECT * FROM ai_connections WHERE client=? AND refresh_hash=? AND refresh_until>?",
                    (client, digest(code), now),
                )
            ).fetchone()
        else:
            row = await (
                await db.execute(
                    "SELECT * FROM ai_codes WHERE hash=? AND client=? AND redirect=? AND challenge=? AND expires>?",
                    (digest(code), client, redirect, challenge, now),
                )
            ).fetchone()
        if row is None:
            return None
        if not refresh:
            await db.execute("DELETE FROM ai_codes WHERE hash=?", (digest(code),))
            # New consent invalidates links bound to the previous grant id.
            await db.execute("DELETE FROM ai_connections WHERE user_id=? AND client=?", (row["user_id"], client))
            await db.execute(
                "INSERT INTO ai_connections(user_id,client,scopes,consent_at) VALUES(?,?,?,?)",
                (row["user_id"], client, row["scopes"], now),
            )
        access, renewal = secret(), secret()
        await db.execute(
            """UPDATE ai_connections SET access_hash=?, access_until=?,
            refresh_hash=?, refresh_until=? WHERE user_id=? AND client=?""",
            (digest(access), now + 3600, digest(renewal), now + 30 * 86400, row["user_id"], client),
        )
        await db.commit()
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": renewal,
            "scope": row["scopes"],
        }


async def grant(*, token=None, grant_id=None):
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        now = int(time.time())
        if token:
            row = await (
                await db.execute("SELECT * FROM ai_connections WHERE access_hash=? AND access_until>?", (digest(token), now))
            ).fetchone()
        else:
            row = await (
                await db.execute("SELECT * FROM ai_connections WHERE id=? AND refresh_until>?", (grant_id, now))
            ).fetchone()
        if row and token:
            await db.execute(
                "UPDATE ai_connections SET last_used=? WHERE id=? AND COALESCE(last_used,0)<?", (now, row["id"], now - 60)
            )
            await db.commit()
        return dict(row) if row else None


async def overview(uid):
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        grants = await (
            await db.execute(
                """SELECT client,scopes,consent_at,last_used,refresh_until
            FROM ai_connections WHERE user_id=?""",
                (uid,),
            )
        ).fetchall()
        history = await (
            await db.execute(
                """SELECT operation,client,tool,state,created FROM ai_operations
            WHERE user_id=? ORDER BY created DESC LIMIT 25""",
                (uid,),
            )
        ).fetchall()
    return [dict(r) for r in grants], [dict(r) for r in history]


async def restrict(uid, client, remove):
    async with connect() as db:
        await db.execute("DELETE FROM ai_codes WHERE user_id=? AND client=?", (uid, client))
        if remove:
            row = await (
                await db.execute("SELECT scopes FROM ai_connections WHERE user_id=? AND client=?", (uid, client))
            ).fetchone()
            if row:
                scopes = " ".join(s for s in row[0].split() if s != remove)
                await db.execute("UPDATE ai_connections SET scopes=? WHERE user_id=? AND client=?", (scopes, uid, client))
        else:
            await db.execute("DELETE FROM ai_connections WHERE user_id=? AND client=?", (uid, client))
        await db.commit()


async def reserve(uid, client, key, tool, fingerprint, cmid=None):
    """Claim the operation before contacting Moodle, including across workers."""
    async with connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        if cmid:
            # One in-flight submission per assignment across assistants and workers.
            # A crashed worker has an unknown outcome, never replay its request.
            await db.execute(
                """UPDATE ai_operations SET state='unknown' WHERE user_id=? AND cmid=?
                                AND state='pending' AND created<?""",
                (uid, cmid, now - 900),
            )
            active = await (
                await db.execute(
                    """SELECT 1 FROM ai_operations WHERE user_id=? AND cmid=?
                          AND state='pending' AND (client!=? OR operation!=?)""",
                    (uid, cmid, client, key),
                )
            ).fetchone()
            if active:
                return False, None
        cur = await db.execute(
            """INSERT OR IGNORE INTO ai_operations(user_id,client,operation,tool,fingerprint,created,state,result,cmid)
               VALUES(?,?,?,?,?,?,'pending',NULL,?)""",
            (uid, client, key, tool, fingerprint, now, cmid),
        )
        created = cur.rowcount == 1
        row = await (
            await db.execute(
                """SELECT fingerprint,state,result FROM ai_operations
                WHERE user_id=? AND client=? AND operation=?""",
                (uid, client, key),
            )
        ).fetchone()
        await db.commit()
        return created, row


async def finish(uid, client, key, state, result):
    async with connect() as db:
        await db.execute(
            "UPDATE ai_operations SET state=?,result=? WHERE user_id=? AND client=? AND operation=?",
            (state, result, uid, client, key),
        )
        await db.commit()


async def operation_status(uid, client, key):
    async with connect() as db:
        row = await (
            await db.execute(
                "SELECT tool,state,created,cmid FROM ai_operations WHERE user_id=? AND client=? AND operation=?",
                (uid, client, key),
            )
        ).fetchone()
    return {"tool": row[0], "state": row[1], "created": row[2], "cmid": row[3]} if row else None

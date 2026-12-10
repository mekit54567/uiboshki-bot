"""Слот с шифротекстом и одноразовое подтверждение пилотной сдачи."""

import re
import time

import aiosqlite

from database._conn import connect
from database.ai_connections import PILOT_TOOL

_METADATA = ("grant_id", "user_id", "client", "cmid", "operation", "name", "size", "sha256", "moodle_binding", "expires")
_COLUMNS = ",".join(_METADATA)
_STAGE = "awaiting_confirmation"
_BINDING = re.compile(r"([0-9a-f]{32})\.[0-9a-f]{64}")


async def _active_grant(db, uid, gid, now):
    row = await (await db.execute(
        """SELECT client,scopes FROM ai_connections
           WHERE id=? AND user_id=? AND refresh_until>?
             AND scope_chosen_at IS NOT NULL AND pilot_tag IS NOT NULL""",
        (gid, uid, now),
    )).fetchone()
    if row and "submit.write" in row["scopes"].split():
        return row["client"]
    return None


async def _cleanup(db, now):
    await db.execute("DELETE FROM ai_submission_pilot WHERE expires<=?", (now,))
    await db.execute(
        """UPDATE ai_operations SET state='unknown'
           WHERE tool=? AND state='pending' AND created<?""",
        (PILOT_TOOL, now - 900),
    )


async def cleanup():
    """Очистить просроченные файлы и отметить прерванные отправки."""
    async with connect() as db:
        await _cleanup(db, int(time.time()))
        await db.commit()


async def _blocked(db, uid, gid, client, cmid, operation):
    return await (await db.execute(
        """SELECT 1 FROM ai_operations WHERE user_id=? AND (
               (client=? AND operation=?) OR
               (cmid=? AND (pilot_grant_id=? OR state IN ('pending','unknown','submitted','draft'))) OR
               (tool=? AND client=? AND state='pending')
           ) LIMIT 1""",
        (uid, client, operation, cmid, gid, PILOT_TOOL, client),
    )).fetchone()


async def _get(db, where, args, with_data, now):
    columns = ",".join(f"p.{name}" for name in _METADATA)
    if with_data:
        columns += ",p.data"
    row = await (await db.execute(
        f"""SELECT {columns}, CASE WHEN o.state='pending' AND o.created<? THEN 'unknown'
                                   ELSE COALESCE(o.state,?) END AS state,
                 CASE WHEN o.state='rejected' AND json_valid(o.result) THEN json_extract(o.result,'$.detail') END AS detail
            FROM ai_submission_pilot p
            JOIN sdo_sessions s ON s.user_id=p.user_id AND s.status='ok'
                AND s.link_generation=substr(p.moodle_binding,1,32)
            LEFT JOIN ai_operations o ON o.user_id=p.user_id AND o.client=p.client AND o.operation=p.operation
            WHERE p.expires>? AND ({where})""",
        (now - 900, _STAGE, now, *args),
    )).fetchone()
    return dict(row) if row and _BINDING.fullmatch(row["moodle_binding"]) else None


async def stage(
    grant, cmid, operation, name, data: bytes, expires: int, *, size: int, sha256: str, moodle_binding: str,
    allow_next: bool = False,
):
    """Выделить слот гранту. Повтор с теми же данными сохраняет первый TTL."""
    binding = _BINDING.fullmatch(moodle_binding)
    if not binding:
        return None
    uid, gid = grant["user_id"], grant["id"]
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        await _cleanup(db, now)
        client = await _active_grant(db, uid, gid, now)
        result = None
        active_moodle = await (await db.execute(
            "SELECT 1 FROM sdo_sessions WHERE user_id=? AND link_generation=? AND status='ok'",
            (uid, binding[1]),
        )).fetchone()
        if client and active_moodle and expires > now:
            values = (gid, uid, client, cmid, operation, name, size, sha256, moodle_binding, expires)
            fields = dict(zip(_METADATA, values, strict=True))
            existing = await _get(db, "p.grant_id=? OR (p.user_id=? AND p.operation=?)", (gid, uid, operation), False, now)
            same_file = existing and all(existing[key] == fields[key] for key in _METADATA[:-1])
            finished_previous = (allow_next and existing and existing["grant_id"] == gid
                                 and existing["cmid"] != cmid
                                 and existing["state"] in {"submitted", "draft", "rejected"})
            if same_file:
                result = existing
            elif (not existing or finished_previous) and not await _blocked(db, uid, gid, client, cmid, operation):
                if finished_previous:
                    # Итог остаётся в ai_operations. Освобождаем слот для другого задания.
                    await db.execute("DELETE FROM ai_submission_pilot WHERE grant_id=?", (gid,))
                await db.execute(
                    f"INSERT INTO ai_submission_pilot({_COLUMNS},data) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (*fields.values(), data),
                )
                result = {**fields, "state": _STAGE, "detail": None}
        await db.commit()
        return result


async def get(uid, operation, *, with_data=False):
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        now = int(time.time())
        row = await _get(db, "p.user_id=? AND p.operation=?", (uid, operation), with_data, now)
        if row and await _active_grant(db, uid, row["grant_id"], now) == row["client"]:
            return row
    return None


async def claim(uid, gid, cmid, operation, sha256, *, moodle_binding: str) -> bool:
    """Погасить слот и занять операцию до первого обращения в СДО."""
    if not _BINDING.fullmatch(moodle_binding):
        return False
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        # Запись должна пережить сбой питания до/после запроса к СДО.
        await db.execute("PRAGMA synchronous=FULL")
        await db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        await _cleanup(db, now)
        client = await _active_grant(db, uid, gid, now)
        if not client or await _blocked(db, uid, gid, client, cmid, operation):
            await db.commit()
            return False
        slot = await db.execute(
            """UPDATE ai_submission_pilot SET data=NULL WHERE data IS NOT NULL
               AND grant_id=? AND user_id=? AND client=? AND cmid=? AND operation=? AND sha256=? AND moodle_binding=?
               AND EXISTS (
                   SELECT 1 FROM sdo_sessions s
                   WHERE s.user_id=ai_submission_pilot.user_id AND s.status='ok'
                         AND s.link_generation=substr(ai_submission_pilot.moodle_binding,1,32)
               )""",
            (gid, uid, client, cmid, operation, sha256, moodle_binding),
        )
        if slot.rowcount != 1:
            await db.commit()
            return False
        await db.execute(
            """INSERT INTO ai_operations(user_id,client,operation,tool,fingerprint,created,state,cmid,pilot_grant_id)
               VALUES(?,?,?,?,?,?,'pending',?,?)""",
            (uid, client, operation, PILOT_TOOL, sha256, now, cmid, gid),
        )
        await db.commit()
        return True

"""Счётчики по дням без содержимого запросов, имён и идентификаторов.

Отдельно от счётчиков храним состояние подсказки и отметку первого
успешного действия для действующего подключения. Стираются вместе с аккаунтом.
"""

import logging
import time

from database._conn import connect
from kapibara.core.errors import aside

logger = logging.getLogger(__name__)


def _day():
    return int(time.time() + 3 * 3600) // 86400  # календарный день МСК


async def increment(db, event):
    # Имена событий задаёт сервер. Не подставлять в ключ данные из запроса.
    await db.execute(
        """INSERT INTO settings(key,value) VALUES (?, '1')
           ON CONFLICT(key) DO UPDATE SET value=value+1""",
        (f"ai_usage:{_day()}:{event}",),
    )


async def chat_answer():
    async with connect() as db:
        await increment(db, "chat_answer")
        await db.commit()


async def available(uid):
    async with connect() as db:
        row = await (await db.execute(
            """SELECT 1 FROM settings WHERE key=?
               UNION ALL SELECT 1 FROM ai_connections WHERE user_id=? LIMIT 1""",
            (f"ai_agent:{uid}:hint", uid),
        )).fetchone()
        return row is None


async def hint(uid, event, *, count=False):
    key = f"ai_agent:{uid}:hint"
    async with connect() as db:
        if event == "show":
            cur = await db.execute(
                """INSERT OR IGNORE INTO settings(key,value)
                   SELECT ?, 'shown' WHERE NOT EXISTS (SELECT 1 FROM ai_connections WHERE user_id=?)""",
                (key, uid),
            )
        elif event == "open":
            cur = await db.execute("UPDATE settings SET value='opened' WHERE key=? AND value='shown'", (key,))
        elif event == "visit":
            cur = await db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?, 'visited')", (key,))
        else:
            raise ValueError("Неизвестный шаг подсказки")
        changed = cur.rowcount == 1
        if changed and count and event in {"show", "open"}:
            await increment(db, "hint_shown" if event == "show" else "hint_opened")
        await db.commit()
        return changed


async def connection(db, uid, client, event, *, count):
    with aside(logger, "состояние подсказки и счётчик подключений"):
        await db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?, 'visited')", (f"ai_agent:{uid}:hint",))
        await db.execute("DELETE FROM settings WHERE key=?", (f"ai_agent:{uid}:first:{client}",))
        if count:
            await increment(db, event)


async def tool_success(grant, *, day=None):
    """Первое успешное tools/call и ровно один возврат в следующие семь дней."""
    today = _day() if day is None else day
    key = f"ai_agent:{grant['user_id']}:first:{grant['client']}"
    async with connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (await db.execute(
            """SELECT (SELECT value FROM settings WHERE key=?) FROM ai_connections
               WHERE id=? AND user_id=? AND client=?""",
            (key, grant["id"], grant["user_id"], grant["client"]),
        )).fetchone()
        if row and row[0] is None:
            await db.execute("INSERT INTO settings(key,value) VALUES (?,?)", (key, str(today)))
            await increment(db, "first_tool")
        elif row and row[0] != "done" and today > int(row[0]):
            if today <= int(row[0]) + 7:
                await increment(db, "repeat_week")
            await db.execute("UPDATE settings SET value='done' WHERE key=?", (key,))
        await db.commit()

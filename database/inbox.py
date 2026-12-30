"""Лента уведомлений (новый дизайн, шаг 8, макет У1): всё, что приходило
пушем и в Telegram, лежит лентой и ведёт в нужную вкладку. Пишет
delivery.deliver, читает /api/inbox. Хранится KEEP_DAYS дней, не больше
KEEP_ITEMS на человека; с удалением данных уходит вместе с ним (колонка
user_id, privacy.erase_user)."""

import aiosqlite

from database._conn import connect

KEEP_DAYS = 30
KEEP_ITEMS = 100


async def _append(db, user_id: int, kind: str, title: str, body: str, tab: str | None,
                  at: str, quiet: bool) -> int:
    cur = await db.execute(
        "INSERT INTO inbox (user_id, kind, title, body, tab, at, quiet) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, kind, title[:200], body[:500], tab, at, 1 if quiet else 0))
    await db.execute("DELETE FROM inbox WHERE user_id = ? AND id NOT IN "
                     "(SELECT id FROM inbox WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
                     (user_id, user_id, KEEP_ITEMS))
    await db.execute("DELETE FROM inbox WHERE user_id = ? AND substr(at, 1, 10) < date(?, ?)",
                     (user_id, at[:10], f"-{KEEP_DAYS} days"))
    return int(cur.lastrowid or 0)


async def add(user_id: int, kind: str, title: str, body: str, tab: str | None, at: str, *,
              quiet: bool = False) -> int:
    """Запись в ленту. Время at указано по Москве в формате ISO."""
    async with connect() as db:
        item_id = await _append(db, user_id, kind, title, body, tab, at, quiet)
        await db.commit()
        return item_id


async def claim_once(user_id: int, expected_notify: str | None, kind: str,
                     title: str, body: str, at: str) -> bool:
    """Отметка и карточка записываются вместе, до первого обращения к сети.

    Повторный запуск пропускает тех, до кого уже дошёл обход, даже после
    прочтения или вытеснения карточки из ленты. При сбое после фиксации
    возможен пропуск внешней отправки. Неизвестный результат не повторяем.
    """
    from database.privacy import NOT_ERASING

    async with connect() as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO settings (key, value) SELECT ?, ? FROM users "
            f"WHERE user_id=? AND subscribed=1 AND notify IS ? AND {NOT_ERASING} "
            "AND NOT EXISTS (SELECT 1 FROM settings WHERE key=?)",
            (f"inbox-once:{user_id}:{kind}", kind, user_id, expected_notify, f"inbox-done:{kind}"))
        if cur.rowcount != 1:
            return False
        await _append(db, user_id, kind, title, body, kind, at, False)
        await db.commit()
        return True


async def subscribed(uid: int, expected: str | None, device: dict | None = None) -> bool:
    """Перед отправкой сверяем в одном снимке подписку, владельца устройства и вход."""
    from database.privacy import NOT_ERASING
    from database.sessions import LIVE_SESSION_SQL, live_now

    query = f"SELECT 1 FROM users WHERE user_id=? AND subscribed=1 AND notify IS ? AND {NOT_ERASING}"
    params: list[object] = [uid, expected]
    if device is not None:
        if "platform" in device:
            query += " AND EXISTS (SELECT 1 FROM app_push WHERE user_id=? AND id=? AND platform=? AND token=?"
            params.extend((uid, device["id"], device["platform"], device["token"]))
        else:
            query += (" AND EXISTS (SELECT 1 FROM push_subs WHERE user_id=? AND rowid=? AND endpoint=?"
                      " AND session_id IS ? AND auth=? AND p256dh=?")
            params.extend((uid, device["registration"], device["endpoint"], device["session_id"],
                           device["auth"], device["p256dh"]))
        query += f" AND {LIVE_SESSION_SQL})"
        params.extend((uid, live_now()))
    async with connect() as db:
        return await (await db.execute(query, params)).fetchone() is not None


async def once_done(kind: str) -> bool:
    from database.settings import get_setting
    return await get_setting(f"inbox-done:{kind}") is not None


async def finish_once(kind: str) -> None:
    """После полного обхода оставляем одну общую отметку без идентификаторов."""
    async with connect() as db:
        await db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, '1')", (f"inbox-done:{kind}",))
        await db.execute("DELETE FROM settings WHERE key GLOB 'inbox-once:*' AND value=?", (kind,))
        await db.commit()


async def items(user_id: int, limit: int = KEEP_ITEMS) -> list[dict]:
    """Лента, новые сверху."""
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute(
            "SELECT id, kind, title, body, tab, at, quiet, read FROM inbox WHERE user_id = ? "
            "ORDER BY id DESC LIMIT ?", (user_id, limit))).fetchall()
        return [dict(r) for r in rows]


async def unread(user_id: int) -> int:
    async with connect() as db:
        row = await (await db.execute("SELECT COUNT(*) FROM inbox WHERE user_id = ? AND read = 0",
                                      (user_id,))).fetchone()
        return int(row[0]) if row else 0


async def mark_read(user_id: int) -> int:
    """Открыл ленту — всё прочитано. → сколько отметили."""
    async with connect() as db:
        cur = await db.execute("UPDATE inbox SET read = 1 WHERE user_id = ? AND read = 0", (user_id,))
        await db.commit()
        return cur.rowcount

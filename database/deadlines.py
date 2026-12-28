"""Дедлайны: общие и личные, «сделано» у каждого своё, свои напоминания."""

import aiosqlite

from kapibara.core.config import STAROSTA_ID, STAROSTA_IDS
from kapibara.core.utils import today_msk
from database._conn import connect


# ── Deadlines ─────────────────────────────────────────────────────────────────

async def add_deadline(subject, description, due_date, due_time, created_by, external_id=None,
                       personal: bool = False, group_id: int | None = None) -> int:
    """personal — только автору, даже если автор — староста (иначе дедлайн
    старосты общий для группы: «Сходить к врачу» из WebApp видели все)."""
    async with connect() as db:
        cursor = await db.execute("""
            INSERT INTO deadlines (subject, description, due_date, due_time, created_by, external_id, personal, group_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (subject, description, due_date, due_time, created_by, external_id, 1 if personal else 0,
              _stored(group_id)))
        await db.commit()
        return cursor.lastrowid


async def edit_deadline(did: int, subject: str, description: str, due_date: str, due_time: str | None):
    """Ручная правка (WebApp): помечает manual_edit, чтобы автосинк СДО не
    вернул старое название/срок при следующем проходе."""
    async with connect() as db:
        await db.execute(
            "UPDATE deadlines SET subject=?, description=?, due_date=?, due_time=?, manual_edit=1 WHERE id=?",
            (subject, description, due_date, due_time, did),
        )
        await db.commit()


async def update_deadline_due(did: int, subject: str, due_date: str, due_time: str | None) -> tuple[str, str | None] | None:
    """Вернуть прежний срок, если синхронизация действительно изменила запись."""
    from datetime import datetime
    fmt = "%Y-%m-%d %H:%M"
    async with connect() as db:
        # Второй синк должен читать срок уже после первого переноса. Ручная
        # правка между чтением календаря и этой транзакцией имеет приоритет.
        await db.execute("BEGIN IMMEDIATE")
        old = await (await db.execute(
            "SELECT due_date, due_time, subject FROM deadlines WHERE id=? AND COALESCE(manual_edit, 0)=0",
            (did,),
        )).fetchone()
        if not old or old == (due_date, due_time, subject):
            return None
        await db.execute(
            "UPDATE deadlines SET subject=?, due_date=?, due_time=? WHERE id=?",
            (subject, due_date, due_time, did)
        )
        try:
            shift = (datetime.strptime(f"{due_date} {(due_time or '23:59')[:5]}", fmt)
                     - datetime.strptime(f"{old[0]} {(old[1] or '23:59')[:5]}", fmt))
        except (TypeError, ValueError):
            shift = None
        if shift:
            # У человека со своей датой срок на экране не менялся.
            rows = await (await db.execute("""
                SELECT r.user_id, r.remind_at FROM deadline_reminders r
                WHERE r.deadline_id=? AND r.sent=0 AND NOT EXISTS (
                    SELECT 1 FROM deadline_mine m
                    WHERE m.deadline_id=r.deadline_id AND m.user_id=r.user_id
                      AND (m.hidden=1 OR m.due_date IS NOT NULL OR m.due_time IS NOT NULL)
                )
            """, (did,))).fetchall()
            moves = []
            for uid, at in rows:
                try:
                    new_at = (datetime.strptime(at, fmt) + shift).strftime(fmt)
                except (ValueError, OverflowError):
                    continue
                moves.append((uid, at, new_at))
            if moves:
                # Новое время может совпадать со старым временем соседнего
                # напоминания. Освобождаем все переносимые ключи сразу, затем
                # сохраняем новые. Уже отправленное время повторять нельзя.
                await db.executemany(
                    "DELETE FROM deadline_reminders WHERE user_id=? AND deadline_id=? AND remind_at=? AND sent=0",
                    [(uid, did, at) for uid, at, _ in moves],
                )
                await db.executemany(
                    "INSERT INTO deadline_reminders (user_id, deadline_id, remind_at) VALUES (?, ?, ?) "
                    "ON CONFLICT (user_id, deadline_id, remind_at) DO NOTHING",
                    [(uid, did, new_at) for uid, _, new_at in moves],
                )
        await db.commit()
        return old[0], old[1]


async def is_deadline_skipped(external_id: str) -> bool:
    async with connect() as db:
        return (await (await db.execute("SELECT 1 FROM deadlines_skipped WHERE external_id=?",
                                        (external_id,))).fetchone()) is not None


async def get_deadline_by_external_id(external_id: str) -> dict | None:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM deadlines WHERE external_id=?", (external_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


# Дедлайн считается "общим" (видят все), если его добавил/утвердил староста,
# либо это автосинк из СДО (created_by=0) — всё остальное видит только автор.
_DEADLINE_COLS = ("d.id, d.subject, d.description, d.due_date, d.due_time, d.created_by, d.created_at, "
                  "d.external_id, d.manual_edit, d.personal, d.group_id")


def _stored(group_id):
    from database.groups import stored
    return stored(group_id)


def _visible_sql() -> str:
    """Виден зрителю: свой (автор) или общий его группы. Общий — от старосты
    бота и СДО (как раньше) или с группой (старосты групп, синк группы).
    Параметры: автор, группа зрителя (+ старосты в _shared_in)."""
    from database.groups import scope_sql
    return (f"((d.created_by = ? OR (COALESCE(d.personal, 0) = 0 AND "
            f"(d.created_by IN {_shared_in()[0]} OR d.group_id IS NOT NULL) AND {scope_sql('d')})) "
            f"AND NOT EXISTS (SELECT 1 FROM deadline_mine m0 WHERE m0.deadline_id = d.id "
            f"AND m0.user_id = ? AND m0.hidden = 1))")


async def _visible_params(viewer_id: int, db: aiosqlite.Connection | None = None) -> tuple:
    from database.groups import viewer_group
    group = await viewer_group(viewer_id) if db is None else await viewer_group(viewer_id, connection=db)
    return (viewer_id, *_shared_in()[1], group, viewer_id)


def _shared_in() -> tuple[str, tuple]:
    """«created_by IN (0, старосты…)» — общие дедлайны: от СДО (0) и от любого
    аккаунта старосты (STAROSTA_ID через запятую)."""
    ids = tuple(STAROSTA_IDS)
    return "(0" + ", ?" * len(ids) + ")", ids


async def deadline_group(d: dict) -> int:
    """Группа общего дедлайна (NULL — своя)."""
    from database.groups import row_group
    return row_group(d.get("group_id"))


async def can_see_deadline(d: dict, user_id: int) -> bool:
    """Свой — автор; общий — люди его группы."""
    from database.groups import viewer_group
    if d.get("created_by") == user_id:
        return True
    return is_shared_deadline(d) and await deadline_group(d) == await viewer_group(user_id)


def is_shared_deadline(d: dict) -> bool:
    return not d.get("personal") and (d.get("created_by") in (0, *STAROSTA_IDS) or bool(d.get("group_id")))


async def get_active_deadlines(viewer_id: int, include_done: bool = False) -> list[dict]:
    """Дедлайны, видимые viewer_id: общие (старосты/СДО) + свои личные.
    "done" в каждой записи — персональный статус именно viewer_id, не общий."""
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        query = f"""
            SELECT {_DEADLINE_COLS},
                   EXISTS(
                       SELECT 1 FROM deadline_done dd
                       WHERE dd.deadline_id = d.id AND dd.user_id = ?
                   ) AS done
            FROM deadlines d
            WHERE {_visible_sql()}
        """
        params = [viewer_id, *await _visible_params(viewer_id)]
        if not include_done:
            query += """
                AND NOT EXISTS (
                    SELECT 1 FROM deadline_done dd2
                    WHERE dd2.deadline_id = d.id AND dd2.user_id = ?
                )
            """
            params.append(viewer_id)
        query += " ORDER BY d.due_date, d.due_time"
        cursor = await db.execute(query, params)
        return await _apply_mine([dict(r) for r in await cursor.fetchall()], viewer_id)


async def get_deadlines_soon(days=3, viewer_id: int | None = None, shared_only: bool = False) -> list[dict]:
    """shared_only=True — для группового поста (модерация старостой): только
    общие дедлайны, не выполненные старостой. Иначе — персональная подборка
    для viewer_id (общие + его личные, не отмеченные им самим).

    "Сегодня" — по Москве, передаётся параметром, а не date('now'): в SQLite
    это дата по UTC, и в рассылке после полуночи МСК вчерашние дедлайны ещё
    считались бы "сегодняшними"."""
    today = today_msk().isoformat()
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        if shared_only:
            query = f"""
                SELECT {_DEADLINE_COLS} FROM deadlines d
                WHERE (d.created_by IN {_shared_in()[0]} AND COALESCE(d.personal, 0) = 0 AND d.group_id IS NULL)
                AND d.due_date BETWEEN ? AND date(?, ? || ' days')
                AND NOT EXISTS (SELECT 1 FROM deadline_done dd WHERE dd.deadline_id=d.id AND dd.user_id=?)
                ORDER BY d.due_date, d.due_time
            """
            params = (*_shared_in()[1], today, today, str(days), STAROSTA_ID)
        else:
            if viewer_id is None:
                raise ValueError("viewer_id обязателен при shared_only=False")
            query = f"""
                SELECT {_DEADLINE_COLS} FROM deadlines d
                WHERE {_visible_sql()}
                AND d.due_date BETWEEN ? AND date(?, ? || ' days')
                AND NOT EXISTS (SELECT 1 FROM deadline_done dd WHERE dd.deadline_id=d.id AND dd.user_id=?)
                ORDER BY d.due_date, d.due_time
            """
            params = (*await _visible_params(viewer_id), today, today, str(days), viewer_id)
        cursor = await db.execute(query, params)
        rows = [dict(r) for r in await cursor.fetchall()]
        return rows if shared_only else await _apply_mine(rows, viewer_id)


# ── Свои правки общих дедлайнов (deadline_mine) ─────────────────────────────

_MINE_FIELDS = ("subject", "description", "due_date", "due_time")


async def get_deadline_mine(user_id: int) -> dict[int, dict]:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute("SELECT * FROM deadline_mine WHERE user_id=?", (user_id,))).fetchall()
        return {r["deadline_id"]: dict(r) for r in rows}


async def _apply_mine(rows: list[dict], viewer_id: int | None) -> list[dict]:
    """Подставить свои правки зрителя поверх общих полей; mine_changed — есть
    своя правка (кнопка «Вернуть как у всех»). Зритель не задан — правок нет."""
    if viewer_id is None:
        return rows
    mine = await get_deadline_mine(viewer_id)
    if not mine:
        return rows
    for d in rows:
        m = mine.get(d["id"])
        if not m:
            continue
        for f in _MINE_FIELDS:
            if m[f] is not None:
                d[f] = m[f]
        d["mine_changed"] = True
    rows.sort(key=lambda d: (d["due_date"], d.get("due_time") or ""))
    return rows


async def set_deadline_mine(user_id: int, did: int, subject: str, description: str,
                            due_date: str, due_time: str | None):
    """Изменить общий дедлайн только у себя."""
    async with connect() as db:
        await db.execute(
            """INSERT INTO deadline_mine (user_id, deadline_id, subject, description, due_date, due_time, hidden)
               VALUES (?, ?, ?, ?, ?, ?, 0)
               ON CONFLICT(user_id, deadline_id) DO UPDATE SET subject=excluded.subject,
                 description=excluded.description, due_date=excluded.due_date, due_time=excluded.due_time, hidden=0""",
            (user_id, did, subject, description, due_date, due_time or ""))
        await db.commit()


async def hide_deadline_for(user_id: int, did: int):
    """Убрать общий дедлайн только у себя (у группы остаётся)."""
    async with connect() as db:
        await db.execute(
            """INSERT INTO deadline_mine (user_id, deadline_id, hidden) VALUES (?, ?, 1)
               ON CONFLICT(user_id, deadline_id) DO UPDATE SET hidden=1""", (user_id, did))
        await db.execute("DELETE FROM deadline_reminders WHERE user_id=? AND deadline_id=?", (user_id, did))
        await db.commit()


async def reset_deadline_mine(user_id: int, did: int) -> bool:
    """«Вернуть как у всех»: снять свою правку или вернуть убранный."""
    async with connect() as db:
        cur = await db.execute("DELETE FROM deadline_mine WHERE user_id=? AND deadline_id=?", (user_id, did))
        await db.commit()
        return cur.rowcount > 0


async def get_deadline_stats(viewer_id: int) -> dict:
    """Статистика по дедлайнам, видимым viewer_id, с учётом его личного done.
    Просрочено/активно — относительно сегодняшней даты по Москве (см.
    get_deadlines_soon)."""
    today = today_msk().isoformat()
    async with connect() as db:
        visible = _visible_sql()
        vparams = await _visible_params(viewer_id)
        done_expr = "EXISTS(SELECT 1 FROM deadline_done dd WHERE dd.deadline_id=d.id AND dd.user_id=?)"

        total = (await (await db.execute(
            f"SELECT COUNT(*) FROM deadlines d WHERE {visible}", vparams
        )).fetchone())[0]
        done = (await (await db.execute(
            f"SELECT COUNT(*) FROM deadlines d WHERE {visible} AND {done_expr}",
            vparams + (viewer_id,)
        )).fetchone())[0]
        overdue = (await (await db.execute(
            f"SELECT COUNT(*) FROM deadlines d WHERE {visible} AND d.due_date < ? AND NOT {done_expr}",
            vparams + (today, viewer_id)
        )).fetchone())[0]
        active = (await (await db.execute(
            f"SELECT COUNT(*) FROM deadlines d WHERE {visible} AND d.due_date >= ? AND NOT {done_expr}",
            vparams + (today, viewer_id)
        )).fetchone())[0]
        return {"total": total, "done": done, "overdue": overdue, "active": active}


async def mark_deadline_done(did: int, user_id: int, via: str | None = None):
    """via='sdo' — сдачу подтвердило СДО: такая отметка идёт в опыт (xp.py),
    галочка от руки — нет; подтверждение поверх галочки её «повышает»."""
    async with connect() as db:
        await db.execute(
            "INSERT INTO deadline_done (deadline_id, user_id, via) VALUES (?, ?, ?) "
            "ON CONFLICT(deadline_id, user_id) DO UPDATE SET via = COALESCE(excluded.via, via)",
            (did, user_id, via)
        )
        await db.commit()


async def unmark_deadline_done(did: int, user_id: int):
    async with connect() as db:
        await db.execute(
            "DELETE FROM deadline_done WHERE deadline_id=? AND user_id=?", (did, user_id)
        )
        await db.commit()


async def set_deadline_done(did: int, user_id: int, done: bool):
    """Персональная отметка "выполнено" — у каждого своя, не влияет на других
    (ни в боте через /done, ни в WebApp через чекбокс)."""
    if done:
        await mark_deadline_done(did, user_id)
    else:
        await unmark_deadline_done(did, user_id)


async def is_deadline_done(did: int, user_id: int) -> bool:
    async with connect() as db:
        cursor = await db.execute(
            "SELECT 1 FROM deadline_done WHERE deadline_id=? AND user_id=?", (did, user_id)
        )
        return (await cursor.fetchone()) is not None


async def get_deadline(did: int) -> dict | None:
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM deadlines WHERE id=?", (did,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_sdo_deadlines() -> list[dict]:
    """Все дедлайны, пришедшие из СДО (для /sdoclean)."""
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM deadlines WHERE external_id LIKE 'sdo:%' ORDER BY due_date, due_time")
        return [dict(r) for r in await cursor.fetchall()]


async def delete_deadline(did: int, remember: bool = True):
    """Удалить дедлайн с отметками и напоминаниями. Дедлайн из СДО запоминаем
    в deadlines_skipped — иначе следующий синк вернул бы его заново
    (remember=False — пропал из самого СДО: вернётся там — вернётся и тут)."""
    async with connect() as db:
        row = await (await db.execute("SELECT external_id FROM deadlines WHERE id=?", (did,))).fetchone()
        if remember and row and (row[0] or "").startswith("sdo:"):
            await db.execute("INSERT OR IGNORE INTO deadlines_skipped (external_id) VALUES (?)", (row[0],))
        await db.execute("DELETE FROM deadline_done WHERE deadline_id=?", (did,))
        await db.execute("DELETE FROM deadline_reminders WHERE deadline_id=?", (did,))
        await db.execute("DELETE FROM deadline_mine WHERE deadline_id=?", (did,))
        await db.execute("DELETE FROM deadlines WHERE id=?", (did,))
        await db.commit()


async def add_deadline_reminder(user_id: int, deadline_id: int, remind_at: str) -> bool:
    """Лимит проверяем в самой записи. Повтор того же времени не занимает место."""
    async with connect() as db:
        key = (user_id, deadline_id, remind_at)
        cursor = await db.execute(
            "INSERT OR IGNORE INTO deadline_reminders (user_id, deadline_id, remind_at) "
            "SELECT ?, ?, ? WHERE (SELECT COUNT(*) FROM deadline_reminders "
            "WHERE user_id=? AND deadline_id=? AND sent=0) < 5",
            (*key, user_id, deadline_id),
        )
        # Пока запись держит блокировку, отличаем заполненный лимит от повтора.
        accepted = cursor.rowcount > 0 or await (await db.execute(
            "SELECT 1 FROM deadline_reminders WHERE user_id=? AND deadline_id=? AND remind_at=?",
            key,
        )).fetchone() is not None
        await db.commit()
        return accepted


async def delete_deadline_reminder(user_id: int, deadline_id: int, remind_at: str):
    async with connect() as db:
        await db.execute("DELETE FROM deadline_reminders WHERE user_id=? AND deadline_id=? AND remind_at=?",
                         (user_id, deadline_id, remind_at))
        await db.commit()


async def get_user_deadline_reminders(user_id: int) -> dict[int, list[str]]:
    """Будущие (ещё не пришедшие) напоминания человека: дедлайн → времена."""
    async with connect() as db:
        rows = await (await db.execute(
            "SELECT deadline_id, remind_at FROM deadline_reminders WHERE user_id=? AND sent=0 ORDER BY remind_at",
            (user_id,))).fetchall()
    out: dict[int, list[str]] = {}
    for did, at in rows:
        out.setdefault(did, []).append(at)
    return out


async def due_deadline_reminders(now: str) -> list[dict]:
    """Напоминания, время которых пришло: с дедлайном и отметкой «сделал»."""
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        rows = await (await db.execute("""
            SELECT r.user_id, r.deadline_id, r.remind_at, d.subject, d.description, d.due_date, d.due_time,
                   EXISTS(SELECT 1 FROM deadline_done x WHERE x.deadline_id = r.deadline_id AND x.user_id = r.user_id) AS done
            FROM deadline_reminders r JOIN deadlines d ON d.id = r.deadline_id
            WHERE r.sent = 0 AND r.remind_at <= ?
        """, (now,))).fetchall()
        return [dict(r) for r in rows]


async def _mark_reminder(db: aiosqlite.Connection, user_id: int, deadline_id: int, remind_at: str) -> bool:
    cursor = await db.execute(
        "UPDATE deadline_reminders SET sent=1 WHERE user_id=? AND deadline_id=? AND remind_at=? AND sent=0",
        (user_id, deadline_id, remind_at),
    )
    if cursor.rowcount != 1:
        return False
    # Старше месяца или без самого дедлайна напоминания больше не нужны.
    await db.execute("DELETE FROM deadline_reminders WHERE sent=1 AND remind_at < datetime('now', '-30 days')")
    await db.execute("DELETE FROM deadline_reminders WHERE deadline_id NOT IN (SELECT id FROM deadlines)")
    return True


async def mark_deadline_reminder_sent(user_id: int, deadline_id: int, remind_at: str) -> bool:
    async with connect() as db:
        claimed = await _mark_reminder(db, user_id, deadline_id, remind_at)
        await db.commit()
        return claimed


async def _reminder_details(db: aiosqlite.Connection, uid: int, did: int) -> dict | None:
    # Те же правила видимости и личных полей, что на экране дедлайнов.
    fields = ", ".join(f"COALESCE(m.{name}, d.{name}) AS {name}" for name in _MINE_FIELDS)
    row = await (await db.execute(f"""
        SELECT {fields} FROM deadlines d
        LEFT JOIN deadline_mine m ON m.deadline_id=d.id AND m.user_id=?
        WHERE d.id=? AND {_visible_sql()}
          AND NOT EXISTS (SELECT 1 FROM deadline_done WHERE deadline_id=d.id AND user_id=?)
    """, (uid, did, *await _visible_params(uid, db), uid))).fetchone()
    return dict(row) if row else None


async def claim_deadline_reminder(user_id: int, deadline_id: int, remind_at: str) -> dict | None:
    """Выдать одному обработчику только актуальное и ещё видимое задание."""
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        # UPDATE удерживает запись до commit. При ошибке чтения соединение
        # закроется без фиксации, при отмене или переносе ключ уже не подойдёт.
        if not await _mark_reminder(db, user_id, deadline_id, remind_at):
            return None
        current = await _reminder_details(db, user_id, deadline_id)
        await db.commit()
        return current

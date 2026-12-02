"""Подключение к базе. Путь читается в момент вызова, а не копируется при
импорте: тесты и /restore подменяют его в одном месте.

Путь хранится здесь (DATABASE_PATH), а снаружи по-старому —
database.DATABASE_PATH: пакет пересылает чтение и запись сюда
(database/__init__.py). Подмодули базы берут путь отсюда и не импортируют
сам пакет — иначе пакет и подмодули сцепляются в клубок (03.11)."""

import asyncio
import contextlib
import logging
import sqlite3

import aiosqlite

from kapibara.core import config
from kapibara.core.tasks import spawn

DATABASE_PATH: str = config.DATABASE_PATH

# Сколько ждать занятую базу, прежде чем «database is locked». У sqlite3 по
# умолчанию 5 с — на Amvera (16.10, диск /data медленнее Railway) напоминания,
# снимок расписания и чтение настроек падали с locked, пока шла чужая запись.
BUSY_SECONDS = 15


class _Tuned(sqlite3.Connection):
    """В WAL — synchronous=NORMAL: запись не ждёт fsync диска на каждом commit
    (только на checkpoint). Для WAL это безопасно: при сбое питания теряются
    последние записи, база не бьётся. Не в WAL — как было (FULL)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with contextlib.suppress(sqlite3.Error):      # база не ответила на PRAGMA — режим по умолчанию (FULL)
            if self.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                self.execute("PRAGMA synchronous=NORMAL")


def connect():
    from kapibara.core import timing                # время в базе — в «Долгие запросы» /status
    return timing.Timed(aiosqlite.connect(DATABASE_PATH, timeout=BUSY_SECONDS, factory=_Tuned), "db")


# Отметки «заходил» на каждом запросе (сессия устройства, users.last_seen) —
# в фоне: чтение в WAL не ждёт ничью запись, а запись ждёт замок до
# BUSY_SECONDS. После перезапуска первая такая запись была почти у каждого
# запроса, и пока база занята (синк СДО, сброс WAL на медленный диск),
# дедлайны, ДЗ и «СДО» отвечали по 30–35 с (Никита 17.10, /status).
# WAIT = True — писать сразу (тесты сверяют базу сразу после запроса).
WAIT = False
_background: set[asyncio.Task] = set()


async def write_later(coro):
    """Выполнить запись, не задерживая запрос; ошибка — только в лог."""
    if WAIT:
        await coro
        return
    async def write():
        try:
            await coro
        except (sqlite3.Error, OSError) as exc:
            logging.getLogger(__name__).info("фоновая запись: %r", exc)

    task = spawn(write(), name="sqlite_write")
    _background.add(task)
    task.add_done_callback(_background.discard)

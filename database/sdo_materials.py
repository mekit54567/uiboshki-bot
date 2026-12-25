"""Разрешения и записи группового импорта материалов СДО."""

import asyncio
from dataclasses import dataclass

from database._conn import connect
from database.files import text_hash
from database.groups import SDO_MATERIAL_MEMBER, file_scope_sql, home
from database.sdo import SDO_GROUP_LINK


_BOUND = "EXISTS (SELECT 1 FROM consents c WHERE c.user_id=s.user_id AND c.kind=? " \
         "AND c.version=u.group_id || ':' || s.link_generation)"


@dataclass(frozen=True)
class HomeImport:
    """Ручной /sdofiles берёт материалы только для своей группы бота."""

    operator: int
    via: int | None
    generation: str

    async def _allowed(self, db) -> bool:
        group = home()
        if group and not await (await db.execute(
            "SELECT 1 FROM users WHERE user_id=? AND COALESCE(group_id, ?) = ?",
            (self.operator, group, group),
        )).fetchone():
            return False
        if self.via is None:
            return True  # общая сессия из настроек процесса
        from kapibara.core.config import is_starosta

        return await (await db.execute(
            "SELECT 1 FROM sdo_sessions s JOIN users u USING(user_id) "
            "WHERE s.user_id=? AND s.status='ok' AND s.link_generation=? "
            "AND (?=0 OR COALESCE(u.group_id, ?)=?) AND (? OR s.share=1)",
            (self.via, self.generation, group, group, group, is_starosta(self.via)),
        )).fetchone() is not None

    async def active(self) -> bool:
        async with connect() as db:
            return await self._allowed(db)

    async def save(self, title: str, subject: str, ref: str, name: str, category: str, source: str) -> int | None:
        async with connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if not await self._allowed(db):
                return None
            # NULL всегда означает свою группу. Контекст нажатия кнопки здесь не участвует.
            cur = await db.execute(
                "INSERT INTO files (title, subject, file_id, file_name, uploaded_by, category, source, group_id) "
                "VALUES (?, ?, ?, ?, 0, ?, ?, NULL)",
                (title, subject, ref, name, category, source),
            )
            await db.commit()
            return cur.lastrowid


async def connection(user_id: int, *, require_group: bool = False) -> tuple[int, str] | None:
    scope = f" AND {_BOUND}" if require_group else ""
    params = (user_id, SDO_GROUP_LINK) if require_group else (user_id,)
    async with connect() as db:
        return await (await db.execute(
            "SELECT u.group_id, s.link_generation FROM sdo_sessions s JOIN users u USING(user_id) "
            "WHERE s.user_id=? AND s.status='ok' AND u.group_id > 0 AND s.link_generation IS NOT NULL" + scope,
            params,
        )).fetchone()


async def grant_course_proof(user_id: int, group_id: int, generation: str, course_id: int) -> bool:
    """Подтверждение относится к группе, курсу и проверенному входу."""
    version = f"{group_id}:{course_id}:{generation}"
    async with connect() as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO consents(user_id, kind, version, via) "
            "SELECT s.user_id, ?, ?, 'sdo' FROM sdo_sessions s JOIN users u USING(user_id) "
            "WHERE s.user_id=? AND u.group_id=? AND s.link_generation=? AND s.status='ok'",
            (SDO_MATERIAL_MEMBER, version, user_id, group_id, generation),
        )
        await db.commit()
        return cur.rowcount > 0


async def has_course_proof(user_id: int, group_id: int, generation: str) -> bool:
    async with connect() as db:
        return await (await db.execute(
            "SELECT 1 FROM consents WHERE user_id=? AND kind=? AND version LIKE ?",
            (user_id, SDO_MATERIAL_MEMBER, f"{group_id}:%:{generation}"),
        )).fetchone() is not None


async def revoke_course_proof(user_id: int, group_id: int, generation: str, course_id: int) -> None:
    async with connect() as db:
        await db.execute("DELETE FROM consents WHERE user_id=? AND kind=? AND version=?",
                         (user_id, SDO_MATERIAL_MEMBER, f"{group_id}:{course_id}:{generation}"))
        await db.commit()


async def connected_users(groups: set[int] | None, after: int, limit: int) -> list[int]:
    if groups is not None and not groups:
        return []
    scope = _BOUND if groups is None else "u.group_id IN (" + ",".join("?" for _ in groups) + ")"
    params = (SDO_GROUP_LINK,) if groups is None else tuple(groups)
    async with connect() as db:
        rows = await (await db.execute(
            "SELECT s.user_id FROM sdo_sessions s JOIN users u USING(user_id) "
            f"WHERE s.status='ok' AND {scope} AND s.user_id>? ORDER BY s.user_id LIMIT ?",
            (*params, after, limit),
        )).fetchall()
        return [r[0] for r in rows]


async def legacy_sources(group_id: int) -> set[str]:
    """Источники прежней выгрузки, уже видимые в этой группе."""
    async with connect() as db:
        rows = await (await db.execute(
            f"SELECT f.source FROM files f WHERE {file_scope_sql()} "
            "AND f.source LIKE 'sdo:%' AND f.source NOT LIKE 'sdo:group:%'",
            (group_id, group_id),
        )).fetchall()
        sources = {r[0] for r in rows}
        if group_id == home():
            await db.execute("CREATE TABLE IF NOT EXISTS files_skipped (source TEXT PRIMARY KEY)")
            skipped = await (await db.execute(
                "SELECT source FROM files_skipped WHERE source LIKE 'sdo:%' AND source NOT LIKE 'sdo:group:%'"
            )).fetchall()
            sources.update(r[0] for r in skipped)
        return sources


async def save_file(user_id: int, group_id: int, generation: str, *, course_id: int, source: str, title: str,
                    subject: str, ref: str, name: str, category: str, text: str,
                    pdf_lengths: str | None = None) -> int | None:
    """Публикация атомарна: смена входа/группы во время загрузки её отменяет."""
    # Большую лекцию нормализуем до BEGIN IMMEDIATE. Право на запись
    # проверяем уже под блокировкой, как и при обычной загрузке.
    digest = await asyncio.to_thread(text_hash, text) if text else None
    async with connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("CREATE TABLE IF NOT EXISTS files_skipped (source TEXT PRIMARY KEY)")
        if await (await db.execute("SELECT 1 FROM files WHERE source=? UNION SELECT 1 FROM files_skipped WHERE source=?",
                                  (source, source))).fetchone():
            return None
        older_source = source.removeprefix(f"sdo:group:{group_id}:{course_id}:")
        if await (await db.execute(f"SELECT 1 FROM files f WHERE f.source=? AND {file_scope_sql()}",
                                  (older_source, group_id, group_id))).fetchone():
            return None
        cur = await db.execute(
            "INSERT INTO files (title, subject, file_id, file_name, uploaded_by, category, source, group_id) "
            "SELECT ?, ?, ?, ?, ?, ?, ?, u.group_id FROM sdo_sessions s JOIN users u USING(user_id) "
            "JOIN consents proof ON proof.user_id=s.user_id AND proof.kind=? AND proof.version=? "
            "WHERE s.user_id=? AND u.group_id=? AND s.status='ok' AND s.link_generation=?",
            (title, subject, ref, name, user_id, category, source,
             SDO_MATERIAL_MEMBER, f"{group_id}:{course_id}:{generation}",
             user_id, group_id, generation),
        )
        if not cur.rowcount:
            return None
        if text:
            await db.execute("INSERT INTO file_text (file_id, content, char_count, extracted_at, text_hash, pdf_lengths) "
                             "VALUES (?, ?, ?, datetime('now'), ?, ?)",
                             (cur.lastrowid, text, len(text), digest, pdf_lengths))
        await db.commit()
        return cur.lastrowid

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database import groups
from database.privacy import give_consent
from kapibara.features.ai import bench, embed_bench, semantic_index, semantic_search
from kapibara.features.lectures import summary
from kapibara.features.social import ugc


async def _viewer(db):
    user_id = 222
    group_id = groups.home()
    await db.upsert_user(user_id, "student", "Студент")
    await groups.set_user_group(user_id, group_id)
    await db.save_sdo_session(user_id, "test-session")
    generation = (await db.get_sdo_session(user_id))["link_generation"]
    await give_consent(user_id, "sdo_materials_member", f"{group_id}:31:{generation}", "sdo")
    await groups.enter(user_id)
    return group_id


@pytest.mark.asyncio
async def test_group_import_is_searchable_but_excluded_from_cloud_prompts(db):
    group_id = await _viewer(db)
    private = await db.add_file("Закрытая лекция", "Курс СДО", "local:test", "sdo.pdf", 222,
                                source=f"sdo:group:{group_id}:31:sdo:203", group_id=group_id)
    ordinary = await db.add_file("Обычная лекция", "Обычный курс", "legacy", "original.pdf", 222,
                                 group_id=group_id)
    private_text = "Квантовый компьютер и сверхпроводящий резонатор. " * 120
    ordinary_text = "Квантовый компьютер и затраты на электронику. " * 120
    for fid, text in [(private, private_text), (ordinary, ordinary_text)]:
        await db.save_file_text(fid, text)
        await semantic_index.index_file(fid, text=text)

    assert await db.get_subjects_with_lecture_text() == ["Обычный курс"]
    assert await db.get_subject_lecture_context("Курс СДО") == ""
    assert "Обычная лекция" in await db.get_all_lecture_context()
    assert "резонатор" not in await db.get_all_lecture_context()
    assert {hit["file_id"] for hit in await semantic_search.search("квантовый компьютер")} == {ordinary}
    assert {hit["file_id"] for hit in await semantic_search.search("резонатор", include_sdo=True)} == {private}

    with pytest.raises(summary.NoText):
        await summary.make(private, "Закрытая лекция", "Курс СДО", 222)
    assert await ugc.item("file", private) is None
    assert (await ugc.item("file", ordinary))["id"] == ordinary
    assert {row["id"] for row in await bench._lectures()} == {ordinary}
    targets, hay = await embed_bench._sample()
    assert hay and all(title == "Обычная лекция" for _, _, title in targets + hay)

    await db.save_file_summary(private, "Про закрытый материал", 222)
    await db.save_file_text(ordinary, private_text)
    assert await db.get_file_summary(ordinary) is None
    assert ordinary not in await db.get_file_ids_with_summary()


@pytest.mark.asyncio
async def test_telegram_does_not_send_group_import_to_a_shared_chat(db, monkeypatch):
    from handlers import files, start

    group_id = await _viewer(db)
    file_id = await db.add_file("Материал СДО", "Предмет", "local:test", "private.pdf", 222,
                                source=f"sdo:group:{group_id}:31:sdo:203", group_id=group_id)
    bot, send = object(), AsyncMock()
    monkeypatch.setattr(start, "send_stored_file", send)
    cb = SimpleNamespace(
        data=f"fget:{file_id}",
        message=SimpleNamespace(chat=SimpleNamespace(id=-200, type="supergroup")),
        answer=AsyncMock(),
    )
    await files.send_file(cb, bot)
    send.assert_not_awaited()
    cb.answer.assert_awaited_once_with("Файл не найден")

    cb.message.chat = SimpleNamespace(id=222, type="private")
    await files.send_file(cb, bot)
    send.assert_awaited_once()
    assert send.await_args.args[1] == 222

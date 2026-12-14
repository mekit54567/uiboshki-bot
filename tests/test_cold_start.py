"""Первые минуты после выкладки на Amvera (17.10, /status: /api/files 36 с,
баллы СДО 35 с): список файлов не читает все тексты лекций, а индекс лекций
не начинает считать, пока все разом открывают приложение."""
import pytest


@pytest.mark.asyncio
async def test_files_with_text_use_index_not_texts(db):
    from database._conn import connect
    async with connect() as c:
        plan = await (await c.execute("EXPLAIN QUERY PLAN SELECT file_id FROM file_text WHERE char_count > 0")).fetchall()
    assert "COVERING INDEX idx_file_text_chars" in " ".join(str(r[-1]) for r in plan)


def test_first_index_pass_waits_after_start():
    from kapibara.jobs import scheduler
    assert scheduler.INDEX_FIRST_DELAY >= 10


@pytest.mark.parametrize(("provider", "precompute", "minutes"), [
    ("rubert-mini-frida", "", 10),
    ("local:rubert-mini-frida", "rubert-tiny-turbo", 10),
    ("rubert-mini-frida", "gemini", 20),
    ("gemini", "rubert-mini-frida", 20),
])
def test_index_interval_limits_frequency_and_overlap(monkeypatch, provider, precompute, minutes):
    from kapibara.jobs import scheduler

    monkeypatch.setenv("EMBED_PROVIDER", provider)
    monkeypatch.setenv("EMBED_PRECOMPUTE", precompute)
    jobs = scheduler.start_scheduler(None).get_jobs()
    (job,) = (job for job in jobs if job.func.__name__ == "index_lectures")
    assert job.trigger.interval.total_seconds() == minutes * 60
    assert job.max_instances == 1 and job.coalesce is True

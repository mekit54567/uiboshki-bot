"""Своя модель векторов не отнимает процессор у ответов (17.10, Amvera: проход
раз в 20 минут — троттлинг CPU до 90%, ответы по 10–60 с): пачки по
LOCAL_BATCH, после каждой отдых втрое дольше счёта, проход ограничен по
времени. Gemini — как было: пачки по 64 без отдыха."""
import os

import pytest

from kapibara.features.ai import semantic_index as si
from tests.test_semantic_search import embed  # noqa: F401 — фикстура


async def _fill(db, n):
    fid = await db.add_file("Лекция 1", "Анализ данных", "tg1", "л1.txt", 1)
    await db.save_file_text(fid, "текст")
    await si.index_file(fid, None, "л1.txt", text="\n\n".join(f"кусок {i} про анализ " * 60 for i in range(n)))


@pytest.mark.asyncio
async def test_local_model_rests_between_small_batches(db, embed, monkeypatch):  # noqa: F811
    from kapibara.features.ai import embedder
    from kapibara.features.ai import local_embed
    await _fill(db, 40)
    sizes, sleeps, clock = [], [], [0.0]

    async def fake_local(key, texts, query=False):
        sizes.append(len(texts))
        clock[0] += 2.0                      # счёт пачки — 2 с
        return [[1.0] + [0.0] * 311 for _ in texts]

    async def no_download(key):
        return ""

    async def fake_sleep(s):
        sleeps.append(s)
        clock[0] += s

    monkeypatch.setenv("EMBED_PROVIDER", "rubert-mini-frida")
    monkeypatch.setattr(local_embed, "embed", fake_local)
    monkeypatch.setattr(local_embed, "download", no_download)
    monkeypatch.setattr(si.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(si.time, "monotonic", lambda: clock[0])
    assert embedder.provider() == "rubert-mini-frida"

    done = await si.embed_pending(pause=0)
    assert done > si.LOCAL_BATCH and max(sizes) <= si.LOCAL_BATCH
    assert sleeps and all(s == pytest.approx(si.LOCAL_REST * 2.0) for s in sleeps)

    # проход ограничен по времени: 2 с счёта + 6 с отдыха на пачку
    monkeypatch.setattr(si, "LOCAL_BUDGET", 20)
    await _fill(db, 40)
    sizes.clear()
    await si.embed_pending(pause=0)
    assert len(sizes) == 3                   # 0, 8, 16 с — дальше бюджет кончился


@pytest.mark.asyncio
async def test_gemini_keeps_big_batches_without_rest(db, embed, monkeypatch):  # noqa: F811
    await _fill(db, 10)
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(si.asyncio, "sleep", fake_sleep)
    assert await si.embed_pending(pause=0) > 0
    assert sleeps == []


@pytest.mark.parametrize("reserved", [False, True])
async def test_index_pace_uses_a_confirmed_cpu_reserve(db, monkeypatch, reserved):
    from kapibara.features.ai import local_embed

    monkeypatch.setenv("EMBED_PROVIDER", "rubert-mini-frida")
    await _fill(db, 100)
    sleeps, clock = [], [0.0]

    async def fake_local(key, texts, query=False):
        clock[0] += 2
        return [[1.0] + [0.0] * 311 for _ in texts]

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    # Резерв появляется после инициализации потока при первой пачке.
    monkeypatch.setattr(local_embed, "has_cpu_reserve", lambda: reserved and clock[0] > 0)
    monkeypatch.setattr(local_embed, "embed", fake_local)
    monkeypatch.setattr(si, "EMBED_BATCH", 32)
    monkeypatch.setattr(si, "LOCAL_BATCH", 8)
    monkeypatch.setattr(si.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(si.asyncio, "sleep", fake_sleep)

    count = await si.embed_pending(1, p="rubert-mini-frida", reserved_cpu=True)
    expected_count, expected_rest = (64, 2.0) if reserved else (32, 6.0)
    assert count == expected_count
    assert sleeps == [expected_rest] * (expected_count // si.LOCAL_BATCH)


async def test_paused_index_finishes_and_resumes_after_the_saved_batch(db, monkeypatch):
    from kapibara.features.ai import local_embed

    calls, sleeps = [], []

    async def fake_local(key, texts, query=False):
        calls.extend(texts)
        return [[1.0] + [0.0] * 311 for _ in texts]

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setenv("EMBED_PROVIDER", "rubert-mini-frida")
    monkeypatch.delenv("EMBED_PRECOMPUTE", raising=False)
    monkeypatch.setattr(local_embed, "embed", fake_local)
    monkeypatch.setattr(si, "LOCAL_BATCH", 8)
    monkeypatch.setattr(si.asyncio, "sleep", fake_sleep)
    await _fill(db, 20)

    paused = await si.index_pending(None, should_stop=lambda: bool(calls))
    assert paused["new_vectors"] == paused["embedded"] == si.LOCAL_BATCH
    assert paused["chunks"] > paused["embedded"]
    assert not sleeps
    first_batch = set(calls)
    calls.clear()

    resumed = await si.index_pending(None)
    assert not first_batch.intersection(calls)
    assert resumed["new_vectors"] == paused["chunks"] - paused["embedded"]
    assert resumed["embedded"] == paused["chunks"]


@pytest.mark.parametrize(("quota", "cpus", "expected"), [
    ("max 100000", {0, 1, 14, 15}, True),
    ("max 100000", {1, 15}, False),
    ("140000 100000", {0, 1, 14, 15}, False),
])
def test_pin_worker_requires_another_physical_core(tmp_path, monkeypatch, quota, cpus, expected):
    from kapibara.features.ai import local_embed

    quota_path = tmp_path / "cpu.max"
    quota_path.write_text(quota)
    topology = tmp_path / "cpu15/topology"
    topology.mkdir(parents=True)
    (topology / "thread_siblings").write_text("00000000,00008002\n")
    worker = set(cpus)

    def set_worker(pid, choice):
        assert pid == 0
        worker.clear()
        worker.update(choice)

    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        monkeypatch.setenv(name, "1")
    monkeypatch.delenv("OPENBLAS_DEFAULT_NUM_THREADS", raising=False)
    monkeypatch.setenv("TOKENIZERS_PARALLELISM", "false")
    monkeypatch.setattr(local_embed, "_CPU_MAX", quota_path)
    monkeypatch.setattr(local_embed, "_CPU_TOPOLOGY", tmp_path)
    monkeypatch.setattr(local_embed, "_worker_siblings", 0)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: worker if pid == 0 else cpus)
    monkeypatch.setattr(os, "sched_setaffinity", set_worker)

    local_embed._pin_worker()

    assert worker == ({1} if expected else cpus)
    assert local_embed.has_cpu_reserve() is expected
    if expected:
        assert cpus == {0, 1, 14, 15}
        for remaining_core in ({0, 14}, {1, 15}):
            cpus.clear()
            cpus.update(remaining_core)
            assert not local_embed.has_cpu_reserve()


@pytest.mark.asyncio
async def test_local_model_runs_in_low_priority_thread(monkeypatch):
    from kapibara.features.ai import local_embed
    seen = []
    monkeypatch.setattr(local_embed, "_pool", None)
    monkeypatch.setattr(local_embed, "_encode_sync", lambda key, texts: seen.append(os.getpriority(os.PRIO_PROCESS, 0)) or [[0.0]])

    async def no_download(key):
        return ""

    monkeypatch.setattr(local_embed, "download", no_download)
    key = next(iter(local_embed.MODELS))
    assert await local_embed.embed(key, ["текст"]) == [[0.0]]
    assert seen == [local_embed.NICE]                       # поток модели — nice 19
    assert os.getpriority(os.PRIO_PROCESS, 0) != local_embed.NICE  # остальной процесс — как был
    local_embed._pool.shutdown()

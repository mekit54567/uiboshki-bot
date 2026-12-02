import asyncio
import json
import socket
import sys
import time
from datetime import UTC, datetime

import aiosqlite
import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetMe, GetUpdates
from aiogram.types import Chat, Message, Update, User
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from database import _conn
from kapibara.core.tasks import spawn
from kapibara.jobs.scheduler import DrainableExecutor
from kapibara.ops.lifecycle import Lifecycle, LocalControl, PollRequests


class Session(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = asyncio.Queue()

    async def close(self):
        pass

    async def stream_content(self, url, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Test")
        assert isinstance(method, GetUpdates)
        result = asyncio.get_running_loop().create_future()
        self.requests.put_nowait((method.model_copy(), result))
        return await result

    async def next_poll(self):
        return await asyncio.wait_for(self.requests.get(), 3)


def update(update_id):
    message = Message(message_id=update_id, date=0, chat=Chat(id=1, type="private"), text="test")
    return Update(update_id=update_id, message=message)


@pytest.fixture
def runtime():
    dispatcher = Dispatcher()
    session = Session()
    bot = Bot(token="123456:TEST-TOKEN", session=session)
    polling = PollRequests(dispatcher._handle_update_tasks)
    session.middleware(polling)
    executor = DrainableExecutor()
    scheduler = AsyncIOScheduler(executors={"default": executor})
    lifecycle = Lifecycle(polling, scheduler, executor.wait_idle, "a" * 40)
    return dispatcher, bot, session, scheduler, lifecycle


async def start_dispatcher(dispatcher, bot):
    return asyncio.create_task(dispatcher.start_polling(bot, handle_signals=False, close_bot_session=False))


async def cleanup(dispatcher, polling_task, scheduler, lifecycle):
    lifecycle.resume()
    await asyncio.wait_for(dispatcher.stop_polling(), 3)
    await polling_task
    handlers = dispatcher._handle_update_tasks
    if handlers:
        await asyncio.wait_for(asyncio.wait(handlers), 3)
    scheduler.shutdown()


@pytest.mark.asyncio
async def test_real_dispatcher_drains_requests_jobs_and_nested_db_writes(runtime, tmp_path, monkeypatch):
    dispatcher, bot, session, scheduler, lifecycle = runtime
    started_http, started_tg, started_job, started_db = (asyncio.Event() for _ in range(4))
    release_http, release_tg, release_job, release_db = (asyncio.Event() for _ in range(4))
    seen = []
    path = tmp_path / "drain.db"
    monkeypatch.setattr(_conn, "DATABASE_PATH", str(path))
    monkeypatch.setattr(_conn, "WAIT", False)
    async with aiosqlite.connect(path) as db:
        await db.execute("CREATE TABLE fixture (value TEXT)")

    async def write():
        started_db.set()
        await release_db.wait()
        async with _conn.connect() as db:
            await db.execute("INSERT INTO fixture VALUES ('finished')")
            await db.commit()

    @dispatcher.message()
    async def telegram(message):
        seen.append(message.message_id)
        started_tg.set()
        await release_tg.wait()

    async def job():
        started_job.set()
        await release_job.wait()

        async def detached():
            await _conn.write_later(write())

        spawn(detached(), name="test_child")

    async def streaming(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"start", "more_body": True})
        started_http.set()
        await release_http.wait()
        await send({"type": "http.response.body", "body": b"finish"})

    scheduler.add_job(job, "date", run_date=datetime.now(UTC))
    scheduler.start()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=lifecycle.wrap_http(streaming)),
                               base_url="http://test")
    async with client:
        http_task = asyncio.create_task(client.get("/in-progress"))
        polling_task = await start_dispatcher(dispatcher, bot)
        try:
            method, response = await session.next_poll()
            assert lifecycle.status()["polling"] == "unknown_or_down"  # GetMe and request start are insufficient.
            response.set_result([update(10)])
            method, response = await session.next_poll()
            assert method.offset == 11
            assert lifecycle.status()["polling"] == "ok"
            await asyncio.wait_for(asyncio.gather(started_http.wait(), started_tg.wait(), started_job.wait()), 3)

            lifecycle.quiesce()
            assert lifecycle.status()["polling"] == "unknown_or_down"
            assert lifecycle.status()["http_requests"] == lifecycle.status()["telegram_handlers"] == 1
            denied = await client.post("/new-request")
            assert denied.status_code == 503 and denied.headers["retry-after"] == "60"
            response.set_result([update(11)])  # Arrived after the gate closed, remains in Telegram.

            release_tg.set()
            await asyncio.wait_for(lifecycle.polling.parked.wait(), 3)
            assert seen == [10] and session.requests.empty()
            assert lifecycle.status()["phase"] == "draining"  # Streaming response and job are active.
            release_http.set()
            assert (await asyncio.wait_for(http_task, 3)).content == b"startfinish"
            assert lifecycle.status()["phase"] == "draining"
            release_job.set()
            await asyncio.wait_for(started_db.wait(), 3)
            assert lifecycle.status()["phase"] == "draining"
            release_db.set()
            await asyncio.wait_for(lifecycle.drained.wait(), 3)
            assert lifecycle.status()["phase"] == "drained"
            async with aiosqlite.connect(path) as db, db.execute("SELECT value FROM fixture") as cursor:
                assert await cursor.fetchall() == [("finished",)]

            lifecycle.resume()
            method, response = await session.next_poll()
            assert lifecycle.status()["polling"] == "unknown_or_down"
            assert method.offset == 11
            response.set_result([update(11)])
            method, _ = await session.next_poll()
            assert method.offset == 12
            assert lifecycle.status()["polling"] == "ok"
        finally:
            for event in (release_http, release_tg, release_job, release_db):
                event.set()
            await cleanup(dispatcher, polling_task, scheduler, lifecycle)
    assert seen == [10, 11]


@pytest.mark.asyncio
async def test_failed_poll_ack_is_retried_after_last_handler(runtime):
    dispatcher, bot, session, scheduler, lifecycle = runtime
    entered, finish = asyncio.Event(), asyncio.Event()

    @dispatcher.message()
    async def telegram(message):
        entered.set()
        await finish.wait()

    scheduler.start()
    task = await start_dispatcher(dispatcher, bot)
    try:
        _, response = await session.next_poll()
        response.set_result([update(20)])
        method, response = await session.next_poll()
        assert method.offset == 21
        await asyncio.wait_for(entered.wait(), 3)
        lifecycle.quiesce()
        response.set_exception(TelegramNetworkError(method=method, message="synthetic failure"))
        await asyncio.sleep(0)
        assert lifecycle.status()["polling"] == "unknown_or_down" and session.requests.empty()
        finish.set()
        confirmation, response = await session.next_poll()
        assert confirmation.offset == 21 and confirmation.limit == 1 and confirmation.timeout == 0
        response.set_result([update(21)])
        await asyncio.wait_for(lifecycle.drained.wait(), 3)
        assert session.requests.empty()
        lifecycle.resume()
        method, _ = await session.next_poll()
        assert method.offset == 21 and method.timeout > 0
    finally:
        finish.set()
        await cleanup(dispatcher, task, scheduler, lifecycle)


@pytest.mark.asyncio
async def test_resume_while_handler_is_still_running(runtime, monkeypatch):
    dispatcher, bot, session, scheduler, lifecycle = runtime
    entered, finish = asyncio.Event(), asyncio.Event()

    @dispatcher.message()
    async def telegram(message):
        entered.set()
        await finish.wait()

    scheduler.start()
    task = await start_dispatcher(dispatcher, bot)
    try:
        _, response = await session.next_poll()
        response.set_result([update(30)])
        _, in_flight = await session.next_poll()
        await asyncio.wait_for(entered.wait(), 3)
        monkeypatch.setattr(lifecycle.polling, "last_success", time.monotonic() - 61)
        assert lifecycle.status()["polling"] == "unknown_or_down"
        lifecycle.quiesce()
        in_flight.set_result([])
        await asyncio.sleep(0)
        lifecycle.resume()
        assert lifecycle.status()["polling"] == "unknown_or_down"
        _, response = await session.next_poll()
        response.set_result([])
        method, response = await session.next_poll()
        assert lifecycle.status()["polling"] == "ok"
        assert lifecycle.status()["telegram_handlers"] == 1 and not lifecycle.drained.is_set()
        response.set_exception(TelegramNetworkError(method=method, message="synthetic failure"))
        await asyncio.sleep(0)
        assert lifecycle.status()["polling"] == "unknown_or_down"
    finally:
        finish.set()
        await cleanup(dispatcher, task, scheduler, lifecycle)


@pytest.mark.skipif(sys.platform != "linux", reason="Docker lifecycle socket on Linux")
@pytest.mark.asyncio
async def test_private_cli_reclaims_stale_socket_but_cannot_replace_live_one(runtime, tmp_path, monkeypatch):
    _, _, _, _, lifecycle = runtime
    socket_dir = tmp_path / "run"
    socket_dir.mkdir(mode=0o700)
    socket_path = socket_dir / "control.sock"
    monkeypatch.setenv("CAPYBARA_STATUS_SOCKET", str(socket_path))
    with socket.socket(socket.AF_UNIX) as old:
        old.bind(str(socket_path))
    control = LocalControl(lifecycle)
    peer = LocalControl(lifecycle)
    await control.start()
    try:
        assert socket_path.stat().st_mode & 0o777 == 0o600
        with pytest.raises(BlockingIOError):
            await peer.start()
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "kapibara.ops.lifecycle", "status",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
        assert process.returncode == 0, stderr
        status = json.loads(stdout)
        assert status["version"] == 1 and status["commit"] == "a" * 40
    finally:
        await peer.close()
        await control.close()
    assert not socket_path.exists()

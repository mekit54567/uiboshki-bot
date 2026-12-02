"""Локальная координация остановки бота, сайта и фоновых задач."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import socket
import stat
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.methods import GetUpdates
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from kapibara.core.errors import aside
from kapibara.core.tasks import spawn, wait_idle

VERSION = 1
SOCKET_PATH = "/tmp/capybara-lifecycle/control.sock"
POLLING_TIMEOUT = 30
REQUEST_TIMEOUT = 45
MAX_POLL_AGE = 60
logger = logging.getLogger(__name__)


class PollRequests(BaseRequestMiddleware):
    def __init__(self, handlers: set[asyncio.Task]):
        # Aiogram 3.13 учитывает задачи до первого вызова middleware хендлера.
        self.handlers = handlers
        self.running = asyncio.Event()
        self.running.set()
        self.parked = asyncio.Event()
        self.confirmed: int | None = None
        self.last_success: float | None = None
        self.generation = 0

    def pause(self) -> None:
        self.generation += 1
        self.running.clear()
        self.parked.clear()
        self.last_success = None

    def resume(self) -> None:
        self.parked.clear()
        self.running.set()

    async def _wait_handlers(self, resumed: asyncio.Task) -> None:
        while not resumed.done():
            pending = {task for task in self.handlers if not task.done()}
            if not pending:
                break
            await asyncio.wait(pending | {resumed}, return_when=asyncio.FIRST_COMPLETED)

    async def __call__(self, make_request, bot, method):
        if not isinstance(method, GetUpdates):
            return await make_request(bot, method)

        # Вход сюда означает, что Dispatcher создал задачи для всей принятой пачки
        # и вычислил следующий offset. Пауза не режет ответ посередине.
        while not self.running.is_set():
            resumed = asyncio.create_task(self.running.wait())
            try:
                await self._wait_handlers(resumed)
                if self.running.is_set():
                    continue
                if self.confirmed != method.offset:
                    # Подтверждаем законченную пачку, но ответ с новыми updates
                    # оставляем в очереди Telegram (следующий offset его не учитывает).
                    acknowledgement = method.model_copy(update={"timeout": 0, "limit": 1})
                    async with asyncio.timeout(8):
                        await make_request(bot, acknowledgement)
                    self.confirmed = method.offset
                if not self.running.is_set():
                    self.parked.set()
                    await resumed
            finally:
                resumed.cancel()

        generation = self.generation
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                updates = await make_request(bot, method)
        finally:
            # Отказ сети/Telegram или отмена не продлевают сигнал готовности.
            if generation == self.generation:
                self.last_success = None
        self.confirmed = method.offset
        if generation == self.generation:
            self.last_success = time.monotonic()
        if not self.running.is_set():
            # Пауза началась в ходе запроса. Telegram получил только предыдущий
            # offset, поэтому новые updates можно оставить ему до возобновления.
            return []
        return updates

    def age(self) -> float | None:
        return None if self.last_success is None else time.monotonic() - self.last_success


class Scheduler(Protocol):
    def pause(self) -> None: ...
    def resume(self) -> None: ...


class Lifecycle:
    def __init__(self, polling: PollRequests, scheduler: Scheduler,
                 wait_jobs: Callable[[], Awaitable[None]], commit: str | None):
        self.polling = polling
        self.scheduler = scheduler
        self.wait_jobs = wait_jobs
        self.commit = commit
        self.phase = "running"
        self.http_active = 0
        self.http_idle = asyncio.Event()
        self.http_idle.set()
        self.drained = asyncio.Event()
        self.stopping = False
        self._drain_task: asyncio.Task | None = None

    def status(self) -> dict:
        age = self.polling.age()
        return {
            "version": VERSION,
            "commit": self.commit,
            "phase": self.phase,
            "polling": "ok" if self.phase == "running" and age is not None and age < MAX_POLL_AGE else "unknown_or_down",
            "last_success_age_seconds": age,
            "http_requests": self.http_active,
            "telegram_handlers": sum(not task.done() for task in self.polling.handlers),
        }

    def quiesce(self) -> None:
        if self.phase != "running":
            return
        self.phase = "draining"  # закрывает HTTP до следующего переключения цикла
        self.scheduler.pause()
        self.polling.pause()
        self._drain_task = asyncio.create_task(self._finish_draining())

    async def _finish_draining(self) -> None:
        with aside(logger, "Не удалось завершить подготовку к остановке"):
            await self.polling.parked.wait()
            await self._wait_work()
            self.phase = "drained"
            self.drained.set()

    async def _wait_work(self) -> None:
        from database.service import flush_events

        await self.http_idle.wait()
        await self.wait_jobs()
        await wait_idle()
        await asyncio.shield(spawn(flush_events(), name="final_stats_flush"))

    async def finish_after_polling(self) -> None:
        """При ошибке polling завершить работу без подтверждения для updater."""
        self.stopping = True
        self.quiesce()
        if self.drained.is_set():
            return
        if self._drain_task is not None:
            self._drain_task.cancel()
            await asyncio.gather(self._drain_task, return_exceptions=True)
        if pending := {task for task in self.polling.handlers if not task.done()}:
            await asyncio.wait(pending)
        with aside(logger, "Не удалось завершить фоновые операции перед выходом"):
            await self._wait_work()

    def resume(self) -> None:
        if self.stopping or self.phase == "running":
            return
        if self._drain_task is not None:
            self._drain_task.cancel()
        self.drained.clear()
        self.polling.resume()
        self.scheduler.resume()
        self.phase = "running"

    def wrap_http(self, app: ASGIApp) -> ASGIApp:
        async def guarded(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            if self.phase != "running":
                await Response(status_code=503, headers={"Retry-After": "60", "Cache-Control": "no-store"})(
                    scope, receive, send,
                )
                return
            self.http_active += 1
            self.http_idle.clear()
            try:
                await app(scope, receive, send)
            finally:
                self.http_active -= 1
                if not self.http_active:
                    self.http_idle.set()

        return guarded


def _socket_path() -> Path:
    return Path(os.getenv("CAPYBARA_STATUS_SOCKET", SOCKET_PATH))


def _unlink(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


class LocalControl:
    def __init__(self, lifecycle: Lifecycle):
        self.commands = {"quiesce": lifecycle.quiesce, "resume": lifecycle.resume}
        self.lifecycle = lifecycle
        self.server: asyncio.Server | None = None
        self.lock_fd: int | None = None
        self.socket_path: Path | None = None

    def _bind(self, path: Path) -> socket.socket:
        if sys.platform != "linux":
            raise OSError("lifecycle control requires Linux")
        import fcntl

        if not path.is_absolute():
            raise ValueError("lifecycle socket path must be absolute")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        directory = path.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
            raise PermissionError("lifecycle socket requires a private directory owned by the process")

        with contextlib.ExitStack() as cleanup:
            lock_fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
            cleanup.callback(os.close, lock_fd)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # У того же Docker-container возможен restart после SIGKILL.
            # Только владелец flock может убрать старый сокет нашего сервера.
            with contextlib.suppress(FileNotFoundError):
                stale = path.lstat()
                if not stat.S_ISSOCK(stale.st_mode) or stale.st_uid != os.geteuid():
                    raise PermissionError("unexpected file at lifecycle socket path")
                path.unlink()
            sock = cleanup.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            sock.bind(str(path))
            cleanup.callback(_unlink, path)
            os.chmod(path, 0o600)
            sock.listen(8)
            sock.setblocking(False)
            cleanup.pop_all()
        self.lock_fd = lock_fd
        self.socket_path = path
        return sock

    async def start(self) -> None:
        if sys.platform != "linux":
            raise OSError("lifecycle control requires Linux")
        sock = self._bind(_socket_path())
        try:
            self.server = await asyncio.start_unix_server(self._reply, sock=sock, limit=128)
        finally:
            if self.server is None:
                sock.close()
                await self.close()

    async def _reply(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(3):
                command = (await reader.readline()).decode("ascii").strip()
                if action := self.commands.get(command):
                    action()
                payload = self.lifecycle.status() if command == "status" or action else {"error": "unknown command"}
                writer.write((json.dumps(payload) + "\n").encode("ascii"))
                await writer.drain()
        except (OSError, ValueError):
            logger.debug("lifecycle client disconnected", exc_info=True)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        try:
            if self.socket_path is not None:
                _unlink(self.socket_path)
                self.socket_path = None
        finally:
            if self.lock_fd is not None:
                os.close(self.lock_fd)
                self.lock_fd = None


def _cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=str(VERSION))
    parser.add_argument("command", choices=("status", "quiesce", "resume"))
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.exit(1, "Lifecycle control requires Linux\n")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(4)
            sock.connect(str(_socket_path()))
            sock.sendall(f"{args.command}\n".encode("ascii"))
            with sock.makefile("rb") as response:
                status = json.loads(response.readline(4096))
        if status.get("version") != VERSION:
            parser.exit(1, "Invalid lifecycle response\n")
    except (OSError, ValueError, AttributeError) as exc:
        parser.exit(1, f"Lifecycle unavailable: {type(exc).__name__}\n")
    print(json.dumps(status))


if __name__ == "__main__":
    _cli()

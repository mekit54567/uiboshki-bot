"""Закрытое хранилище файлов курсов рядом с базой на постоянном томе."""

import asyncio
import os
import re
import secrets
import stat
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

from database import _conn

REF_PREFIX = "local:"
DIRECTORY = "course-materials"
MAX_BYTES = 45 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
_REF = re.compile(r"local:([0-9a-f]{64})")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class TooBig(ValueError):
    """Файл превышает лимит текущей операции."""


def is_local(ref: str) -> bool:
    return ref.startswith(REF_PREFIX)


def _name(ref: str) -> str:
    match = _REF.fullmatch(ref)
    if not match:
        raise FileNotFoundError("Файл не найден")
    return match[1]


@contextmanager
def _directory(create: bool = False):
    parent = os.open(Path(_conn.DATABASE_PATH).parent, _DIRECTORY_FLAGS)
    try:
        if create:
            with suppress(FileExistsError):
                os.mkdir(DIRECTORY, mode=0o700, dir_fd=parent)
        fd = os.open(DIRECTORY, _DIRECTORY_FLAGS, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("Каталог материалов должен быть доступен только владельцу")
        yield fd
    finally:
        os.close(fd)


def _save(data: bytes) -> str:
    if len(data) > MAX_BYTES:
        raise TooBig("Файл превышает лимит хранилища")
    key = secrets.token_hex(32)
    temporary = f".{key}.tmp"
    with _directory(create=True) as directory:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            os.link(temporary, key, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=directory)
        try:
            os.fsync(directory)
        except OSError:
            os.unlink(key, dir_fd=directory)
            raise
    return REF_PREFIX + key


async def save(data: bytes) -> str:
    """Записать файл целиком до передачи идентификатора в базу."""
    return await asyncio.to_thread(_save, data)


def open_file(ref: str) -> BinaryIO:
    """Открыть файл для потоковой отдачи. Дескриптор закрывает вызывающий."""
    name = _name(ref)
    with _directory() as directory:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise FileNotFoundError("Файл не найден")
        return os.fdopen(fd, "rb")
    except (OSError, ValueError):
        os.close(fd)
        raise


def _read(ref: str, limit: int) -> bytes:
    with open_file(ref) as source:
        size = os.fstat(source.fileno()).st_size
        if size > limit:
            raise TooBig("Файл превышает лимит просмотра")
        data = source.read(size + 1)
        if len(data) != size:
            raise OSError("Размер файла изменился во время чтения")
        return data


async def read(ref: str, *, limit: int = MAX_BYTES) -> bytes:
    return await asyncio.to_thread(_read, ref, limit)


def _remove(ref: str) -> None:
    name = _name(ref)
    with suppress(FileNotFoundError), _directory() as directory:
        os.unlink(name, dir_fd=directory)


async def remove(ref: str) -> None:
    await asyncio.to_thread(_remove, ref)

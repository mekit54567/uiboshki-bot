"""Какая сборка сервера работает: коммит, PR, время сборки и запуска
(/api/meta и шапка /status). Переехало из webapp/routes/meta.py (03.11):
/status (ops/health) брал это из веб-слоя, и импорт снизу вверх сцеплял
модули в клубок."""
import contextlib
import json
import re
import time
from functools import lru_cache
from pathlib import Path

BUILD_INFO = Path(__file__).resolve().parents[2] / "build-info.json"   # пишет deploy/timeweb/update.sh
STARTED = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_metadata() -> dict:
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(BUILD_INFO.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return {}


def full_commit() -> str | None:
    commit = _read_metadata().get("full_commit")
    return commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) else None


@lru_cache(maxsize=1)
def build_info() -> dict:
    """Какая сборка работает (Никита 23.10: версия теперь раз в ~10 PR, а
    видеть, что сервер обновился, нужно после каждого мержа): короткий хеш
    коммита, номер последнего смерженного PR, когда собрано и запущено."""
    info = {"commit": "", "commit_time": "", "pr": None, "built": ""}
    data = _read_metadata()
    info.update({k: data[k] for k in info if k in data})
    return {**info, "started": STARTED}

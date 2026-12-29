"""
Общий конфиг pytest для всего репозитория.

ВАЖНО: BOT_TOKEN/STAROSTA_ID/GROUP_CHAT_ID читаются config.py на уровне
модуля в момент первого импорта — поэтому они выставлены здесь, до того как
любой тестовый файл успеет сделать `import database` / `import config` /
`from handlers...`. os.environ.setdefault — чтобы не перетирать реальные
значения, если тесты вдруг запустят с уже настроенным окружением (CI).
"""
import os
import sys
import pathlib

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-NOT-REAL-AAAAAAAAAAAAAAAAAAA")
os.environ.setdefault("STAROSTA_ID", "111")
os.environ.setdefault("GROUP_CHAT_ID", "0")
os.environ.setdefault("DATABASE_PATH", "test_default.db")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import pytest
import pytest_asyncio

STAROSTA_ID = int(os.environ["STAROSTA_ID"])


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    """Чистая временная SQLite-база на каждый тест — реальная init_db()
    со всеми таблицами и миграциями, не мок. Возвращает сам модуль database,
    чтобы тесты вызывали database.add_deadline(...) и т.д. как в проде."""
    import database
    db_path = str(tmp_path / "test.db")
    monkeypatch.setattr(database, "DATABASE_PATH", db_path)
    await database.init_db()
    return database


@pytest.fixture(autouse=True)
def _write_through(monkeypatch):
    """События /stats пишутся пачкой раз в 10 с, а users — не чаще раза в
    10 минут (Amvera, v5.89.7), отметки «заходил» — в фоне (v5.89.20); в
    тестах — сразу, как раньше. Свои тесты на это — test_db_writes.py."""
    import database._conn
    import database.service
    import database.users
    monkeypatch.setattr(database._conn, "WAIT", True)
    monkeypatch.setattr(database.service, "EVENT_FLUSH_SECONDS", 0)
    monkeypatch.setattr(database.users, "UPSERT_EVERY", 0)


@pytest.fixture(autouse=True)
def _sdo_breaker_reset():
    """Предохранитель СДО (sdo_net) — свой в каждом тесте: тест, где СДО «не
    отвечает», не должен ронять соседей."""
    from kapibara.features.sdo import net as sdo_net
    sdo_net.reset()
    yield
    sdo_net.reset()


@pytest.fixture(autouse=True)
def _no_group_link_network(monkeypatch):
    from kapibara.features.sdo import group_link

    async def no_group(cookie):
        return None

    monkeypatch.setattr(group_link, "resolve", no_group)


@pytest.fixture(autouse=True)
def _no_schedule_network(monkeypatch):
    """Кнопки предметов (/solve, /upload) строятся из расписания группы —
    в тестах без сети: иначе каждый такой тест ходил бы за ical МИРЭА."""
    from kapibara.features.schedule import parser as schedule_parser

    async def no_subjects(*args, **kwargs):
        return []

    monkeypatch.setattr(schedule_parser, "get_group_subjects", no_subjects)


@pytest.fixture(autouse=True)
def _no_sdo_calendar_network(monkeypatch):
    """Синк дедлайнов СДО сначала идёт в календарь по AJAX; в тестах без
    сети — как будто AJAX недоступен, и работает запасной путь (страница
    «Предстоящие», её тесты подменяют fetch_upcoming_html). Сам календарь —
    tests/test_sdo_calendar.py."""
    from kapibara.features.sdo import parser as sdo_parser

    async def unavailable(*_):
        return None

    monkeypatch.setattr(sdo_parser, "fetch_calendar_deadlines", unavailable)


@pytest.fixture(autouse=True)
def _fixed_semester(monkeypatch):
    """В тестах метка «[I.26-27]» — нынешний семестр, как в живых данных
    26.09.2026, иначе с февраля 2027 они бы считались прошлым семестром и
    тесты синка СДО упали бы сами собой. Явная дата — по-прежнему своя."""
    from datetime import date
    from kapibara.features.sdo import courses as sdo_courses
    real = sdo_courses.current_semester_tag
    monkeypatch.setattr(sdo_courses, "current_semester_tag", lambda today=None: real(today or date(2026, 9, 26)))
    # сроки работ ТК (срок прошёл / 15 дней ждём оценку) — от той же даты
    from datetime import datetime
    from kapibara.features.sdo import gradebook
    monkeypatch.setattr(gradebook, "_now_msk", lambda: datetime(2026, 9, 26, 12, 0))


@pytest.fixture(autouse=True)
def _ordinary_study_day(monkeypatch):
    """Дата только для решения о паузе. Пограничные тесты задают время отдельно."""
    from datetime import datetime
    from kapibara.core.utils import TZ
    from kapibara.features.notifications import study_break

    monkeypatch.setattr(study_break, "now", lambda: datetime(2026, 9, 26, 12, 0, tzinfo=TZ))


def pytest_configure(config):
    config.addinivalue_line("markers", "consent_real: настоящая проверка согласия (privacy.blocked)")


@pytest.fixture(autouse=True)
def _no_plus_welcome(monkeypatch):
    """Приветствие «Капибары+» при первом заходе (plus_welcome) шлёт лишнее
    сообщение — в чужих тестах оно мешало бы считать ответы; своё —
    tests/test_grant.py."""
    from kapibara.features.billing import welcome as plus_welcome
    monkeypatch.setattr(plus_welcome, "AUTO", False)
    plus_welcome._checked.clear()


@pytest.fixture(autouse=True)
def _consent_given(request, monkeypatch):
    """152-ФЗ: без согласия бот и API закрыты (privacy.blocked). Тесты
    остального ходят от имени тех, кто согласие дал; сама блокировка —
    tests/test_privacy.py (метка consent_real)."""
    from kapibara.features.privacy import privacy
    privacy._given.clear()
    privacy._open.clear()
    if "consent_real" in request.keywords:
        return

    async def never(user_id):
        return False

    async def by_one(user_ids):        # рейтинг проверяет всех сразу — через тот же blocked (его подменяют)
        return {u for u in user_ids if await privacy.blocked(u)}
    monkeypatch.setattr(privacy, "blocked", never)
    monkeypatch.setattr(privacy, "blocked_ids", by_one)


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    """Счётчики ratelimit живут в памяти процесса — между тестами сбрасываем,
    иначе один тест на лимит (21 дедлайн подряд) роняет соседние с 429."""
    from kapibara.features.schedule import mirea_api as mirea_schedule_api
    from kapibara.core import ratelimit
    ratelimit.reset()
    mirea_schedule_api.reset_ical_cache()       # кэш чужих календарей — тоже в памяти процесса
    from kapibara.features.ai import gemini as gemini_solver
    gemini_solver._primary_rest_until = 0.0     # «основная модель отдыхает» после 429 — между тестами не тащим
    gemini_solver._missing.clear()              # и пропавшие запасные
    spare, main = gemini_solver.AI_SPARE_MODEL, gemini_solver.AI_MAIN
    gemini_solver.AI_SPARE_MODEL = ""           # запасная через OpenRouter — только где тест её включил
    gemini_solver.AI_MAIN = "gemini"            # Ling основной — тоже (test_ling_main_for_own_group)
    yield
    gemini_solver.AI_SPARE_MODEL, gemini_solver.AI_MAIN = spare, main
    ratelimit.reset()
    mirea_schedule_api.reset_ical_cache()

"""Разовая пауза в учебных рассылках. Сроки и предпочтения не меняются."""

from datetime import datetime

from kapibara.core.utils import TZ

START = datetime(2026, 12, 30, tzinfo=TZ)
END = datetime(2027, 1, 8, tzinfo=TZ)
CARD_KIND = "newyear27"
CARD_START = datetime(2026, 12, 31, 12, tzinfo=TZ)
CARD_END = datetime(2026, 12, 31, 12, 30, tzinfo=TZ)
STUDY = frozenset({
    "morning", "evening", "weekly", "lesson", "lessons",
    "deadlines", "new_tasks", "quiz", "grades",
})


def now() -> datetime:
    return datetime.now(TZ)


def active(at: datetime | None = None) -> bool:
    """У сохранённых локальных времён без пояса в приложении подразумевается Москва."""
    current = at if at is not None else now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=TZ)
    return START <= current < END


def skipped_stamp(remind_at: str) -> bool:
    """Личные напоминания в SQLite отсортированы по местному времени ГГГГ-ММ-ДД ЧЧ:ММ."""
    return START.date().isoformat() <= remind_at[:10] < END.date().isoformat()


def suppress(kind: str) -> bool:
    return kind in STUDY and active()


def lifetime(kind: str, seconds: int) -> int:
    """Сократить ожидание у провайдера перед полуночью. Ноль означает пропустить отправку."""
    if kind == CARD_KIND:
        instant = now()
        if not CARD_START <= instant < CARD_END:
            return 0
        return min(seconds, int((CARD_END - instant).total_seconds()))
    if kind not in STUDY:
        return seconds
    instant = now()
    if instant >= END:
        return seconds
    return max(0, min(seconds, int((START - instant).total_seconds())))

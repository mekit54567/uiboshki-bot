"""Разовое поздравление. Внешнее уведомление получает только один канал человека."""

import logging
from functools import partial

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from kapibara.core.errors import EXTERNAL
from kapibara.features.notifications import prefs, study_break

logger = logging.getLogger(__name__)

KIND = study_break.CARD_KIND
PATH = "/site/new-year-2027.html"
TITLE = "Спасибо за этот год 🧡"
BODY = "Мне очень приятно, что вы пользуетесь «Капибарой». Надеюсь, с ней учиться стало чуть легче. С наступающим!"
MESSAGE = f"<b>{TITLE}</b>\n\n{BODY}"
START = study_break.CARD_START
END = study_break.CARD_END


def due() -> bool:
    return START <= study_break.now() < END


async def finish_interrupted() -> None:
    """Если сервис не успел вернуться в окно отправки, убираем оставшиеся метки."""
    from database import inbox

    if study_break.now() >= END and not await inbox.once_done(KIND):
        await inbox.finish_once(KIND)


def _allows(settings: dict) -> bool:
    if prefs.profile(settings) == "important" or prefs.quiet_now(settings, study_break.now().astimezone(START.tzinfo)):
        return False
    return any(settings[k] for k in (
        "morning", "weekly", "evening", "lessons", "deadlines", "new_tasks", "grades",
        "quiz_open", "deadline_soon", "quiz_remind",
    ))


def _button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Посмотреть открытку", url="https://www.uiboshki.ru" + PATH)
    ]])


async def _current(uid: int, expected: str | None, device: dict | None = None) -> bool:
    from database import inbox
    from kapibara.features.privacy import privacy

    return (not await privacy.blocked(uid) and not await privacy.erasing(uid)
            and await inbox.subscribed(uid, expected, device) and due())


async def _send_web(uid: int, raw: str | None, rows: list[dict]) -> str | None:
    from database.push import delete_push_sub
    from kapibara.features.notifications import webpush

    for sub in sorted(rows, key=lambda p: p["registration"], reverse=True):
        if not await _current(uid, raw, sub):
            return "inbox"
        ttl = study_break.lifetime(KIND, 3600)
        if not ttl:
            return "inbox"
        code = await webpush.send(sub, {"title": TITLE, "body": BODY, "tag": KIND, "url": PATH}, ttl=ttl)
        if code not in (404, 410):
            return "web" if 200 <= code < 300 else "unknown"
        await delete_push_sub(sub["endpoint"], uid, only_if=sub)
    return None


async def _send_mobile(uid: int, raw: str | None, rows: list[dict]) -> str | None:
    from database.app_push import delete_app_push
    from kapibara.features.notifications import app_push

    for phone in sorted(rows, key=lambda p: p["id"], reverse=True):
        if not await _current(uid, raw, phone):
            return "inbox"
        result = await app_push.send(
            phone, {"title": TITLE, "body": BODY, "tag": KIND, "tab": KIND},
            recheck_fcm=partial(_current, uid, raw, phone),
        )
        if result == "hidden":
            return "inbox"
        if result != app_push.GONE:
            return "app" if result == app_push.OK else "unknown"
        await delete_app_push(phone["platform"], phone["token"], uid, only_id=phone["id"])
    return None


async def deliver_one(bot, uid: int) -> str:
    """Вызывается через delivery.deliver после проверки доступа.

    Приоритет у канала, где открывается сама открытка. Если человек отключил
    копии и есть приложение, выбираем его. Перейти на следующий канал можно
    только при однозначном отказе. Тайм-аут не доказывает, что пуш потерян.
    """
    from database import get_user, inbox
    from database.app_push import get_app_pushes
    from database.push import get_push_subs
    from kapibara.features.notifications import app_push

    if not due():
        return "skip"
    user = await get_user(uid)
    if not user or not user["subscribed"]:
        return "skip"
    raw = user.get("notify")
    settings = prefs.merge(raw)
    if not _allows(settings):
        return "skip"
    enabled = app_push.platforms()
    phones = [p for p in await get_app_pushes(uid) if enabled.get(p["platform"])]
    browsers = await get_push_subs(uid)
    if not due() or not await inbox.claim_once(uid, raw, KIND, TITLE, BODY, study_break.now().isoformat(timespec="seconds")):
        return "skip"
    # После фиксации нет повторной постановки даже при обрыве связи.
    order = ("web", "telegram", "app") if settings["tg_copy"] else ("app", "web", "telegram")
    try:
        for channel in order:
            if channel == "app":
                outcome = await _send_mobile(uid, raw, phones)
            elif channel == "web":
                outcome = await _send_web(uid, raw, browsers)
            elif uid > 0 and await _current(uid, raw):
                try:
                    await bot.send_message(uid, MESSAGE, parse_mode="HTML", reply_markup=_button())
                    return "telegram"
                except TelegramForbiddenError:
                    continue
                except TelegramBadRequest as exc:
                    # Отсутствие чата однозначно исключает доставку. Прочие
                    # ошибки не дают основания слать ещё одно уведомление.
                    if exc.message.strip().casefold() not in ("chat not found", "bad request: chat not found"):
                        raise
                    continue
            else:
                continue
            if outcome:
                return outcome
    except (*EXTERNAL, ValueError, KeyError) as exc:
        logger.info("Открытка, результат не подтверждён (%s)", type(exc).__name__)
        return "unknown"
    return "inbox"

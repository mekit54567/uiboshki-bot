"""
Слой доставки (этап 2 (г), PLAN.md «Своё приложение»): одна функция на все
рассылки — утро, напоминание перед парой, дедлайны, новые задания, обзор
недели. Доставляет в Telegram, веб-пушем на устройства, где человек включил
уведомления в PWA (webpush.py), и пушем своего приложения (app_push.py: FCM,
RuStore, APNs — сервисы доставки видят только шифротекст).
"""

import logging
import re
from kapibara.core.errors import NETWORK, aside
from kapibara.features.notifications import study_break

logger = logging.getLogger(__name__)

TITLES = {"morning": "Доброе утро", "lesson": "Скоро пара", "deadlines": "Дедлайны",
          "new_tasks": "Новое в СДО", "weekly": "Неделя", "grades": "Новые баллы", "evening": "Завтра",
          "quiz": "Тест СДО", "plus": "Капибара+", "ugc": "Записи группы",
          "lessons": "Изменилось расписание", "sdo": "Вход в СДО", "rating": "Рейтинг"}


# Что приходит везде, мимо «Дублировать пуши»: оплата и донаты (Никита 02.11 —
# платят на сайте, ответ должен прийти и в PWA, и в Telegram).
ALWAYS_ALL = {"plus"}

# Мимо тихих часов (prefs.QUIET): оплата — человек сам платит и ждёт ответа;
# вечерняя сводка — время выбрал сам, бывает и 23:30. Срочное (тест или срок
# вот-вот закроется, своё напоминание) рассылка помечает urgent=True.
QUIET_EXEMPT = {"plus", "evening"}


def plain(html: str, limit: int = 180) -> str:
    """Текст пуша: без HTML-разметки, первые строки."""
    text = re.sub(r"<[^>]+>", "", html or "")
    text = re.sub(r"&lt;", "<", re.sub(r"&gt;", ">", re.sub(r"&amp;", "&", text)))
    text = re.sub(r"\n{2,}", "\n", text).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _body(html: str, title: str | None) -> str:
    """Текст пуша; со своим заголовком — без первой строки, где он уже есть."""
    text = plain(html, 10_000)
    head, _, rest = text.partition("\n")
    if title and title in head and rest.strip():
        text = rest.strip()
    return plain(text)


async def push(user_id: int, kind: str, html: str, tab: str | None = None, title: str | None = None,
               body: str | None = None) -> int:
    """Пуш на все устройства человека: браузеры (веб-пуш) и телефоны (app_push).
    → сколько ушло. title — свой заголовок вместо общего по kind (вечерняя
    сводка: «Завтра: 3 пары с 09:00»), body — свой короткий текст вместо
    начала сообщения Telegram (push_text.py)."""
    if study_break.suppress(kind):
        return 0
    from kapibara.features.notifications import app_push
    from kapibara.features.notifications import webpush
    from database.push import delete_push_sub, get_push_subs
    data = {"title": title or TITLES.get(kind, "Капибара"), "body": plain(body) if body else _body(html, title),
            "url": "/app" + (f"?tab={tab}" if tab else ""), "tag": kind}
    sent = 0
    with aside(logger, f"пуш приложения {user_id}", level=logging.INFO):
        sent += await app_push.push_user(user_id, {**data, "tab": tab or ""})
    subs = await get_push_subs(user_id)
    check_copy = bool(sent and subs and kind not in ALWAYS_ALL)
    if check_copy and not await _tg_copy(user_id):
        subs = []                 # пуш дошёл до телефона, «дублировать» выключено — в PWA не копируем
    for index, sub in enumerate(subs):
        # Пока шёл запрос к другому браузеру или читались настройки,
        # текущая подписка могла перейти к другому человеку.
        if (index or check_copy) and sub not in await get_push_subs(user_id):
            continue
        ttl = study_break.lifetime(kind, 3600)
        if not ttl:
            break
        try:
            code = await webpush.send(sub, data, **({"ttl": ttl} if ttl < 3600 else {}))
        except (*NETWORK, ValueError, KeyError) as e:
            logger.info(f"пуш {user_id}: {type(e).__name__}: {e}")
            continue
        if code in (404, 410):
            await delete_push_sub(sub["endpoint"], user_id, only_if=sub)
        elif code < 300:
            sent += 1
        else:
            logger.info(f"пуш {user_id}: сервис ответил {code}")
    return sent


async def _tg_copy(user_id: int) -> bool:
    """Копировать ли, когда пуш уже дошёл (тумблер «Дублировать пуши» в
    уведомлениях): выключен — пуш в приложение на телефоне, без копии в PWA
    и Telegram (Никита 02.11). Пуш не дошёл — Telegram в любом случае."""
    from kapibara.features.notifications import prefs as notify_prefs
    from database import get_user
    return notify_prefs.merge((await get_user(user_id) or {}).get("notify"))["tg_copy"]


def _now():
    """Сейчас по Москве (тесты подменяют — тихие часы)."""
    from datetime import datetime
    from kapibara.core.utils import TZ
    return datetime.now(TZ)


async def deliver(bot, user_id: int, html: str, *, kind: str, tab: str | None = None, reply_markup=None,
                  parse_mode: str = "HTML", title: str | None = None, body: str | None = None,
                  always_tg: bool = False, urgent: bool = False):
    """Сообщение человеку: пуш на его устройства + Telegram (выключен
    тумблером tg_copy — только если пуш дошёл). always_tg — в Telegram
    всегда, мимо тумблера: оплата и донаты (Никита 02.11: платят на сайте,
    часто из Telegram, — ответ должен прийти и туда).
    Всё ложится в ленту уведомлений (database.inbox); в тихие часы — только
    туда, кроме urgent и QUIET_EXEMPT.
    Ошибка Telegram пробрасывается (рассылки её логируют), пуш — молча.
    До согласия на обработку данных (privacy.blocked) — ничего."""
    from kapibara.features.notifications import prefs as notify_prefs
    from kapibara.features.privacy import privacy
    from database import get_user
    if study_break.suppress(kind) or await privacy.blocked(user_id):
        return None
    from kapibara.features.notifications import postcard
    if kind == postcard.KIND:
        return await postcard.deliver_one(bot, user_id)
    prefs = notify_prefs.merge(None)          # не прочитались настройки — как по умолчанию, но доставить
    with aside(logger, f"настройки уведомлений {user_id}", level=logging.INFO):
        prefs = notify_prefs.merge((await get_user(user_id) or {}).get("notify"))
    # За время ожидания БД и каждой доставки может наступить полночь.
    if study_break.suppress(kind):
        return None
    now = _now()
    quiet = not urgent and kind not in QUIET_EXEMPT and notify_prefs.quiet_now(prefs, now)
    with aside(logger, f"лента уведомлений {user_id}", level=logging.INFO):
        from database import inbox
        await inbox.add(user_id, kind, title or TITLES.get(kind, "Капибара"),
                        plain(body) if body else _body(html, title), tab,
                        now.isoformat(timespec="seconds"), quiet=quiet)
    if quiet:
        return None               # тихие часы: ждёт в ленте
    sent = 0
    with aside(logger, f"доставка {user_id}: пуш не ушёл", level=logging.INFO):
        sent = await push(user_id, kind, html, tab, **({"title": title} if title else {}),
                          **({"body": body} if body else {}))
    from database.identities import is_local
    if is_local(user_id):
        return None               # вошёл через VK/Яндекс, Telegram нет — только пуш
    if study_break.suppress(kind) or (sent and not always_tg and not prefs["tg_copy"]):
        return None               # «только в приложение»: пуш дошёл — в Telegram не дублируем
    return await bot.send_message(user_id, html, parse_mode=parse_mode, reply_markup=reply_markup)

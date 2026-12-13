"""Свой профиль: /api/me, экран «Безопасность», уведомления, вход в Пульс
и персональный ICS-календарь."""

import time

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from kapibara.core.config import design2_on, is_starosta, pulse_on
from webapp.deps import CurrentUser
from kapibara.features.schedule.parser import FETCH_ERRORS
from kapibara.core.errors import EXTERNAL

router = APIRouter()


@router.get("/api/me")
async def api_me(user: dict = CurrentUser):
    from kapibara.features.groups import groups
    from kapibara.features.billing import plans
    return {"id": user["id"], "first_name": user.get("first_name", ""), "username": user.get("username", ""),
            "group": await groups.of_user(user["id"]), "plan": await plans.plan_of(user["id"]),
            "plus": await plans.has_plus(user["id"]),     # «Капибара+» (иконки «по подписке» и т. п.)
            "lab": is_starosta(user["id"]),               # разведка Пульса и прочее экспериментальное — старосте
            "pulse": pulse_allowed(user["id"]),           # Пульс МИРЭА: вход, посещения, QR (18.11 — всем)
            **await consent_state(user["id"])}


def pulse_allowed(uid: int) -> bool:
    """Пульс открыт всем (18.11); PULSE=0 — снова только старосте."""
    return pulse_on() or is_starosta(uid)


async def consent_state(uid: int) -> dict:
    """Лист согласия (152-ФЗ): новому — пока не согласится (API закрыт), кто
    был до согласий — один раз, закрывается: показал — POST /api/consent/asked.
    Попросил удалить данные — erasing (день и текст), вместо согласия.
    /api/me ничего не отмечает — его зовут несколько экранов сразу."""
    from kapibara.features.privacy import privacy
    blocked = await privacy.blocked(uid)
    due = await privacy.erasing(uid) if blocked else None
    return {"consent_needed": blocked or await privacy.should_ask(uid), "consent_blocked": blocked,
            "erasing": {"due": due, "text": privacy.erasing_text(due)} if due else None}


@router.get("/api/groups/search")
async def api_groups_search(q: str = "", user: dict = CurrentUser):
    """Группы по названию — для выбора своей (этап 1: любая группа института)."""
    from kapibara.features.groups import groups
    return {"items": await groups.search(q[:40])}


class GroupBody(BaseModel):
    id: int


@router.post("/api/me/group/admin")
async def api_group_admin_request(user: dict = CurrentUser):
    """«Я староста этой группы» — запрос владельцу бота (handlers/group_pick)."""
    from types import SimpleNamespace
    from kapibara.features.groups import groups
    from kapibara.core import ratelimit
    from handlers.group_pick import request_admin
    from webapp.deps import tg_bot
    g = await groups.of_user(user["id"])
    if not g or g["own"]:
        raise HTTPException(400, "Сначала выбери свою группу")
    if not ratelimit.allow("deadline", user["id"]):
        raise HTTPException(429, "Подожди пару минут")
    who = SimpleNamespace(id=user["id"], username=user.get("username", ""),
                          full_name=" ".join(p for p in (user.get("first_name", ""), user.get("last_name", "")) if p))
    return {"message": await request_admin(tg_bot(), who, g)}


@router.post("/api/me/group")
async def api_set_group(body: GroupBody, user: dict = CurrentUser):
    from kapibara.features.groups import groups
    from webapp import deps
    try:
        g = await groups.choose(user["id"], body.id, deps.tg_bot())
    except groups.GroupLocked as e:
        raise HTTPException(409, str(e)) from None
    if not g:
        raise HTTPException(404, "Такой группы нет")
    return {"group": g}


@router.get("/api/security")
async def api_security(user: dict = CurrentUser):
    """Экран «Безопасность»: как защищены данные (без самих ключей)."""
    from kapibara.core import ratelimit
    from kapibara.ops import s3_store
    from kapibara.features.sdo import accounts as sdo_accounts
    from webapp.auth import MAX_AUTH_AGE_SECONDS
    return {
        "backup_s3": s3_store.configured(),
        "sdo": (await sdo_accounts.status_for(user["id"]))["state"],
        "key_source": sdo_accounts.key_source(),
        "auth_max_hours": MAX_AUTH_AGE_SECONDS // 3600,
        "link_minutes": 10,
        "limits": {k: {"count": v[0], "minutes": max(1, v[1] // 60)} for k, v in ratelimit.LIMITS.items()},
        "events_days": 180,
    }


class NotifyBody(BaseModel):
    subscribed: bool | None = None
    reminder_minutes: int | None = None
    prefs: dict | None = None
    profile: str | None = None      # «Что присылать»: important / daily (prefs.PROFILES)


# Вечерняя сводка (evening_digest.py) — часть второго круга дизайна: при
# DESIGN2=0 ключи не отдаём и не принимаем (Никита 12.10).
EVENING_KEYS = ("evening", "evening_time")


async def _notify_view(uid: int) -> dict:
    from kapibara.features.notifications import prefs as notify_prefs
    from kapibara.core.config import DEADLINE_REMINDER_HOUR, DEADLINE_REMINDER_MINUTE, SCHEDULE_HOUR, SCHEDULE_MINUTE
    from database import get_user
    from kapibara.features.schedule.parser import raw_for_user
    user = await get_user(uid) or {}
    try:
        home = notify_prefs.home_campus(await raw_for_user(uid))
    except FETCH_ERRORS:
        home = None
    prefs = notify_prefs.merge(user.get("notify"))
    if not design2_on():
        for k in EVENING_KEYS:              # DESIGN2=0 — пункта «Вечерняя сводка» в клиентах нет
            prefs.pop(k, None)
    return {"subscribed": bool(user.get("subscribed", 1)), "reminder_minutes": user.get("reminder_minutes") or 15,
            "reminder_choices": list(notify_prefs.REMINDER_CHOICES), "prefs": prefs,
            "remind": [{"key": k, **v} for k, v in notify_prefs.REMIND.items()],
            "quiz_choices": list(notify_prefs.QUIZ_REMIND_CHOICES),      # «Тесты СДО»: минут до закрытия
            "deadline_soon_choices": list(notify_prefs.DEADLINE_SOON_CHOICES),   # «Срок скоро»: часов до срока
            "home_campus": home, "morning_time": f"{SCHEDULE_HOUR}:{SCHEDULE_MINUTE:02d}",
            "deadline_time": f"{DEADLINE_REMINDER_HOUR}:{DEADLINE_REMINDER_MINUTE:02d}",
            # новый дизайн («Что присылать»): какой профиль совпадает, тихие часы
            "profile": notify_prefs.profile(prefs),
            "quiet_hours": {"from": notify_prefs.QUIET[0], "to": notify_prefs.QUIET[1]}}


@router.get("/api/notify")
async def api_notify(user: dict = CurrentUser):
    """Конструктор уведомлений (☰ Ещё → Уведомления), notify_prefs.py."""
    return await _notify_view(user["id"])


@router.post("/api/notify")
async def api_notify_save(body: NotifyBody, user: dict = CurrentUser):
    from kapibara.features.notifications import prefs as notify_prefs
    from database import get_user, set_notify, set_reminder_minutes, set_subscription
    uid = user["id"]
    if body.subscribed is not None:
        await set_subscription(uid, 1 if body.subscribed else 0)
    if body.reminder_minutes is not None:
        if body.reminder_minutes not in notify_prefs.REMINDER_CHOICES:
            raise HTTPException(status_code=400, detail="такого времени напоминания нет")
        await set_reminder_minutes(uid, body.reminder_minutes)
    if body.profile is not None and body.profile not in notify_prefs.PROFILES:
        raise HTTPException(status_code=400, detail="такого набора уведомлений нет")
    if body.profile is not None:
        await set_subscription(uid, 1)              # выбрал, что присылать, — значит, присылать
        body.prefs = {**notify_prefs.PROFILES[body.profile], **(body.prefs or {})}
    if body.prefs is not None:
        from kapibara.core.locks import lock
        async with lock("notify", uid):          # два быстрых нажатия не перетирают друг друга
            current = notify_prefs.merge((await get_user(uid) or {}).get("notify"))
            new = dict(body.prefs)
            if not design2_on():
                for k in EVENING_KEYS:
                    new.pop(k, None)
            await set_notify(uid, notify_prefs.merge({**current, **new}))
    return await _notify_view(uid)


@router.get("/api/inbox")
async def api_inbox(user: dict = CurrentUser):
    """Лента уведомлений (новый дизайн, макет У1): что приходило, новые
    сверху; unread — сколько не видел. Открыл — POST /api/inbox/read."""
    from database import inbox
    from kapibara.features.notifications import prefs as notify_prefs
    from database import get_user
    rows = await inbox.items(user["id"])
    prefs = notify_prefs.merge((await get_user(user["id"]) or {}).get("notify"))
    return {"items": [{"id": r["id"], "kind": r["kind"], "title": r["title"], "body": r["body"], "tab": r["tab"],
                       "at": r["at"], "quiet": bool(r["quiet"]), "read": bool(r["read"])} for r in rows],
            "unread": sum(1 for r in rows if not r["read"]),
            "quiet": prefs["quiet"], "keep_days": inbox.KEEP_DAYS}


@router.post("/api/inbox/read")
async def api_inbox_read(user: dict = CurrentUser):
    from database import inbox
    return {"read": await inbox.mark_read(user["id"])}


class DesignVoteBody(BaseModel):
    choice: str


@router.post("/api/design/vote")
async def api_design_vote(body: DesignVoteBody, user: dict = CurrentUser):
    """Голос «какая тёмная лучше» (новый дизайн, шаг 9): «new» — «Ночная
    тетрадь», «old» — прежняя тёмная. Один на человека, в /stats — счёт."""
    from datetime import datetime
    from database import design_votes
    from kapibara.core.utils import TZ
    if body.choice not in design_votes.CHOICES:
        raise HTTPException(400, "choice: new или old")
    await design_votes.vote(user["id"], body.choice, datetime.now(TZ).isoformat(timespec="seconds"))
    return {"ok": True}


@router.post("/api/pulsecheck")
async def api_pulsecheck(user: dict = CurrentUser):
    """Пускает ли pulse.mirea.ru сервер бота — кнопка старосты в листе «СДО»."""
    if not is_starosta(user["id"]):
        raise HTTPException(status_code=403, detail="только для старосты")
    from kapibara.features.pulse import check as pulse_check
    return await pulse_check.check()


@router.get("/api/pulse/lab/kit")
async def api_pulse_lab_kit(user: dict = CurrentUser):
    """Скрипты обхода Пульса для приложения (pulse_lab.KIT_PATH): правки
    разведки без новой сборки. Пусто — у приложения свои."""
    if not is_starosta(user["id"]):
        raise HTTPException(status_code=403, detail="только для старосты")
    from kapibara.features.pulse import lab as pulse_lab
    return pulse_lab.kit()


@router.post("/api/pulse/lab")
async def api_pulse_lab(request: Request, user: dict = CurrentUser):
    """Журнал разведки Пульса с телефона (pulse_lab) → архив старосте в бота."""
    if not is_starosta(user["id"]):
        raise HTTPException(status_code=403, detail="только для старосты")
    import json

    from aiogram.types import BufferedInputFile

    from kapibara.features.pulse import lab as pulse_lab
    from webapp.deps import tg_bot
    raw = await request.body()
    if len(raw) > pulse_lab.MAX_BODY:
        raise HTTPException(status_code=413, detail="журнал слишком большой")
    try:
        report = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="не JSON") from None
    if not isinstance(report, dict):
        raise HTTPException(status_code=400, detail="не JSON")
    data, summary = pulse_lab.build(report)
    name = f"pulse-lab-{time.strftime('%Y%m%d-%H%M')}.zip"
    try:
        await tg_bot().send_document(user["id"], BufferedInputFile(data, filename=name),
                                     caption=summary + "\n\nПерешли этот файл Claude в тред про Пульс.")
        sent = True
    except EXTERNAL:
        sent = False
    return {"ok": True, "sent": sent, "summary": summary}


class PulseConnectBody(BaseModel):
    cookie: str
    agree: bool = False


@router.post("/api/pulse/connect")
async def api_pulse_connect(body: PulseConnectBody, user: dict = CurrentUser,
                            x_telegram_init_data: str = Header(default=""), x_app: str = Header(default="")):
    """Вход в Пульс из окна приложения → серверу (pulse_accounts): проверка
    с сервера (пускает ли DDoS-Guard) и хранение зашифрованным, как СДО.
    Своё согласие (`pulse`, ст. 9 152-ФЗ) — галочкой, как у СДО."""
    from kapibara.core import ratelimit
    from kapibara.features.privacy import privacy
    from kapibara.features.pulse import service as pulse_service
    if not pulse_allowed(user["id"]):
        raise HTTPException(status_code=403, detail="Пульс пока закрыт")
    if not body.agree and await privacy.needs(user["id"], "pulse"):
        raise HTTPException(status_code=400, detail="поставь галочку согласия на обработку данных из Пульса")
    if not ratelimit.allow("pulse_connect", user["id"]):
        raise HTTPException(status_code=429, detail="слишком много попыток — попробуй через 10 минут")
    if body.agree:
        from webapp.routes.legal import _via
        try:
            await privacy.give(user["id"], "pulse", _via(x_telegram_init_data, x_app))
        except privacy.Erasing as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
    return await pulse_service.connect_from_app(user["id"], body.cookie[:16384])


@router.get("/api/pulse/status")
async def api_pulse_status(user: dict = CurrentUser):
    from kapibara.features.pulse import accounts as pulse_accounts
    return await pulse_accounts.status_for(user["id"])


@router.post("/api/pulse/disconnect")
async def api_pulse_disconnect(user: dict = CurrentUser):
    from kapibara.features.pulse import accounts as pulse_accounts
    await pulse_accounts.forget(user["id"])
    return {"ok": True}


# ── Персональный ICS-календарь (Фаза 12) ────────────────────────────────────
# /api/calendar/link — за initData (фронт WebApp узнаёт свою ссылку и может
# показать кнопку "скопировать"). /ics/{token} — БЕЗ initData: календарные
# приложения (Google/Apple/Outlook) сами периодически переопрашивают
# webcal-подписку и не умеют слать кастомные заголовки — секретность держится
# на непредсказуемости токена в самом пути (см. database.get_or_create_calendar_token).

@router.get("/api/calendar/link")
async def api_calendar_link(user: dict = CurrentUser):
    from database import get_or_create_calendar_token
    token = await get_or_create_calendar_token(user["id"])
    return {"token": token, "ics_path": f"/ics/{token}"}


@router.get("/ics/{token}")
async def ics_feed(token: str):
    from database import get_user_by_calendar_token
    from webapp.calendar_feed import build_ics_for_user
    owner = await get_user_by_calendar_token(token)
    if not owner:
        raise HTTPException(status_code=404, detail="ссылка недействительна")
    from kapibara.features.groups.optional_subjects import apply_for
    await apply_for(owner["user_id"])
    body = await build_ics_for_user(token, owner.get("group_id"))
    return Response(
        content=body,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": "inline; filename=schedule.ics"},
    )

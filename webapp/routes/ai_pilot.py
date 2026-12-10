"""Личная проверка файла и подтверждение отправки в СДО."""

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import quote
from uuid import UUID

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from database import ai_connections, ai_submission_pilot as slots, get_sdo_session
from kapibara.features.ai import submission_pilot as pilot
from kapibara.features.sdo import accounts, grades, pages, pilot_preflight, submit
from webapp import deps
from webapp.routes import sdo
from webapp.routes.ai_connect import check_access, issuer

router = APIRouter()
MAX_FILE = 5 * 1024 * 1024


def file_cipher():
    key = hashlib.sha256(("personal-ai-staged-file:" + deps.bot_token()).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def require_permit(grant, cmid=None):
    expires = pilot.submission_expires_at(grant, cmid)
    if expires is None:
        raise HTTPException(403, "Сдача для этого задания недоступна с текущим подключением")
    return expires


def check_name(name):
    if (not 1 <= len(name) <= 120 or name != name.strip() or name in {".", ".."}
            or any(not c.isprintable() or c in '\\/:*?"<>|' for c in name)):
        raise HTTPException(400, "Выбери короткое имя файла без пути и специальных символов")


async def personal_login(uid, expected=None):
    row = await get_sdo_session(uid)
    if row and row["status"] == "ok" and row["link_generation"]:
        cookie = accounts.decrypt(row["cookie_enc"])
        if cookie and accounts.clean_cookie(cookie) == cookie:
            generation = row["link_generation"]
            payload = json.dumps(["pilot-moodle-v1", uid, generation, cookie]).encode()
            binding = generation + "." + hmac.digest(deps.bot_token().encode(), payload, "sha256").hex()
            if expected is None or hmac.compare_digest(expected, binding):
                return binding, cookie
    raise HTTPException(403, "Личный вход в СДО изменился или недоступен. Подготовь файл заново")


async def check_upload_format(cookie, cmid, name):
    try:
        await submit.check_pilot_upload(cookie, cmid, name)
    except submit.PilotFileRejected as exc:
        raise HTTPException(400, str(exc)) from exc
    except submit.NoForm as exc:
        raise HTTPException(409, "В СДО сейчас нет формы прикрепления файла для этого задания. Проверь его карточку.") from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise HTTPException(403, "СДО не разрешила прикрепить файл. Проверь личный вход и срок сдачи в карточке задания.") from exc
        if exc.response.status_code == 404:
            raise HTTPException(404, "СДО не нашла форму сдачи. Проверь ссылку на настоящее задание.") from exc
        raise HTTPException(503, submit.RULES_UNAVAILABLE) from exc
    except (httpx.HTTPError, submit.SubmitError, pilot_preflight.UnverifiedSubmission) as exc:
        raise HTTPException(503, submit.RULES_UNAVAILABLE) from exc


async def task_summary(cmid, cookie):
    # Для личного подтверждения нужны только название и курс с точной страницы задания.
    async with accounts.client_for(cookie) as client:
        try:
            response = await client.get(f"{grades.SDO_BASE_URL}/mod/assign/view.php?id={cmid}", follow_redirects=False)
            response.raise_for_status()
            task = pages.parse_task_page(response.text, module="assign")
        except httpx.HTTPError:
            raise HTTPException(502, "Не удалось открыть задание с личным входом в СДО") from None
        except pages.TaskUnavailable as exc:
            raise HTTPException(exc.status, str(exc)) from exc
    if not task.get("title"):
        raise HTTPException(409, "Не удалось проверить название задания в СДО")
    return task


async def receive(request, grant, cmid, name, operation, binding):
    require_permit(grant, cmid)
    check_name(name)
    await personal_login(grant["user_id"], binding)
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_FILE:
            raise HTTPException(413, "Можно подготовить один файл до 5 МБ")
        content.extend(chunk)
    return await stage_file(grant, cmid, name, operation, binding, bytes(content))


async def stage_file(grant, cmid, name, operation, binding, payload: bytes):
    grant = await ai_connections.grant(grant_id=grant["id"])
    expires = require_permit(grant, cmid)
    await check_access(grant, "submit.write")
    check_name(name)
    await personal_login(grant["user_id"], binding)
    if len(payload) > MAX_FILE:
        raise HTTPException(413, "Можно подготовить один файл до 5 МБ")
    if not payload:
        raise HTTPException(400, "Файл пуст")
    staged = await slots.stage(
        grant, cmid, operation, name, file_cipher().encrypt(payload),
        min(expires, int(time.time()) + pilot.FILE_TTL),
        size=len(payload), sha256=hashlib.sha256(payload).hexdigest(), moodle_binding=binding,
        allow_next=pilot.confirmed_grant(grant),
    )
    if not staged:
        raise HTTPException(409, "Файл уже подготовлен или время подготовки закончилось. Открой последнее подтверждение.")
    return {"state": staged["state"], "operation_id": operation,
            "confirmation_url": issuer() + "/my-ai/submission/#" + operation}


async def review(user, operation, *, with_data=False):
    if user.get("via") != "session":
        raise HTTPException(403, "Войди в Капибару в браузере")
    row = await slots.get(user["id"], str(operation), with_data=with_data)
    if not row:
        raise HTTPException(404, "Подтверждение недоступно или его срок истёк")
    cookie = await recheck(row)
    return row, cookie


async def recheck(row):
    grant = await ai_connections.grant(grant_id=row["grant_id"])
    require_permit(grant, row["cmid"])
    await check_access(grant, "submit.write")
    if time.time() >= row["expires"]:
        raise HTTPException(410, "Время подтверждения истекло")
    _, cookie = await personal_login(row["user_id"], row["moodle_binding"])
    return cookie


def unpack(row):
    if not row["data"]:
        raise HTTPException(409, "Файл уже передан на отправку")
    try:
        data = file_cipher().decrypt(row["data"])
    except InvalidToken:
        raise HTTPException(409, "Не удалось проверить файл") from None
    if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise HTTPException(409, "Содержимое файла изменилось")
    return data


def review_token(row, user):
    # Подтверждение относится к конкретному показу в личной сессии. После
    # переподключения, изменения цели, файла или TTL старый POST не подходит.
    fields = ("user_id", "grant_id", "operation", "cmid", "name", "size", "sha256", "moodle_binding", "expires")
    payload = json.dumps(["pilot-review-v1", user["session_id"], *(row[k] for k in fields)]).encode()
    return hmac.digest(deps.bot_token().encode(), payload, "sha256").hex()


@router.get("/api/my-ai/submission/{operation}")
async def details(operation: UUID, user: dict = deps.CurrentUser):
    row, cookie = await review(user, operation)
    task = await task_summary(row["cmid"], cookie)
    await recheck(row)
    return {**{k: row[k] for k in ("cmid", "name", "size", "sha256", "expires", "state")},
            **({"detail": row["detail"]} if row["state"] == "rejected" else {}),
            "title": task.get("title") or "", "course": task.get("course") or "",
            "account": user.get("first_name") or str(user["id"]), "review_token": review_token(row, user)}


@router.get("/api/my-ai/submission/{operation}/file")
async def download(operation: UUID, user: dict = deps.CurrentUser):
    row, _ = await review(user, operation, with_data=True)
    return Response(unpack(row), media_type="application/octet-stream", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe=""),
        "Content-Security-Policy": "sandbox",
    })


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    review_token: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/api/my-ai/submission/{operation}/confirm")
async def confirm(operation: UUID, body: Confirmation, request: Request, user: dict = deps.CurrentUser):
    if request.headers.get("origin") != issuer():
        raise HTTPException(403, "Подтверди отправку на странице Капибары")
    row, _ = await review(user, operation, with_data=True)
    if row["sha256"] != body.sha256 or not hmac.compare_digest(review_token(row, user), body.review_token):
        raise HTTPException(409, "Открой подтверждение заново и проверь файл")
    if row["state"] != "awaiting_confirmation":
        return {"operation_id": str(operation), "state": row["state"],
                **({"detail": row["detail"]} if row["state"] == "rejected" else {})}
    data = unpack(row)
    if not await slots.claim(user["id"], row["grant_id"], row["cmid"], str(operation), body.sha256,
                             moodle_binding=row["moodle_binding"]):
        raise HTTPException(409, "Отправка уже началась или недоступна")
    identity = (user["id"], "chatgpt", str(operation))
    item = sdo.SdoFile(name=row["name"], data=base64.b64encode(data).decode())
    try:
        result = await sdo.submit_checked(
            sdo.SdoSubmit(cmid=row["cmid"], files=[item]), {"id": user["id"], "via": "personal_ai"},
            before_write=lambda: recheck(row),
        )
    except submit.PilotFileRejected as exc:
        result = {"state": "rejected", "detail": str(exc)}
    except HTTPException:
        # После начала передачи результат мог измениться в СДО. Автоповтора нет.
        await ai_connections.finish(*identity, "unknown", json.dumps({"state": "unknown"}))
        raise
    state = result.get("state", "unknown")
    receipt = {"operation_id": str(operation), "state": state}
    if state == "rejected":
        receipt["detail"] = result["detail"]
    await ai_connections.finish(*identity, state, json.dumps(receipt))
    return receipt

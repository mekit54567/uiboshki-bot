"""Личная проверка файла перед единственной пилотной сдачей."""

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import quote
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from database import ai_connections, ai_submission_pilot as slots
from kapibara.features.ai import submission_pilot as pilot
from webapp import deps
from webapp.routes import sdo
from webapp.routes.ai_connect import check_access, issuer

router = APIRouter()
MAX_FILE = 5 * 1024 * 1024


def file_cipher():
    key = hashlib.sha256(("personal-ai-staged-file:" + deps.bot_token()).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def require_permit(grant, cmid=None):
    permit = pilot.current()
    if (not grant or not permit or not permit.permits(grant)
            or (cmid is not None and cmid != permit.cmid)):
        raise HTTPException(403, "Временный допуск к этому заданию недоступен")
    return permit


def check_name(name):
    if (not 1 <= len(name) <= 120 or name != name.strip() or name in {".", ".."}
            or any(not c.isprintable() or c in '\\/:*?"<>|' for c in name)):
        raise HTTPException(400, "Выбери короткое имя файла без пути и специальных символов")


async def receive(request, grant, cmid, name, operation):
    permit = require_permit(grant, cmid)
    check_name(name)
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_FILE:
            raise HTTPException(413, "Для пробной сдачи можно выбрать один файл до 5 МБ")
        content.extend(chunk)
    if not content:
        raise HTTPException(400, "Файл пуст")
    require_permit(grant, cmid)
    payload = bytes(content)
    staged = await slots.stage(
        grant, cmid, operation, name, file_cipher().encrypt(payload),
        min(permit.expires_at, int(time.time()) + pilot.FILE_TTL),
        size=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
    )
    if not staged:
        raise HTTPException(409, "Для этого подключения файл уже выбран или допуск закончился")
    return {"state": staged["state"], "operation_id": operation,
            "confirmation_url": issuer() + "/my-ai/submission/#" + operation}


async def review(user, operation, *, with_data=False):
    if user.get("via") != "session":
        raise HTTPException(403, "Войди в Капибару в браузере")
    row = await slots.get(user["id"], str(operation), with_data=with_data)
    if not row:
        raise HTTPException(404, "Подтверждение недоступно или его срок истёк")
    await recheck(row)
    return row


async def recheck(row):
    grant = await ai_connections.grant(grant_id=row["grant_id"])
    require_permit(grant, row["cmid"])
    await check_access(grant, "submit.write")
    if time.time() >= row["expires"]:
        raise HTTPException(410, "Время подтверждения истекло")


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
    fields = ("user_id", "grant_id", "operation", "cmid", "name", "size", "sha256", "expires")
    payload = json.dumps(["pilot-review-v1", user["session_id"], *(row[k] for k in fields)]).encode()
    return hmac.digest(deps.bot_token().encode(), payload, "sha256").hex()


@router.get("/api/my-ai/submission/{operation}")
async def details(operation: UUID, request: Request, user: dict = deps.CurrentUser):
    row = await review(user, operation)
    task = await sdo.api_sdo_task(row["cmid"], request, "assign", user)
    return {**{k: row[k] for k in ("cmid", "name", "size", "sha256", "expires", "state")},
            "title": task.get("title") or "", "course": task.get("course") or "",
            "account": user.get("first_name") or str(user["id"]), "review_token": review_token(row, user)}


@router.get("/api/my-ai/submission/{operation}/file")
async def download(operation: UUID, user: dict = deps.CurrentUser):
    row = await review(user, operation, with_data=True)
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
    row = await review(user, operation, with_data=True)
    if row["sha256"] != body.sha256 or not hmac.compare_digest(review_token(row, user), body.review_token):
        raise HTTPException(409, "Открой подтверждение заново и проверь файл")
    if row["state"] != "awaiting_confirmation":
        return {"operation_id": str(operation), "state": row["state"]}
    data = unpack(row)
    if not await slots.claim(user["id"], row["grant_id"], row["cmid"], str(operation), body.sha256):
        raise HTTPException(409, "Отправка уже началась или недоступна")
    identity = (user["id"], "chatgpt", str(operation))
    item = sdo.SdoFile(name=row["name"], data=base64.b64encode(data).decode())
    try:
        await recheck(row)
        result = await sdo.submit_checked(
            sdo.SdoSubmit(cmid=row["cmid"], files=[item]), {"id": user["id"], "via": "personal_ai"},
            before_write=lambda: recheck(row),
        )
    except HTTPException:
        # После начала передачи результат мог измениться в СДО. Автоповтора нет.
        await ai_connections.finish(*identity, "unknown", json.dumps({"state": "unknown"}))
        raise
    state = result.get("state", "unknown")
    receipt = {"operation_id": str(operation), "state": state}
    await ai_connections.finish(*identity, state, json.dumps(receipt))
    return receipt

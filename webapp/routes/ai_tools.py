"""Инструменты MCP поверх тех же учебных операций, что и у мобильных клиентов."""

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, create_model

from database import ai_connections as store, ai_submission_pilot, ai_usage
from database.groups import enter
from kapibara.core import ratelimit
from kapibara.core.errors import aside
from kapibara.features.ai import submission_pilot as pilot
from kapibara.features.groups.optional_subjects import apply_for
from kapibara.features.lectures import pdf_page
from kapibara.features.sdo.submit import MAX_BYTES
from webapp import deps
from webapp.routes import ai_pilot, deadlines, files, schedule, sdo
from webapp.routes.ai_connect import check_access, clients, excluded_accounts, issuer

logger = logging.getLogger(__name__)
router = APIRouter()
TOOLS: dict = {}
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")


@dataclass
class Context:
    grant: dict
    user: dict
    request: Request


def tool(scope, *, moodle=False):
    def register(fn):
        fields = {}
        for name, p in inspect.signature(fn).parameters.items():
            if name != "ctx":
                fields[name] = (p.annotation, ... if p.default is p.empty else p.default)
        if scope.endswith(".write"):
            fields["operation_id"] = (UUID, Field(description="Unique UUID for this action. Reuse for retries."))
        model = create_model(fn.__name__ + "Input", __config__=ConfigDict(extra="forbid"), **fields)
        TOOLS[fn.__name__] = (fn, scope, model, moodle)
        return fn

    return register


def cipher():
    key = hashlib.sha256(("personal-ai-download:" + deps.bot_token()).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def download_link(ctx, kind, value, name):
    payload = json.dumps([ctx.grant["id"], kind, value, name]).encode()
    ticket = cipher().encrypt(payload).decode()
    return issuer() + "/ai/download/" + ticket


async def visible_material(file_id, user):
    from kapibara.features.social import ugc

    row = await files._visible_file(file_id, user)
    if row.get("uploaded_by") in await ugc.hidden(user["id"]):
        raise HTTPException(404, "Файл не найден")
    return row


async def personal_moodle(uid):
    from database import get_sdo_session

    row = await get_sdo_session(uid)
    if not row or row["status"] != "ok":
        raise HTTPException(403, "Открой Капибару и подключи личный аккаунт СДО")


@router.get("/ai/download/{ticket}")
async def download(ticket: str):
    try:
        gid, kind, value, name = json.loads(cipher().decrypt(ticket.encode(), ttl=600))
        if kind not in ("material", "sdo"):
            raise ValueError()
    except (InvalidToken, ValueError):
        raise HTTPException(410, "Запроси новую ссылку на файл") from None
    grant = await store.grant(grant_id=gid)
    await check_access(grant, "files.read")
    if not ratelimit.allow("ai_download", grant["user_id"]):
        raise HTTPException(429, "Много скачиваний подряд — подожди минуту")
    if kind == "material":
        user = {"id": grant["user_id"]}
        material = await visible_material(value, user)
        viewer = files._signed_viewer(material, user)
        exp = int(time.time()) + 30
        result = await files.download_file(value, name, exp, files._dl_sig(value, exp, viewer), viewer=viewer)
    else:
        await personal_moodle(grant["user_id"])
        result = await sdo.sdo_download(value, name)
    result.headers.update(
        {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "sandbox",
        }
    )
    return result


@tool("study.read")
async def timetable(ctx, date: str):
    """Расписание на дату YYYY-MM-DD."""
    return await schedule.api_day(date, ctx.user)


def _deadline_search_text(text: str) -> str:
    text = re.sub(r"№(?=\s*\d)", " ", text.casefold())
    # Синк может сохранить «Работа№4» как «Работа4».
    text = re.sub(r"(?<=[^\W\d_])(?=\d)", " ", text)
    return " ".join(text.split())


@tool("study.read")
async def find_deadlines(ctx, query: str = "", include_done: bool = False):
    """Найти сроки по предмету, тексту или дате. Уточни неоднозначные совпадения.

    Для assignment бери cmid и module из sdo_activity, если module равен assign или quiz.
    Для форума и других модулей покажи sdo_activity.url. ID дедлайна и external_id не являются cmid.
    """
    data = await deadlines.api_deadlines(include_done, ctx.user)
    needle = _deadline_search_text(query)
    if not needle:
        return data["items"]
    left = r"(?<!\d)" if needle[0].isdecimal() else ""
    right = r"(?!\d)" if needle[-1].isdecimal() else ""
    pattern = re.compile(left + re.escape(needle) + right)
    matches = []
    for deadline in data["items"]:
        text = " ".join(str(deadline.get(field) or "") for field in ("subject", "description", "due_date"))
        if pattern.search(_deadline_search_text(text)):
            matches.append(deadline)
    return matches


@tool("study.read", moodle=True)
async def grades(ctx, course_id: int = 0):
    """Баллы, цели и работы. Без course_id возвращает список курсов."""
    if course_id:
        return await sdo.api_sdo_course(course_id, ctx.user)
    return await sdo.api_sdo_grades(False, ctx.user)


@tool("study.read", moodle=True)
async def assignment(ctx, cmid: int, module: Literal["assign", "quiz"] = "assign"):
    """Описание и статус задания или теста из sdo_activity. files — исходники, mine — свой ответ.

    Если есть submission_unavailable_reason, покажи причину отдельно от статуса ответа.
    """
    page = await sdo.api_sdo_task(cmid, ctx.request, module, ctx.user)
    for group in ("files", "mine"):
        for item in page[group]:
            path = urlsplit(item.pop("dl")).path
            if "files.read" in ctx.grant["scopes"].split():
                ticket = path.split("/sdl/", 1)[1].split("/", 1)[0]
                item["download_url"] = download_link(ctx, "sdo", ticket, item["name"])
    page["open_in_app"] = f"{issuer()}/app?tab=study&cmid={cmid}&module={module}"
    return page


@tool("files.read")
async def course_materials(ctx, subject: str = "", query: str = ""):
    """Для задания из чата или Telegram найди лекции по предмету, затем читай страницы или скачай исходник."""
    data = await files.api_files(subject, query, ctx.user)
    return [
        dict(f, download_url=download_link(ctx, "material", f["id"], f["file_name"] or f["title"]))
        for f in data["items"]
        if not subject or f["subject"].casefold() == subject.casefold()
    ]


@dataclass
class VisualPage:
    metadata: dict
    jpeg: str


_pdf_slots = asyncio.Semaphore(2)


@tool("files.read")
async def lecture_page(ctx, file_id: int, page: StrictInt = 1, mode: Literal["text", "visual"] = "text"):
    """Для PDF — точная физическая страница с 1 и её текстовый слой. Для формул и сканов явно запроси
    mode=visual: получишь изображение этой страницы PDF. Для других материалов — текст из индекса.
    При ответе укажи название и страницу."""
    material = await visible_material(file_id, ctx.user)
    if page < 1:
        raise HTTPException(400, "Номер страницы должен быть не меньше 1.")
    if not (material.get("file_name") or material["title"]).lower().endswith(".pdf"):
        if mode == "visual":
            raise HTTPException(400, "Визуальный просмотр доступен для PDF.")
        result = await files.api_file_page(file_id, page, ctx.request, ctx.user)
        if result["page"] != page:
            raise HTTPException(400, "Такой страницы в материале нет.")
        result.pop("image", None)
        return result

    if _pdf_slots.locked():
        raise HTTPException(429, "Сейчас обрабатываются другие PDF. Попробуй чуть позже.")
    async with _pdf_slots:
        try:
            async with asyncio.timeout(20):
                source = await files.pdf_source(material)
            details = await pdf_page.read(source, page, mode == "visual")
        except pdf_page.PageError as e:
            raise HTTPException(422, str(e)) from e
        except (TimeoutError, OSError) as e:
            raise HTTPException(503, "Не удалось получить страницу PDF.") from e

    # За время загрузки или рендера могли отозвать разрешение либо скрыть материал.
    token = ctx.request.headers["authorization"][7:]
    await check_access(await store.grant(token=token), "files.read")
    current = await visible_material(file_id, ctx.user)
    if current["file_id"] != material["file_id"]:
        raise HTTPException(409, "Оригинал лекции изменился. Запроси страницу заново.")
    details.update(id=file_id, title=current["title"])
    if mode == "visual":
        jpeg = details.pop("jpeg")
        return VisualPage(details, jpeg)
    return details


@tool("files.read")
async def lecture_text(ctx, file_id: int, offset: int = 0):
    """Читай извлечённый текст лекции частями, даже если у клиента нет доступа к ссылкам."""
    from database.files import get_file_text

    material = await visible_material(file_id, ctx.user)
    content = await get_file_text(file_id)
    if not content:
        raise HTTPException(404, "Текст ещё не извлечён. Скачай оригинал через course_materials.")
    offset = max(0, offset)
    end = offset + 12000
    return {
        "file_id": file_id,
        "title": material["title"],
        "text": content[offset:end],
        "next_offset": end if end < len(content) else None,
    }


@tool("files.read")
async def search_lectures(ctx, subject: str, query: str):
    """Поиск фрагментов лекций предмета. Если индекс не готов, используй course_materials."""
    allowed = await course_materials(ctx, subject)
    ids = {item["id"] for item in allowed}
    data = await files.api_lecture_search(query, subject, ctx.user)
    return dict(data, items=[item for item in data["items"] if item["file_id"] in ids])


@tool("settings.write", moodle=True)
async def set_goal(ctx, course_id: int, label: str | None):
    """Изменить личную целевую оценку по курсу."""
    return await sdo.api_sdo_goal(course_id, sdo.Goal(label=label), ctx.user)


@tool("settings.write")
async def mark_deadline(ctx, deadline_id: int, done: bool):
    """Поставить личную отметку выполнения. Сдача в СДО — отдельное действие."""
    return await deadlines.api_deadline_toggle(deadline_id, deadlines.ToggleBody(done=done), ctx.user)


@tool("settings.write")
async def remind(ctx, deadline_id: int, preset: Literal["1d", "3h", "1h"]):
    """Поставить напоминание о дедлайне."""
    return await deadlines.api_deadline_remind(deadline_id, deadlines.RemindBody(preset=preset), ctx.user)


@tool("settings.write")
async def remove_reminder(ctx, deadline_id: int, at: str):
    """Удалить своё напоминание с указанным временем."""
    return await deadlines.api_deadline_unremind(deadline_id, at, ctx.user)


@tool("study.read", moodle=True)
async def submission_rules(ctx, cmid: int):
    """Проверить правила сдачи перед подготовкой файла."""
    return await sdo.api_sdo_submit_rules(cmid, 0, ctx.user)


class HostFile(BaseModel):
    download_url: str
    file_id: str
    model_config = ConfigDict(extra="forbid")
    mime_type: str = ""
    file_name: str = ""


async def provider_bytes(client, host_file, *, confirmed=False):
    url = urlsplit(host_file.download_url)
    configured_hosts = clients()[client].get("file_hosts", [])
    hosts = set()
    if isinstance(configured_hosts, list):
        hosts.update(host for host in configured_hosts if isinstance(host, str))
    limit = ai_pilot.MAX_FILE if confirmed else MAX_BYTES
    if confirmed and client == "chatgpt":
        hosts.add("files.oaiusercontent.com")
    if (url.scheme != "https" or url.hostname not in hosts or url.port not in (443, None)
            or url.username is not None or url.password is not None):
        raise HTTPException(400, "Источник файла не настроен для этого клиента")
    headers = {"Accept-Encoding": "identity"} if confirmed else None
    data = bytearray()
    async with (
        httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as transport,
        transport.stream("GET", host_file.download_url, headers=headers) as response,
    ):
        if response.status_code != 200:
            raise HTTPException(400, "Ссылка провайдера уже недоступна")
        if confirmed and response.headers.get("content-encoding", "identity").lower() != "identity":
            raise HTTPException(400, "Провайдер прислал файл в неподдерживаемом формате передачи")
        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
            if len(data) + len(chunk) > limit:
                raise HTTPException(413, f"Файл больше {limit // (1024 * 1024)} МБ")
            data.extend(chunk)
    return bytes(data)


def attached_file_operation(key):
    return str(UUID(hex=store.digest("attach:" + key)[:32]))


@tool("submit.write", moodle=True)
async def submit_file(ctx, cmid: int, name: str, file: HostFile, replace: bool = False):
    """Передать подготовленный файл по ссылке клиента. replace удаляет прежние файлы ответа."""
    staged = pilot.restricted(ctx.grant)
    if staged:
        binding = ctx.request.state.ai_moodle_binding
        _, cookie = await ai_pilot.personal_login(ctx.user["id"], binding)
        await ai_pilot.check_upload_format(cookie, cmid, name)
    try:
        data = await provider_bytes(ctx.grant["client"], file, confirmed=staged)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise HTTPException(400, "Не удалось получить файл от провайдера") from None
    if staged:
        operation = attached_file_operation(ctx.request.state.ai_operation)
        return await ai_pilot.stage_file(ctx.grant, cmid, name, operation, binding, data)
    encoded = base64.b64encode(data).decode()
    return await sdo.api_sdo_submit(sdo.SdoSubmit(cmid=cmid, name=name, data=encoded, replace=replace), ctx.user)


@tool("submit.write", moodle=True)
async def submit_bytes(ctx, cmid: int, files: list[sdo.SdoFile], replace: bool = False):
    """Сдать готовые файлы из песочницы (данные в base64). Повторяй с прежним operation_id."""
    return await sdo.api_sdo_submit(sdo.SdoSubmit(cmid=cmid, files=files, replace=replace), ctx.user)


@tool("study.read")
async def operation_status(ctx, operation_id: UUID):
    """Проверить операцию. Если итог неизвестен, открой assignment для текущего статуса СДО."""
    if pilot.restricted(ctx.grant):
        staged = await ai_submission_pilot.get(ctx.user["id"], str(operation_id))
        if staged and staged["grant_id"] == ctx.grant["id"]:
            ai_pilot.require_permit(ctx.grant, staged["cmid"])
            return {"state": staged["state"], "cmid": staged["cmid"], "operation_id": str(operation_id),
                    **({"detail": staged["detail"]} if staged["state"] == "rejected" else {})}
    row = await store.operation_status(ctx.user["id"], ctx.grant["client"], str(operation_id))
    if not row:
        raise HTTPException(404, "Операция не найдена")
    if row["cmid"]:
        row["open_in_app"] = f"{issuer()}/app?tab=study&cmid={row['cmid']}"
        if row["state"] in ("pending", "unknown"):
            await personal_moodle(ctx.user["id"])
            current = await sdo.api_sdo_task(row["cmid"], ctx.request, "assign", ctx.user)
            row["current_assignment"] = {k: current.get(k) for k in ("submitted", "draft", "status")}
    return row


@tool("submit.write", moodle=True)
async def prepare_upload(ctx, cmid: int, name: str, replace: bool = False):
    """Для песочницы с сетью: дай ей выполнить PUT готового файла по upload_url. PUT сдаёт ответ в СДО."""
    gid = ctx.grant["id"]
    key = str(ctx.request.state.ai_operation)
    restricted = pilot.restricted(ctx.grant)
    ticket_fields = ["upload", gid, cmid, name, replace, key]
    if restricted:
        ai_pilot.require_permit(ctx.grant, cmid)
        ai_pilot.check_name(name)
        if replace:
            raise HTTPException(403, "При пробной сдаче нельзя заменить прежние файлы")
        binding = ctx.request.state.ai_moodle_binding
        _, cookie = await ai_pilot.personal_login(ctx.user["id"], binding)
        await ai_pilot.check_upload_format(cookie, cmid, name)
        ticket_fields = ["pilot_upload", gid, cmid, name, replace, key, binding]
    payload = json.dumps(ticket_fields).encode()
    ticket = cipher().encrypt(payload).decode()
    return {
        "upload_url": issuer() + "/ai/upload/" + ticket,
        "method": "PUT",
        "expires_in": 600,
        "state": "awaiting_upload",
        **({"next": "PUT подготовит файл. Открой confirmation_url и лично подтверди отправку в Капибаре."} if restricted else {}),
        "upload_operation": str(UUID(hex=store.digest("put:" + key)[:32])),
    }


@router.put("/ai/upload/{ticket}")
async def upload(ticket: str, request: Request):
    try:
        kind, gid, cmid, name, replace, key, *bindings = json.loads(cipher().decrypt(ticket.encode(), ttl=600))
        if kind == "pilot_upload":
            if len(bindings) != 1 or not isinstance(bindings[0], str) or not bindings[0]:
                raise ValueError()
        elif kind != "upload" or bindings:
            raise ValueError()
    except (InvalidToken, ValueError, TypeError):
        raise HTTPException(410, "Запроси новую ссылку загрузки") from None
    grant = await store.grant(grant_id=gid)
    await check_access(grant, "submit.write")
    if (kind == "pilot_upload") != pilot.restricted(grant):
        raise HTTPException(403, "Запроси новую ссылку для этого режима сдачи")
    if kind == "pilot_upload":
        ai_pilot.require_permit(grant, cmid)
        if replace:
            raise HTTPException(403, "Замена файлов недоступна")
        operation = str(UUID(hex=store.digest("put:" + key)[:32]))
        return await ai_pilot.receive(request, grant, cmid, name, operation, bindings[0])
    await personal_moodle(grant["user_id"])
    data = await request.body()
    if not data or len(data) > MAX_BYTES:
        raise HTTPException(400, "Пустой или слишком большой файл")
    ctx = Context(grant, {"id": grant["user_id"], "via": "personal_ai"}, request)
    await enter(grant["user_id"])
    op = str(UUID(hex=store.digest("put:" + key)[:32]))
    return await call_tool(
        ctx,
        "submit_bytes",
        {
            "cmid": cmid,
            "replace": replace,
            "operation_id": op,
            "files": [{"name": name, "data": base64.b64encode(data).decode()}],
        },
    )


async def call_tool(ctx, name, arguments):
    fn, scope, model, moodle = TOOLS[name]
    await check_access(ctx.grant, scope)
    args = model.model_validate(arguments)
    restricted_upload = scope == "submit.write" and pilot.restricted(ctx.grant)
    attached = restricted_upload and name == "submit_file" and pilot.confirmed_grant(ctx.grant)
    if restricted_upload:
        if (name != "prepare_upload" and not attached) or args.replace:
            raise HTTPException(403, "Подготовь один новый файл и подтверди сдачу в Капибаре")
        if not 0 < args.cmid < 2**63:
            raise HTTPException(400, "Укажи номер задания из СДО")
        ai_pilot.require_permit(ctx.grant, args.cmid)
        ai_pilot.check_name(args.name)
        binding, _ = await ai_pilot.personal_login(ctx.user["id"])
        ctx.request.state.ai_moodle_binding = binding
    elif moodle:
        await personal_moodle(ctx.user["id"])
    values = dict(args)
    if not scope.endswith(".write"):
        return await fn(ctx, **values)
    key = str(values.pop("operation_id"))
    ctx.request.state.ai_operation = key
    identity = (ctx.user["id"], ctx.grant["client"], key)
    fingerprint_input = name + json.dumps(args.model_dump(mode="json"), sort_keys=True)
    if restricted_upload:
        fingerprint_input += ":" + ctx.request.state.ai_moodle_binding
    fingerprint = store.digest(fingerprint_input)
    cmid = values.get("cmid") if not restricted_upload and name in {"submit_file", "submit_bytes"} else None
    created, row = await store.reserve(*identity, name, fingerprint, cmid)
    if row is None:
        raise HTTPException(409, "В это задание уже отправляется ответ. Дождись результата.")
    if not created:
        if row[0] != fingerprint:
            raise HTTPException(409, "Номер операции уже занят")
        if attached:
            operation = attached_file_operation(key)
            staged = await ai_submission_pilot.get(ctx.user["id"], operation)
            if (staged and staged["grant_id"] == ctx.grant["id"]
                    and staged["moodle_binding"] == ctx.request.state.ai_moodle_binding):
                if staged["state"] == "awaiting_confirmation":
                    return {"state": staged["state"], "operation_id": operation,
                            "confirmation_url": issuer() + "/my-ai/submission/#" + operation}
                return {"state": staged["state"], "operation_id": operation}
            receipt = await store.operation_status(ctx.user["id"], ctx.grant["client"], operation)
            if receipt and receipt["cmid"] == args.cmid:
                return {"state": receipt["state"], "operation_id": operation}
            if row[1] == "awaiting_confirmation":
                raise HTTPException(410, "Время подтверждения истекло. Подготовь файл заново")
        # Подготовку ссылки можно повторить. Сохраняем итог новой проверки формы.
        if name != "prepare_upload":
            if row[2]:
                return json.loads(row[2])
            return {"operation_id": key, "state": "unknown", "detail": "Проверь статус задания перед новой сдачей"}
    try:
        result = await fn(ctx, **values)
    except HTTPException as e:
        # В пилоте prepare_upload только читает правила и выдаёт ссылку.
        state = "unknown" if e.status_code >= 500 and not restricted_upload else "rejected"
        await store.finish(*identity, state, json.dumps({"state": state, "operation_id": key}))
        raise
    state = result.get("state", "ok")
    # Keep only status, never submitted content, goal details or signed links.
    receipt = {"operation_id": result["operation_id"] if attached else key, "state": state}
    await store.finish(*identity, state, json.dumps(receipt))
    return dict(result, operation_id=receipt["operation_id"])


def descriptor(name, *, staged=False):
    fn, scope, model, _ = TOOLS[name]
    description = fn.__doc__
    if staged and name == "prepare_upload":
        description = ("Подготовить один файл. PUT по ссылке сохраняет файл для проверки. "
                       "Покажи пользователю confirmation_url: отправку он подтверждает в Капибаре.")
    if staged and name == "submit_file":
        description = ("Передать один прикреплённый файл для проверки. Покажи пользователю confirmation_url: "
                       "отправку он подтверждает в Капибаре.")
    result = {
        "name": name,
        "description": description,
        "inputSchema": model.model_json_schema(),
        "annotations": {
            "readOnlyHint": scope.endswith(".read"),
            "destructiveHint": scope == "submit.write",
            "openWorldHint": True,
        },
    }
    result["_meta"] = {"securitySchemes": [{"type": "oauth2", "scopes": [scope]}]}
    if name == "submit_file":
        result["_meta"]["openai/fileParams"] = ["file"]
    return result


@router.get("/mcp")
async def mcp_stream():
    return Response(status_code=405, headers={"Allow": "POST"})


@router.post("/mcp")
async def mcp(request: Request):
    auth = request.headers.get("authorization", "")
    grant = await store.grant(token=auth[7:]) if auth.lower().startswith("bearer ") else None
    await check_access(grant)
    assert grant is not None
    if not ratelimit.allow("personal_ai", grant["user_id"]):
        raise HTTPException(429, "Слишком много запросов", headers={"Retry-After": "60"})
    if request.headers.get("origin") and request.headers["origin"] != issuer():
        raise HTTPException(403, "Недопустимый источник")
    try:
        msg = await request.json()
    except ValueError:
        msg = None
    rid = msg.get("id") if isinstance(msg, dict) else None

    def error(code, message):
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("params", {}), dict):
        return error(-32600, "Invalid request")
    method, params = msg.get("method"), msg.get("params", {})
    if "id" not in msg:
        return Response(status_code=202)
    result: dict
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in VERSIONS else VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "kapibara", "version": "1.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        restricted = pilot.restricted(grant)
        can_submit = pilot.submission_expires_at(grant) is not None if restricted else clients()[grant["client"]].get("submit")
        permitted_uploads = {"prepare_upload"}
        if restricted and pilot.confirmed_grant(grant):
            permitted_uploads.add("submit_file")
        result = {
            "tools": [
                descriptor(n, staged=restricted)
                for n, (_, scope, _, _) in TOOLS.items()
                if scope in grant["scopes"].split() and
                (scope != "submit.write" or (can_submit and (not restricted or n in permitted_uploads)))
            ]
        }
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return error(-32602, "Unknown tool")
        await enter(grant["user_id"])
        await apply_for(grant["user_id"])
        ctx = Context(grant, {"id": grant["user_id"], "via": "personal_ai"}, request)
        started = time.monotonic()
        try:
            data = await call_tool(ctx, name, params.get("arguments", {}))
        except ValidationError:
            return error(-32602, "Invalid tool arguments")
        except HTTPException as e:
            result = {"isError": True, "content": [{"type": "text", "text": str(e.detail)}]}
        else:
            metadata = data.metadata if isinstance(data, VisualPage) else data
            content = [{"type": "text", "text": json.dumps(metadata, ensure_ascii=False)}]
            if isinstance(data, VisualPage):
                content.append({"type": "image", "mimeType": "image/jpeg", "data": data.jpeg})
            result = {"content": content}
            with aside(logger, "счётчик успешных обращений MCP"):
                if str(grant["user_id"]) not in excluded_accounts():
                    await ai_usage.tool_success(grant)
        logger.info(
            "MCP client=%s tool=%s outcome=%s elapsed_ms=%d",
            grant["client"],
            name,
            "error" if result.get("isError") else "ok",
            (time.monotonic() - started) * 1000,
        )
    else:
        return error(-32601, "Method not found")
    return {"jsonrpc": "2.0", "id": rid, "result": result}

"""Подключение личного ИИ: OAuth с PKCE и управление разрешениями."""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict

from database import ai_connections as store, ai_usage
from kapibara.core.errors import aside
from kapibara.features.ai import submission_pilot as pilot
from kapibara.features.billing.plans import has_plus
from kapibara.features.privacy import privacy
from webapp import deps
from webapp.deps import CurrentUser

logger = logging.getLogger(__name__)
router = APIRouter()
NAMES = {"chatgpt": "ChatGPT", "claude": "Claude", "gemini": "Gemini", "qwen": "Qwen", "kimi": "Kimi"}
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
RIGHTS = ("study.read", "files.read", "settings.write", "submit.write")


def issuer():
    url = urlsplit(deps.WEBAPP_URL or "https://www.uiboshki.ru")
    return f"{url.scheme}://{url.netloc}"


def clients():
    return json.loads(os.getenv("PERSONAL_AI_CLIENTS") or "{}")


def _claude_manual_ready(cfg):
    redirects = cfg.get("redirects")
    return (
        cfg.get("manual_ready") is True
        and cfg.get("manual") is True
        and cfg.get("secret", "") == ""
        and isinstance(redirects, list)
        and CLAUDE_CALLBACK in redirects
    )


def promo_window():
    start = int(os.getenv("PERSONAL_AI_LAUNCH_AT") or 0)
    end = os.getenv("PERSONAL_AI_PROMO_END_AT")
    if end:
        return start, int(end)
    return start, start + 30 * 86400 if start else None


async def eligible(uid):
    reviewers = (os.getenv("PERSONAL_AI_REVIEWERS") or "").split(",")
    if str(uid) in reviewers:
        return True
    now = time.time()
    start, end = promo_window()
    return end is not None and now >= start and (now < end or await has_plus(uid))


def excluded_accounts():
    # Демо-вход изолирован middleware ReviewDemo до обращения к этим маршрутам.
    excluded = {item.strip() for item in (os.getenv("PERSONAL_AI_REVIEWERS") or "").split(",")}
    permit = pilot.current()
    if permit:
        excluded.add(str(permit.user_id))
    return frozenset(excluded)


async def offer_hint(uid):
    config = clients()
    chatgpt = config.get("chatgpt", {})
    callbacks = chatgpt.get("redirects")
    ready = (
        (isinstance(callbacks, list) and bool(callbacks)
         and (chatgpt.get("manual") is True or bool(chatgpt.get("listing"))))
        or _claude_manual_ready(config.get("claude", {}))
    )
    return ready and await eligible(uid) and await ai_usage.available(uid)


class HintEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: Literal["show", "open"]


@router.post("/api/my-ai/hint")
async def hint(body: HintEvent, user: dict = CurrentUser):
    uid = user["id"]
    if body.event == "show" and not await offer_hint(uid):
        return {"ok": False}
    return {"ok": await ai_usage.hint(uid, body.event, count=str(uid) not in excluded_accounts())}


async def check_access(grant, scope=None):
    if not grant or grant["client"] not in clients():
        raise HTTPException(
            401,
            "Подключи ИИ в Капибаре",
            headers={"WWW-Authenticate": f'Bearer resource_metadata="{issuer()}/.well-known/oauth-protected-resource/mcp"'},
        )
    if await privacy.blocked(grant["user_id"]) or not await eligible(grant["user_id"]):
        raise HTTPException(403, "Доступ приостановлен. Открой раздел «Подключение AI-агента» в Капибаре.")
    if scope and scope not in grant["scopes"].split():
        raise HTTPException(403, "Разрешение не выдано")
    if scope == "submit.write" and pilot.restricted(grant):
        if pilot.submission_expires_at(grant) is None:
            raise HTTPException(403, "Сдача недоступна для этого подключения. Подключи ChatGPT заново и проверь разрешения.")
    elif scope == "submit.write" and not clients()[grant["client"]].get("submit", False):
        raise HTTPException(403, "Сдача через этот клиент выключена")


@router.get("/.well-known/oauth-protected-resource/mcp")
@router.get("/.well-known/oauth-protected-resource")
async def resource_metadata():
    return {"resource": issuer() + "/mcp", "authorization_servers": [issuer()], "scopes_supported": RIGHTS}


@router.get("/.well-known/oauth-authorization-server")
async def oauth_metadata():
    return {
        "issuer": issuer(),
        "authorization_response_iss_parameter_supported": True,
        "authorization_endpoint": issuer() + "/ai/authorize",
        "token_endpoint": issuer() + "/ai/token",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "scopes_supported": RIGHTS,
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "registration_endpoint": issuer() + "/ai/register",
        "code_challenge_methods_supported": ["S256"],
    }


class Registration(BaseModel):
    redirect_uris: list[str]
    token_endpoint_auth_method: str = "none"


@router.post("/ai/register", status_code=201)
async def register(body: Registration):
    # Only published clients and their registered redirects can obtain a branded connection.
    matches = [
        key
        for key, cfg in clients().items()
        if key in NAMES
        and cfg.get("secret", "") == ""
        and isinstance(cfg.get("redirects"), list)
        and body.redirect_uris
        and set(body.redirect_uris) <= set(cfg.get("redirects", []))
    ]
    if len(matches) != 1:
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
    # RFC 7591 §3.2.1: для публичного клиента возвращаем фактически доступный
    # метод. Секреты не выдаём. При обмене по-прежнему обязателен S256.
    public_claude = (
        matches == ["claude"] and body.redirect_uris == [CLAUDE_CALLBACK]
        and body.token_endpoint_auth_method in {"client_secret_basic", "client_secret_post"}
    )
    if body.token_endpoint_auth_method != "none" and not public_claude:
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
    return {
        "client_id": matches[0],
        "redirect_uris": body.redirect_uris,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }


def _validate_redirect(params):
    cfg = clients().get(params.get("client_id"))
    if not cfg or params.get("client_id") not in NAMES or params.get("redirect_uri") not in cfg.get("redirects", ()):
        raise HTTPException(400, "Неизвестный клиент или адрес возврата")


def _requested_scopes(params):
    if params.get("response_type") != "code":
        return (), "unsupported_response_type"
    if (
        params.get("code_challenge_method") != "S256"
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.get("code_challenge", ""))
        or params.get("resource", issuer() + "/mcp") != issuer() + "/mcp"
    ):
        return (), "invalid_request"
    scopes = params.get("scope", " ".join(RIGHTS)).split()
    if not scopes or set(scopes) - set(RIGHTS):
        return (), "invalid_scope"
    return scopes, None


def _authorization_response(params, **query):
    # RFC 9207: OAuth clients verify the exact issuer on both code and error responses.
    dest = urlsplit(params["redirect_uri"])
    reserved = {"iss", "state", "code", "error", "error_description", "error_uri"}
    pairs = [(key, value) for key, value in parse_qsl(dest.query, keep_blank_values=True) if key not in reserved]
    if "state" in params:
        query["state"] = params["state"]
    return dest._replace(query=urlencode([*pairs, *query.items(), ("iss", issuer())])).geturl()


@router.get("/ai/authorize")
async def authorize(request: Request):
    p = request.query_params
    _validate_redirect(p)
    _, error = _requested_scopes(p)
    url = _authorization_response(p, error=error) if error else "/my-ai/#" + urlencode(p)
    return RedirectResponse(url, headers={"Cache-Control": "no-store"})


class Consent(BaseModel):
    params: dict[str, str]
    scopes: list[str]
    pilot_tag: str | None = None


@router.post("/api/my-ai/consent")
async def consent(body: Consent, user: dict = CurrentUser):
    p = body.params
    _validate_redirect(p)
    requested, error = _requested_scopes(p)
    if error:
        raise HTTPException(400, "Недействительный запрос OAuth")
    if not body.scopes:
        return {"redirect": _authorization_response(p, error="access_denied")}
    selectable = set(requested)
    confirmed = p["client_id"] == "chatgpt" and pilot.confirmation_enabled()
    if confirmed:
        # Сервер может добавить право только по явному выбору владельца данных.
        # Ответ /ai/token возвращает фактически выданный список scope.
        selectable.add("submit.write")
    if set(body.scopes) - selectable or not await eligible(user["id"]):
        raise HTTPException(403, "Доступ не выдан")
    tag = None
    if p["client_id"] == "chatgpt" and "submit.write" in body.scopes and (pilot.configured() or body.pilot_tag):
        tag = pilot.enrollment(user["id"]).get("tag")
        if not tag or tag != body.pilot_tag:
            raise HTTPException(403, "Открой новое подключение и подтверди временный допуск")
    elif confirmed and "submit.write" in body.scopes:
        tag = pilot.CONFIRMED_TAG
    code = await store.issue(
        user["id"], p["client_id"], p["redirect_uri"], p["code_challenge"], " ".join(sorted(set(body.scopes))),
        scope_chosen_at=int(time.time()) if tag else None, pilot_tag=tag,
    )
    return {"redirect": _authorization_response(p, code=code)}


@router.post("/ai/token")
async def token(request: Request):
    try:
        p = dict(parse_qsl((await request.body()).decode(), max_num_fields=16))
    except (UnicodeError, ValueError):
        p = {}
    basic = request.headers.get("authorization", "")
    supplied = p.get("client_secret", "")
    if basic.lower().startswith("basic "):
        try:
            p["client_id"], supplied = base64.b64decode(basic[6:], validate=True).decode().split(":", 1)
        except (ValueError, UnicodeError):
            return JSONResponse({"error": "invalid_client"}, status_code=401)
    expected = clients().get(p.get("client_id"), {}).get("secret", "")
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        return JSONResponse({"error": "invalid_client"}, status_code=401)
    kind = p.get("grant_type")
    reply = None
    if p.get("client_id") in clients() and p.get("resource", issuer() + "/mcp") == issuer() + "/mcp":
        if kind == "authorization_code" and re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", p.get("code_verifier", "")):
            challenge = base64.urlsafe_b64encode(hashlib.sha256(p["code_verifier"].encode()).digest()).decode().rstrip("=")
            reply = await store.exchange(
                p["client_id"], p.get("code", ""), p.get("redirect_uri", ""), challenge,
                excluded=excluded_accounts(),
            )
        elif kind == "refresh_token":
            reply = await store.exchange(p["client_id"], p.get("refresh_token", ""), "", "", refresh=True)
    if reply:
        logging.getLogger(__name__).info("MCP client=%s grant=%s outcome=ok", p["client_id"], kind)
    return JSONResponse(
        reply or {"error": "invalid_grant"}, status_code=200 if reply else 400, headers={"Cache-Control": "no-store"}
    )


@router.get("/api/my-ai")
async def manage(user: dict = CurrentUser):
    grants, history = await store.overview(user["id"])
    with aside(logger, "открытие раздела подключений"):
        await ai_usage.hint(user["id"], "visit")
    config = clients()
    return {
        "account": user.get("first_name") or str(user["id"]),
        "eligible": await eligible(user["id"]),
        "mcp_url": issuer() + "/mcp",
        **({"submission_pilot": pilot.enrollment(user["id"])} if pilot.configured() else {}),
        **({"submission_confirmation": True} if pilot.confirmation_enabled() else {}),
        "promo_end": promo_window()[1],
        "connections": grants,
        "history": history,
        "clients": [
            {
                "id": k,
                "name": v,
                "manual": config.get(k, {}).get("manual", False),
                **({"manual_ready": _claude_manual_ready(config.get(k, {}))} if k == "claude" else {}),
                "url": config.get(k, {}).get("listing"),
                "details": config.get(k, {}).get("details", "Подключение проходит проверку"),
            }
            for k, v in NAMES.items()
        ],
    }


@router.delete("/api/my-ai/{client}")
async def revoke(client: str, remove_scope: str = "", user: dict = CurrentUser):
    if remove_scope and remove_scope not in RIGHTS:
        raise HTTPException(400, "Неизвестное разрешение")
    await store.restrict(user["id"], client, remove_scope, count=str(user["id"]) not in excluded_accounts())
    return {"ok": True}

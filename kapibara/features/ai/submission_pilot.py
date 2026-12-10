"""Доступ ChatGPT к подготовке файла с личным подтверждением сдачи."""

import hashlib
import json
import os
import time
from dataclasses import dataclass

ENV = "PERSONAL_AI_SUBMIT_PILOT"
CONFIRMED_TAG = "chatgpt-confirmed-v1"
MAX_WINDOW = 24 * 3600
FILE_TTL = 600


@dataclass(frozen=True)
class Permit:
    user_id: int
    cmid: int
    starts_at: int
    expires_at: int
    grant_id: int | None = None

    @property
    def tag(self) -> str:
        # Закрепление конкретного нового подключения не меняет условия согласия.
        return hashlib.sha256(f"v1:{self.user_id}:{self.cmid}:{self.starts_at}:{self.expires_at}".encode()).hexdigest()

    def permits(self, grant: dict) -> bool:
        chosen = grant.get("scope_chosen_at")
        return (grant["client"] == "chatgpt" and grant["user_id"] == self.user_id
                and grant["id"] == self.grant_id and "submit.write" in grant["scopes"].split()
                and grant.get("pilot_tag") == self.tag and isinstance(chosen, (int, float)) and not isinstance(chosen, bool)
                and self.starts_at <= chosen < self.expires_at)


def configured() -> bool:
    return bool(os.getenv(ENV))


def confirmation_enabled() -> bool:
    return os.getenv("PERSONAL_AI_CHATGPT_CONFIRM_SUBMISSION") == "1" and not configured()


def restricted(grant: dict) -> bool:
    # После снятия пилота ранее ограниченный грант не становится общим.
    return grant["client"] == "chatgpt" and (
        configured() or confirmation_enabled() or bool(grant.get("pilot_tag"))
    )


def confirmed_grant(grant: dict) -> bool:
    return (confirmation_enabled() and grant.get("client") == "chatgpt"
            and grant.get("pilot_tag") == CONFIRMED_TAG and grant.get("scope_chosen_at") is not None
            and "submit.write" in grant["scopes"].split())


def submission_expires_at(grant: dict | None, cmid: int | None = None) -> int | None:
    if not grant or (cmid is not None and cmid <= 0):
        return None
    if confirmed_grant(grant):
        expires = grant["refresh_until"]
        return expires if expires and expires > time.time() else None
    permit = current()
    if permit and (cmid is None or permit.cmid == cmid) and permit.permits(grant):
        return permit.expires_at
    return None


def current() -> Permit | None:
    raw = os.getenv(ENV)
    if not raw:
        return None
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    fields = {"user_id", "cmid", "starts_at", "expires_at"}
    if (not isinstance(values, dict) or not fields <= values.keys() <= fields | {"grant_id"}
            or any(type(values[key]) is not int or not 0 < values[key] < 2**63 for key in fields)):
        return None
    gid = values.get("grant_id")
    if gid is not None and (type(gid) is not int or not 0 < gid < 2**63):
        return None
    permit = Permit(**values)
    if not permit.starts_at <= time.time() < permit.expires_at or permit.expires_at - permit.starts_at > MAX_WINDOW:
        return None
    return permit


def enrollment(uid: int) -> dict:
    permit = current()
    if permit and permit.user_id == uid and permit.grant_id is None:
        return {"cmid": permit.cmid, "expires": permit.expires_at, "tag": permit.tag}
    return {}

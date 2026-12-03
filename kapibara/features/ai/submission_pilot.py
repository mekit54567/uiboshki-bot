"""Временный допуск одного заново подключённого ChatGPT к одному заданию."""

import hashlib
import json
import os
import time
from dataclasses import dataclass

ENV = "PERSONAL_AI_SUBMIT_PILOT"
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


def restricted(grant: dict) -> bool:
    # После снятия пилота ранее ограниченный грант не становится общим.
    return grant["client"] == "chatgpt" and (configured() or bool(grant.get("pilot_tag")))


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

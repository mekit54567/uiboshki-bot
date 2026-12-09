#!/usr/bin/env python3
"""Send the approved Capybara APK to RuStore moderation in manual release mode."""

from argparse import ArgumentParser
from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import datetime, UTC
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import sleep
import shutil

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ORIGIN = "https://public-api-m.rustore.ru"
READY_URL = "https://www.uiboshki.ru/ready"
PACKAGE = "ru.uiboshki.app"
VERSIONS = f"/public/v1/application/{PACKAGE}/version"
REVIEW_STATES = {"AUTO_CHECK", "TAKEN_FOR_MODERATION", "MODERATION", "READY_FOR_PUBLICATION"}
PUBLISHED_STATES = {"ACTIVE", "PARTIAL_ACTIVE", "PREVIOUS_ACTIVE"}


class StageError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise StageError(message)


def signed_request(key_id, private_key_b64, at=None):
    timestamp = (at or datetime.now(UTC)).isoformat(timespec="milliseconds")
    key_der = b64decode("".join(private_key_b64.split()), validate=True)
    key = serialization.load_der_private_key(key_der, password=None)
    require(isinstance(key, rsa.RSAPrivateKey), "Для RuStore нужен приватный RSA-ключ")
    signature = key.sign((key_id + timestamp).encode(), padding.PKCS1v15(), hashes.SHA512())
    return {"keyId": key_id, "timestamp": timestamp, "signature": b64encode(signature).decode()}


class Api:
    def __init__(self, client):
        self.client = client
        self.token = None

    def request(self, method, path, **kwargs):
        headers = {"Public-Token": self.token} if self.token else {}
        operation = f"{method} {path}"
        try:
            response = self.client.request(method, path, headers=headers, **kwargs)
            if response.status_code >= 400:
                raise StageError(f"{operation} вернул HTTP {response.status_code}")
            value = response.json()
        except (httpx.RequestError, ValueError) as error:
            raise StageError(f"{operation}: ответ не подтверждён ({type(error).__name__})") from None
        require(response.is_success and isinstance(value, dict) and value.get("code") == "OK",
                f"{operation}: RuStore не подтвердил операцию")
        return value

    def login(self, key_id, private_key_b64):
        token = self.request("POST", "/public/auth/", json=signed_request(key_id, private_key_b64))["body"]["jwe"]
        require(isinstance(token, str) and token, "RuStore не вернул токен")
        self.token = token

    def application_id(self):
        result = self.request("GET", "/public/v1/application", params={"appPackage": PACKAGE})["body"]
        matches = [item["appId"] for item in result["content"] if item.get("packageName") == PACKAGE]
        require(len(matches) == 1 and type(matches[0]) is int and matches[0] > 0,
                f"Область доступа ключа должна включать {PACKAGE}")
        return matches[0]

    def versions(self, testing_type, statuses=None):
        params = {"filterTestingType": testing_type, "size": 100}
        if statuses:
            params["versionStatuses"] = statuses
        for page in range(100):
            body = self.request("GET", VERSIONS, params={**params, "page": page})["body"]
            require(body["pageNumber"] == page, "RuStore вернул неожиданную страницу списка версий")
            yield from body["content"]
            if page + 1 >= body["totalPages"]:
                return
        raise StageError("Список версий превысил 100 страниц")

    def detail(self, version_id):
        path = f"/public/v2/application/{PACKAGE}/version/{version_id}"
        return self.request("GET", path)["body"]

    def create(self, notes, moderator_note):
        body = {"publishType": "MANUAL", "partialValue": 100, "whatsNew": notes}
        if moderator_note:
            body["moderInfo"] = moderator_note
        result = self.request("POST", VERSIONS, json=body)
        version_id = result.get("body", result.get("content"))
        if isinstance(version_id, dict):
            version_id = version_id.get("versionId")
        require(type(version_id) is int and version_id > 0, "RuStore не подтвердил ID созданного черновика")
        return version_id

    def upload(self, version_id, apk, upload_name):
        with apk.open("rb") as stream:
            self.request("POST", f"{VERSIONS}/{version_id}/apk", params={"isMainApk": "true"},
                         files={"file": (upload_name, stream, "application/vnd.android.package-archive")})

    def submit(self, version_id):
        self.request("POST", f"{VERSIONS}/{version_id}/commit")


def verify_ready(client, expected_sha):
    require(re.fullmatch(r"[0-9a-f]{40}", expected_sha), "Для проверки /ready нужен полный SHA выкладки")
    try:
        response = client.get(READY_URL)
        state = response.json()
    except (httpx.RequestError, ValueError):
        raise StageError("Не подтверждён доступ к публичному /ready") from None
    require(response.is_success and isinstance(state, dict) and state.get("ok") is True
            and state.get("db") is True and state.get("commit") in (expected_sha[:7], expected_sha),
            "Публичный /ready не подтвердил готовность и ожидаемый SHA выкладки")


def get_identity(apk, expected_version, expected_code, signer_sha256, aapt2, apksigner, expected_apk_sha256):
    badging = subprocess.run([aapt2, "dump", "badging", str(apk)], check=True, capture_output=True, text=True).stdout
    line = next((line for line in badging.splitlines() if line.startswith("package:")), "")
    fields = dict(re.findall(r"(\w+)='([^']*)'", line))
    expected = {"name": PACKAGE, "versionName": expected_version, "versionCode": str(expected_code)}
    require(all(fields.get(name) == value for name, value in expected.items()),
            "Пакет, версия или versionCode APK отличаются от ожидаемых")
    result = subprocess.run([apksigner, "verify", "--print-certs", str(apk)], check=True, capture_output=True, text=True)
    fingerprints = re.findall(r"^Signer #\d+ certificate SHA-256 digest: ([\da-fA-F]+)$", result.stdout, re.M)
    signer = signer_sha256.lower().replace(":", "")
    require(re.fullmatch(r"[\da-f]{64}", signer) and [value.lower() for value in fingerprints] == [signer]
            and "CN=Android Debug" not in result.stdout, "APK не подписан утверждённым ключом релиза")
    with apk.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    require(digest == expected_apk_sha256.lower(), "SHA-256 APK отличается от утверждённого артефакта CI")
    return {"package": PACKAGE, "versionName": expected_version, "versionCode": expected_code,
            "apkSha256": digest, "apkSize": apk.stat().st_size, "filename": f"kapibara-{expected_code}-{digest}.apk",
            "certificateSha256": signer}


@contextmanager
def staging_lock():
    path = Path("/tmp") / f"rustore-stage-{PACKAGE}-{os.getuid()}.lock"
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StageError("Пакет уже используется другим запуском") from None
        yield


def read_state(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_state(path, state, phase, **fields):
    state.update(phase=phase, **fields)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(state, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp, path)
            directory_fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temp.unlink(missing_ok=True)


def detail_matches(detail, state):
    require(detail["appId"] == state["appId"] and detail["versionId"] == state["versionId"]
            and detail["publishType"] == "MANUAL" and detail.get("partialValue") == 100
            and detail.get("testingType") in (None, "PRODUCTION")
            and sha256(detail["whatsNew"].encode()).hexdigest() == state["notesSha256"],
            "Черновик отличается от ожидаемого режима публикации или заметок")


def require_apk(detail, state):
    packages = detail.get("packages") or []
    require(len(packages) == 1, "RuStore должен показывать ровно один APK этого релиза")
    apk = packages[0]
    require(apk.get("isMainApk") is True and apk.get("verCode") == state["versionCode"]
            and apk.get("verName") == state["versionName"] and apk.get("size") == state["apkSize"]
            and apk.get("fileName") == state["filename"], "RuStore показывает другой APK")


def report(api, state, wait_seconds=0, wait_for_ready=True):
    require(state.get("package") == PACKAGE and type(state.get("versionId")) is int and state["versionId"] > 0,
            "В журнале нет подтверждённого ID версии для проверки")
    while True:
        detail = api.detail(state["versionId"])
        detail_matches(detail, state)
        require_apk(detail, state)
        status = detail["versionStatus"]
        if wait_seconds > 0 and state.get("phase") == "submit_pending" and status == "DRAFT":
            delay = min(wait_seconds, 2)
            sleep(delay)
            wait_seconds -= delay
            continue
        require(status in REVIEW_STATES or status in PUBLISHED_STATES,
                f"RuStore вернул состояние {status}, подтверждения модерации нет")
        if not wait_for_ready or status == "READY_FOR_PUBLICATION" or status in PUBLISHED_STATES or wait_seconds <= 0:
            return {"packageName": PACKAGE, "versionId": state["versionId"], "versionName": state["versionName"],
                    "versionCode": state["versionCode"], "publishType": "MANUAL", "versionStatus": status}
        delay = min(wait_seconds, 30)
        sleep(delay)
        wait_seconds -= delay


def stage(api, journal, apk, identity, notes, moderator_note, preflight):
    app_id = api.application_id()
    identity = {**identity, "appId": app_id, "notesSha256": sha256(notes.encode()).hexdigest(),
                "moderatorNoteSha256": sha256(moderator_note.encode()).hexdigest()}
    state = read_state(journal)
    require(not state or all(state.get(key) == value for key, value in identity.items()),
            "Журнал создан для другой версии, подписи, сборки или текста")
    if not state:
        versions = list(api.versions("ALL"))
        require(not any(item["versionStatus"] == "DRAFT" for item in versions)
                and not list(api.versions("BETA", "DRAFT")), "В RuStore уже есть черновик, проверьте его в консоли")
        active = [item for item in versions if item.get("testingType") not in ("ALPHA", "BETA", "alpha", "beta")
                  and item["versionStatus"] in {"ACTIVE", "PARTIAL_ACTIVE"}]
        require(active and all(type(item.get("versionCode")) is int and item["versionCode"] > 0 for item in active),
                "У приложения должна быть действующая опубликованная версия с известным versionCode")
        codes = [item["versionCode"] for item in versions if type(item.get("versionCode")) is int]
        require(codes and identity["versionCode"] > max(codes), "Текущий versionCode не следующий для RuStore")
        require(not any(item.get("versionName") == identity["versionName"] for item in versions),
                "Такая версия уже есть в RuStore")
        state = identity.copy()
        preflight()
        save_state(journal, state, "create_pending")
        version_id = api.create(notes, moderator_note)
        save_state(journal, state, "draft", versionId=version_id)
    require(state["phase"] != "create_pending", "Создание черновика не подтверждено. Сверьте его в RuStore Console")
    require(type(state.get("versionId")) is int and state["versionId"] > 0, "В журнале нет корректного ID черновика")
    detail = api.detail(state["versionId"])
    detail_matches(detail, state)
    if state["phase"] in {"submit_pending", "submitted"}:
        result = report(api, state)
        save_state(journal, state, "submitted", versionStatus=result["versionStatus"])
        return result
    require(detail["versionStatus"] == "DRAFT", "Версия больше не является черновиком")
    if state["phase"] == "draft":
        require(not detail.get("packages"), "В черновике уже есть APK. Проверьте его в RuStore Console")
        preflight()
        save_state(journal, state, "upload_pending")
        api.upload(state["versionId"], apk, state["filename"])
        detail = api.detail(state["versionId"])
        detail_matches(detail, state)
    require(state["phase"] == "upload_pending", "Неизвестный этап отправки версии")
    require(detail["versionStatus"] == "DRAFT", "Версия сменила состояние во время загрузки APK")
    require_apk(detail, state)
    preflight()
    save_state(journal, state, "submit_pending")
    api.submit(state["versionId"])
    result = report(api, state, wait_seconds=30, wait_for_ready=False)
    save_state(journal, state, "submitted", versionStatus=result["versionStatus"])
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    send = commands.add_parser("stage")
    send.add_argument("--ready-sha", required=True)
    send.add_argument("--apk", type=Path, required=True)
    send.add_argument("--apk-sha256", required=True)
    send.add_argument("--allow-create", action="store_true", help="создать черновик при первом запуске")
    send.add_argument("--version", required=True)
    send.add_argument("--version-code", type=int, required=True)
    send.add_argument("--signer-sha256", required=True)
    send.add_argument("--notes", type=Path, required=True)
    send.add_argument("--moderator-note", type=Path)
    send.add_argument("--aapt2", default="aapt2")
    send.add_argument("--apksigner", default="apksigner")
    status = commands.add_parser("status")
    status.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args()

    try:
        key_id = os.environ.get("RUSTORE_API_KEY_ID")
        key = os.environ.get("RUSTORE_API_PRIVATE_KEY_B64")
        require(key_id and key, "Требуются RUSTORE_API_KEY_ID и RUSTORE_API_PRIVATE_KEY_B64")
        with (httpx.Client(base_url=ORIGIN, timeout=httpx.Timeout(120, connect=10), trust_env=False) as client,
              httpx.Client(timeout=10, trust_env=False) as ready_client):
            api = Api(client)
            if args.action == "status":
                require(0 <= args.wait_seconds < 840, "Интервал ожидания должен быть от 0 до 839 секунд")
                api.login(key_id, key)
                result = report(api, read_state(args.journal), args.wait_seconds)
            else:
                notes = args.notes.read_text(encoding="utf-8").strip()
                moderator_note = args.moderator_note.read_text(encoding="utf-8").strip() if args.moderator_note else ""
                require(0 < len(notes) <= 5000 and len(moderator_note) <= 180,
                        "Текст об изменениях или заметка модератору выходит за допустимую длину")
                require(args.apk.suffix == ".apk" and args.apk.is_file() and args.version_code > 0,
                        "Нужны файл APK и положительный versionCode")
                with TemporaryDirectory(prefix="rustore-stage-") as temp, staging_lock():
                    require(args.allow_create or read_state(args.journal),
                            "Для создания черновика первым запуском явно укажи --allow-create")
                    apk = Path(temp) / "release.apk"
                    shutil.copyfile(args.apk, apk)
                    identity = get_identity(apk, args.version, args.version_code, args.signer_sha256,
                                            args.aapt2, args.apksigner, args.apk_sha256)
                    identity["readySha"] = args.ready_sha
                    verify_ready(ready_client, args.ready_sha)
                    api.login(key_id, key)
                    result = stage(api, args.journal, apk, identity, notes, moderator_note,
                                   lambda: verify_ready(ready_client, args.ready_sha))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except StageError as error:
        print(error, file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(f"Операция остановлена ({type(error).__name__}). Проверьте журнал и состояние в RuStore Console.",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

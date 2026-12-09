"""Подготовка карточки версии в App Store Connect через API.

    python tools/asc_listing.py --version 2.0.1 --whats-new docs/store/whats-new-2.0.1.md \
        --screens docs/store/screens/framed [--dry-run]

По умолчанию готовит версию iOS в состоянии «Подготовка к отправке»:
1. находит приложение по bundle id ru.uiboshki.app, находит версию или создаёт её
   (выпуск вручную);
2. прописывает «Что нового» в локали ru (и во всех остальных, что уже есть у версии);
3. для каждой папки скринов (appstore-6.9, appstore-6.3) очищает набор нужного размера
   и заливает файлы по порядку 1…N.
4. с --build-number выбирает указанную обработанную сборку iOS для этой версии.

С --beta-group-id добавляет сборку во внутреннюю группу TestFlight, с
--submit-for-review отправляет версию с ручным выпуском на App Review.
Оба действия требуют --build-number и, вне dry-run, --expected-deploy-sha.

Ключ — те же секреты, что у загрузки в TestFlight: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_P8
(переменные окружения; значения в логи не пишутся). Версия 2.0.1 появится в списке,
когда Apple обработает билд, но саму версию можно создать и раньше.
"""
import argparse
import hashlib
import os
import re
import sys
import time
from pathlib import Path

import httpx
import jwt

API = "https://api.appstoreconnect.apple.com"
READY_URL = "https://www.uiboshki.ru/ready"
BUNDLE_ID = "ru.uiboshki.app"
SUBMITTED_STATES = {"WAITING_FOR_REVIEW", "IN_REVIEW", "PENDING_DEVELOPER_RELEASE"}
REVIEW_RECEIVED_STATES = {"WAITING_FOR_REVIEW", "IN_REVIEW"}
INTERNAL_BETA_READY_STATES = {"READY_FOR_BETA_TESTING", "IN_BETA_TESTING"}
# App Store Connect использует старые идентификаторы размеров по API.
SETS = {
    "appstore-6.9": ("APP_IPHONE_67", (1320, 2868)),
    "appstore-6.3": ("APP_IPHONE_61", (1206, 2622)),
}


class AscError(RuntimeError):
    pass


def make_token(key_id: str, issuer: str, p8: str) -> str:
    now = int(time.time())
    payload = {"iss": issuer, "iat": now, "exp": now + 15 * 60, "aud": "appstoreconnect-v1"}
    return jwt.encode(payload, p8, algorithm="ES256", headers={"kid": key_id, "typ": "JWT"})


class Asc:
    def __init__(self, token: str, dry: bool = False):
        self.http = httpx.Client(base_url=API, timeout=60, headers={"Authorization": f"Bearer {token}"})
        self.dry = dry

    def call(self, method: str, path: str, **kw) -> dict:
        if self.dry and method != "GET":
            print(f"[dry-run] {method} {path}")
            return {"data": {"id": "DRY"}}
        r = self.http.request(method, path, **kw)
        if r.status_code >= 300:
            raise AscError(f"{method} {path} → {r.status_code}: {r.text[:600]}")
        return r.json() if r.content else {}

    def get(self, path: str, **params) -> list[dict]:
        return self.call("GET", path, params=params).get("data", [])


def find_app(asc: Asc) -> str:
    apps = asc.get("/v1/apps", **{"filter[bundleId]": BUNDLE_ID})
    if not apps:
        raise AscError(f"приложение {BUNDLE_ID} не найдено")
    return apps[0]["id"]


def find_version(asc: Asc, app_id: str, version: str) -> dict | None:
    found = asc.get(f"/v1/apps/{app_id}/appStoreVersions",
                    **{"filter[versionString]": version, "filter[platform]": "IOS"})
    if len(found) > 1:
        raise AscError(f"найдено несколько версий iOS {version}")
    return found[0] if found else None


def create_version(asc: Asc, app_id: str, version: str) -> str:
    body = {"data": {"type": "appStoreVersions",
                     "attributes": {"platform": "IOS", "versionString": version, "releaseType": "MANUAL"},
                     "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}}
    vid = asc.call("POST", "/v1/appStoreVersions", json=body)["data"]["id"]
    print(f"версия {version} {'будет создана' if asc.dry else 'создана'}")
    return vid


def set_whats_new(asc: Asc, version_id: str, text: str) -> list[dict]:
    locs = asc.get(f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations")
    if not locs:
        body = {"data": {"type": "appStoreVersionLocalizations",
                         "attributes": {"locale": "ru", "whatsNew": text},
                         "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}}}}}
        loc = asc.call("POST", "/v1/appStoreVersionLocalizations", json=body)["data"]
        print("создана локаль ru, «Что нового» записано")
        return [loc]
    for loc in locs:
        body = {"data": {"type": "appStoreVersionLocalizations", "id": loc["id"], "attributes": {"whatsNew": text}}}
        asc.call("PATCH", f"/v1/appStoreVersionLocalizations/{loc['id']}", json=body)
        print(f"«Что нового» записано в локаль {loc['attributes'].get('locale')}")
    return locs


def png_or_jpg_size(path: Path) -> tuple[int, int]:
    from PIL import Image
    with Image.open(path) as im:
        return im.size


def upload_set(asc: Asc, loc_id: str, display_type: str, files: list[Path]) -> None:
    sets = asc.get(f"/v1/appStoreVersionLocalizations/{loc_id}/appScreenshotSets")
    cur = next((s for s in sets if s["attributes"].get("screenshotDisplayType") == display_type), None)
    if cur:
        for shot in asc.get(f"/v1/appScreenshotSets/{cur['id']}/appScreenshots"):
            asc.call("DELETE", f"/v1/appScreenshots/{shot['id']}")
        set_id = cur["id"]
    else:
        body = {"data": {"type": "appScreenshotSets", "attributes": {"screenshotDisplayType": display_type},
                         "relationships": {"appStoreVersionLocalization": {"data": {"type": "appStoreVersionLocalizations", "id": loc_id}}}}}
        set_id = asc.call("POST", "/v1/appScreenshotSets", json=body)["data"]["id"]
    for f in files:
        data = f.read_bytes()
        body = {"data": {"type": "appScreenshots", "attributes": {"fileName": f.name, "fileSize": len(data)},
                         "relationships": {"appScreenshotSet": {"data": {"type": "appScreenshotSets", "id": set_id}}}}}
        shot = asc.call("POST", "/v1/appScreenshots", json=body)["data"]
        if asc.dry:
            continue
        for op in shot["attributes"]["uploadOperations"]:
            chunk = data[op["offset"]: op["offset"] + op["length"]]
            headers = {h["name"]: h["value"] for h in op["requestHeaders"]}
            r = httpx.request(op["method"], op["url"], content=chunk, headers=headers, timeout=120)
            if r.status_code >= 300:
                raise AscError(f"загрузка части {f.name}: {r.status_code}")
        done = {"data": {"type": "appScreenshots", "id": shot["id"],
                         "attributes": {"uploaded": True, "sourceFileChecksum": hashlib.md5(data).hexdigest()}}}
        asc.call("PATCH", f"/v1/appScreenshots/{shot['id']}", json=done)
        print(f"  {display_type}: {f.name} загружен")


def find_build(asc: Asc, app_id: str, version: str, number: str) -> str:
    builds = asc.get("/v1/builds", **{
        "filter[app]": app_id,
        "filter[preReleaseVersion.platform]": "IOS",
        "filter[preReleaseVersion.version]": version,
        "filter[version]": number,
        "filter[processingState]": "VALID",
        "filter[expired]": "false",
        "filter[buildAudienceType]": "APP_STORE_ELIGIBLE",
    })
    if len(builds) != 1:
        raise AscError(f"ожидалась одна обработанная сборка iOS {version} ({number}), найдено: {len(builds)}")
    return builds[0]["id"]


def attached_build(asc: Asc, version_id: str) -> str | None:
    linked = asc.call("GET", f"/v1/appStoreVersions/{version_id}/relationships/build").get("data")
    return linked["id"] if linked else None


def attach_build(asc: Asc, version_id: str, build_id: str) -> None:
    path = f"/v1/appStoreVersions/{version_id}/relationships/build"
    if attached_build(asc, version_id) != build_id:
        asc.call("PATCH", path, json={"data": {"type": "builds", "id": build_id}})


def require_deploy(expected: str) -> None:
    response = httpx.get(READY_URL, timeout=15)
    response.raise_for_status()
    try:
        ready = response.json()
    except ValueError as exc:
        raise AscError("сервер вернул неверный JSON в /ready") from exc
    commit = ready.get("commit") if isinstance(ready, dict) else None
    matches = isinstance(commit, str) and len(commit) in {7, 40} and expected.startswith(commit.lower())
    if not matches or ready.get("ok") is not True or ready.get("db") is not True:
        raise AscError(f"сервер не подтвердил готовность ожидаемого коммита {expected[:7]}")


def internal_group(asc: Asc, app_id: str, group_id: str) -> dict:
    groups = asc.get(f"/v1/apps/{app_id}/betaGroups", limit=200)
    group = next((g for g in groups if g["id"] == group_id), None)
    if not group or group["attributes"].get("isInternalGroup") is not True:
        raise AscError("указанная группа TestFlight не найдена среди внутренних групп приложения")
    return group


def beta_group_contains(asc: Asc, path: str, build_id: str) -> bool:
    reply = asc.call("GET", path, params={"limit": 200})
    if any(build["id"] == build_id for build in reply["data"]):
        return True
    if reply.get("links", {}).get("next"):
        raise AscError("App Store Connect вернул неполный список сборок группы TestFlight")
    return False


def add_to_beta_group(asc: Asc, group: dict, build_id: str) -> None:
    group_id = group["id"]
    path = f"/v1/betaGroups/{group_id}/relationships/builds"
    linked = beta_group_contains(asc, path, build_id)
    if not linked and not group["attributes"].get("hasAccessToAllBuilds"):
        asc.call("POST", path, json={"data": [{"type": "builds", "id": build_id}]})
        linked = beta_group_contains(asc, path, build_id)
    if not linked:
        raise AscError(f"App Store Connect пока не подтвердил сборку в группе TestFlight {group_id}")
    detail = asc.call("GET", f"/v1/builds/{build_id}/buildBetaDetail")["data"]
    state = detail["attributes"].get("internalBuildState")
    if state not in INTERNAL_BETA_READY_STATES:
        raise AscError(f"сборка в группе TestFlight {group_id}, готовность к установке не подтверждена ({state})")
    print(f"сборка готова для внутренней группы TestFlight {group_id} ({state})")


def review_items(asc: Asc, review_id: str) -> list[dict]:
    return asc.get(f"/v1/reviewSubmissions/{review_id}/items", limit=200, include="appStoreVersion")


def item_version(item: dict) -> str | None:
    return ((item.get("relationships", {}).get("appStoreVersion") or {}).get("data") or {}).get("id")


def review_draft(asc: Asc, app_id: str, version_id: str | None) -> tuple[str | None, bool]:
    drafts = asc.get(f"/v1/apps/{app_id}/reviewSubmissions", limit=200,
                     **{"filter[platform]": "IOS", "filter[state]": "READY_FOR_REVIEW"})
    matching, empty = [], []
    for draft in drafts:
        review_id = draft["id"]
        items = review_items(asc, review_id)
        if version_id and any(item_version(item) == version_id for item in items):
            if len(items) != 1:
                raise AscError("в черновике App Review есть другие материалы. Проверь его в App Store Connect")
            matching.append(review_id)
        elif not items:
            empty.append(review_id)
    if len(matching) > 1 or (not matching and len(empty) > 1):
        raise AscError("найдено несколько подходящих черновиков App Review")
    return (matching[0], True) if matching else (empty[0] if empty else None, False)


def submit_review(asc: Asc, app_id: str, version_id: str, build_id: str,
                  review_id: str | None, has_item: bool) -> None:
    version = asc.call("GET", f"/v1/appStoreVersions/{version_id}")["data"]
    if version["attributes"].get("releaseType") != "MANUAL" or attached_build(asc, version_id) != build_id:
        raise AscError("перед App Review проверь ручной выпуск и прикреплённую сборку")
    if review_id is None:
        review_id = asc.call("POST", "/v1/reviewSubmissions", json={"data": {
            "type": "reviewSubmissions", "attributes": {"platform": "IOS"},
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}},
        }})["data"]["id"]
    if not has_item:
        asc.call("POST", "/v1/reviewSubmissionItems", json={"data": {
            "type": "reviewSubmissionItems", "relationships": {
                "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": review_id}},
                "appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}},
            },
        }})
    if [item_version(item) for item in review_items(asc, review_id)] != [version_id]:
        raise AscError("состав заявки App Review изменился")
    path = f"/v1/reviewSubmissions/{review_id}"
    submitted = asc.call("PATCH", path, json={"data": {
        "type": "reviewSubmissions", "id": review_id, "attributes": {"submitted": True},
    }})
    state = (submitted.get("data") or {}).get("attributes", {}).get("state")
    if state not in REVIEW_RECEIVED_STATES:
        current = asc.call("GET", path)["data"]
        state = current["attributes"].get("state")
    if state in {"COMPLETING", "COMPLETE"}:
        version = asc.call("GET", f"/v1/appStoreVersions/{version_id}")["data"]["attributes"]
        if (version.get("appVersionState") or version.get("appStoreState")) == "PENDING_DEVELOPER_RELEASE":
            print(f"заявка App Review {review_id} принята. Версия ждёт ручного выпуска")
            return
    if state not in REVIEW_RECEIVED_STATES:
        raise AscError(f"App Review не подтвердил подачу заявки {review_id}, статус {state}. Проверь заявку")
    print(f"заявка App Review {review_id}, статус {state}. Выпуск останется ручным")


def screenshot_sets(screens: Path) -> list[tuple[str, str, list[Path]]]:
    sets = []
    for folder, (display_type, size) in SETS.items():
        files = sorted((screens / folder).glob("*.jpg"))
        if not files:
            print(f"{folder}: файлов нет, пропускаю")
            continue
        bad = [p.name for p in files if png_or_jpg_size(p) != size]
        if bad:
            raise AscError(f"{folder}: размер не {size[0]}×{size[1]}: {', '.join(bad)}")
        sets.append((folder, display_type, files))
    return sets


def upload_listing(asc: Asc, version_id: str, text: str,
                   sets: list[tuple[str, str, list[Path]]]) -> None:
    if version_id == "DRY":  # Может существовать только внутри пробного прогона.
        print("пробный прогон: карточка будет заполнена после создания версии")
        return
    locs = set_whats_new(asc, version_id, text)
    for folder, display_type, files in sets:
        for loc in locs:
            if loc["id"] == "DRY":
                print(f"[dry-run] {folder}: скриншоты будут загружены после создания локали")
                continue
            try:
                upload_set(asc, loc["id"], display_type, files)
            except AscError as e:
                if folder != "appstore-6.3":   # 6,9″ обязателен, 6,3″ Apple умеет делать из него сам
                    raise
                print(f"{folder}: не залился ({e}); 6,9″ достаточно, продолжаю")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--whats-new", required=True, type=Path)
    ap.add_argument("--screens", required=True, type=Path)
    ap.add_argument("--build-number")
    ap.add_argument("--beta-group-id")
    ap.add_argument("--submit-for-review", action="store_true")
    ap.add_argument("--expected-deploy-sha", type=str.lower)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    distribution = a.beta_group_id or a.submit_for_review
    if distribution and not a.build_number:
        ap.error("для TestFlight и App Review нужен --build-number")
    if distribution and not a.dry_run and not a.expected_deploy_sha:
        ap.error("для TestFlight и App Review нужен --expected-deploy-sha")
    if a.expected_deploy_sha and not re.fullmatch(r"[0-9a-f]{40}", a.expected_deploy_sha):
        ap.error("--expected-deploy-sha должен содержать полный SHA из 40 символов")
    key_id, issuer, p8 = (os.environ.get(k, "") for k in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8"))
    if not (key_id and issuer and p8):
        print("нет ASC_KEY_ID / ASC_ISSUER_ID / ASC_KEY_P8", file=sys.stderr)
        return 2
    text = a.whats_new.read_text(encoding="utf-8").strip()
    if not text or len(text) > 4000:
        print("«Что нового»: пусто или длиннее 4000 знаков", file=sys.stderr)
        return 2
    try:
        sets = screenshot_sets(a.screens)
        if a.expected_deploy_sha:
            require_deploy(a.expected_deploy_sha)
        asc = Asc(make_token(key_id, issuer, p8), a.dry_run)
        app_id = find_app(asc)
        version = find_version(asc, app_id, a.version)
        build_id = find_build(asc, app_id, a.version, a.build_number) if a.build_number else None
        group = internal_group(asc, app_id, a.beta_group_id) if a.beta_group_id else None
        already_submitted = False
        version_id = version["id"] if version else None
        if version and a.submit_for_review:
            attrs = version["attributes"]
            if attrs.get("releaseType") != "MANUAL":
                raise AscError("для App Review у существующей версии должен быть ручной выпуск")
            state = attrs.get("appVersionState") or attrs.get("appStoreState")
            already_submitted = state in SUBMITTED_STATES
            if already_submitted and attached_build(asc, version["id"]) != build_id:
                raise AscError("в App Review уже передана версия с другой сборкой")
            if not already_submitted and state not in {"PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW"}:
                raise AscError(f"проверь состояние версии {state} в App Store Connect")

        draft = (review_draft(asc, app_id, version_id)
                 if a.submit_for_review and not already_submitted else (None, False))
        if not already_submitted:
            version_id = version_id or create_version(asc, app_id, a.version)
            upload_listing(asc, version_id, text, sets)
            if build_id and version_id != "DRY":
                attach_build(asc, version_id, build_id)

        if not a.dry_run and a.expected_deploy_sha and (group or (a.submit_for_review and not already_submitted)):
            require_deploy(a.expected_deploy_sha)
        if group and build_id:
            if a.dry_run:
                print(f"[dry-run] сборка {a.build_number} будет добавлена в TestFlight {group['id']}")
            else:
                add_to_beta_group(asc, group, build_id)
        if already_submitted:
            print("указанная сборка уже в заявке App Review. Выпуск остаётся ручным")
        elif a.submit_for_review and version_id and build_id:
            if a.dry_run:
                print("[dry-run] версия будет отправлена на App Review с ручным выпуском")
            else:
                submit_review(asc, app_id, version_id, build_id, *draft)
        elif not a.submit_for_review and not a.dry_run:
            print("карточка подготовлена без отправки на App Review")
    except (AscError, httpx.HTTPError) as e:
        print(f"ошибка: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

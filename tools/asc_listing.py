"""Выгрузка карточки версии в App Store Connect через API, без отправки на проверку.

    python tools/asc_listing.py --version 2.0.1 \
        --screens docs/store/screens/framed [--dry-run]

Что делает (всё — в версии iOS, «Подготовка к отправке»; «Add for Review» не нажимает):
1. находит приложение по bundle id ru.uiboshki.app, находит версию или создаёт её
   с автоматическим выпуском после одобрения Apple; существующую настройку не меняет;
2. записывает «Что нового» только в выбранную локаль, не перезаписывая существующий текст без флага;
3. для каждой папки скринов (appstore-6.9, appstore-6.3) очищает набор нужного размера
   и заливает файлы по порядку 1…N.
4. с --build-number выбирает указанную обработанную сборку iOS для этой версии.

Ключ — те же секреты, что у загрузки в TestFlight: ASC_KEY_ID, ASC_ISSUER_ID, ASC_KEY_P8
(переменные окружения; значения в логи не пишутся). Версия 2.0.1 появится в списке,
когда Apple обработает билд, но саму версию можно создать и раньше.
"""
import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx
import jwt

API = "https://api.appstoreconnect.apple.com"
BUNDLE_ID = "ru.uiboshki.app"
# App Store Connect использует старые идентификаторы размеров по API.
SETS = {
    "appstore-6.9": ("APP_IPHONE_67", (1320, 2868)),
    "appstore-6.3": ("APP_IPHONE_61", (1206, 2622)),
}
ROOT = Path(__file__).resolve().parent.parent


class AscError(RuntimeError):
    pass


def safe_line(value: object) -> str:
    """В произвольном тексте не допускаем новых строк команд GitHub Actions."""
    return "".join(f"\\x{ord(c):02x}" if ord(c) < 32 or ord(c) == 127 else c for c in str(value))


def summary(title: str, description: str, source: str, text: str) -> None:
    """GitHub Summary хранит данные как экранированный текст, не Markdown-ссылки."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    body = (f"## {html.escape(title)}\n\n{html.escape(description)}\n\n"
            f"Источник:\n\n<pre>{html.escape(source)}</pre>\n\n"
            f"Текст для проверки:\n\n<pre>{html.escape(text)}</pre>\n")
    with Path(target).open("a", encoding="utf-8") as out:
        out.write(body)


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
            print(f"[dry-run] {method} {safe_line(path)}")
            return {"data": {"id": "DRY"}}
        r = self.http.request(method, path, **kw)
        if r.status_code >= 300:
            raise AscError(f"{method} {safe_line(path)} → {r.status_code}")
        return r.json() if r.content else {}

    def get(self, path: str, **params) -> list[dict]:
        return self.call("GET", path, params=params).get("data", [])


def find_app(asc: Asc) -> str:
    apps = asc.get("/v1/apps", **{"filter[bundleId]": BUNDLE_ID})
    if not apps:
        raise AscError(f"приложение {BUNDLE_ID} не найдено")
    return apps[0]["id"]


def ensure_version(asc: Asc, app_id: str, version: str) -> str:
    found = asc.get(f"/v1/apps/{app_id}/appStoreVersions",
                    **{"filter[versionString]": version, "filter[platform]": "IOS"})
    if found:
        attributes = found[0]["attributes"]
        state = attributes.get("appStoreState")
        release_type = attributes.get("releaseType") or "не указан в ответе"
        print(f"версия {version} уже есть, состояние: {safe_line(state)}")
        print(f"Выбран режим {safe_line(release_type)}, существующая настройка не изменена")
        if state != "PREPARE_FOR_SUBMISSION":
            raise AscError(f"версия {version} не в состоянии подготовки; материалы не изменены")
        return found[0]["id"]
    body = {"data": {"type": "appStoreVersions",
                     "attributes": {"platform": "IOS", "versionString": version, "releaseType": "AFTER_APPROVAL"},
                     "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}}
    vid = asc.call("POST", "/v1/appStoreVersions", json=body)["data"]["id"]
    print(f"{'При запуске будет создана' if asc.dry else 'Создана'} версия {version} "
          "с автоматическим выпуском после одобрения Apple")
    return vid


def set_whats_new(asc: Asc, version_id: str, text: str, locale: str = "ru", *, replace: bool = False) -> list[dict]:
    locs = asc.get(f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations")
    matches = [loc for loc in locs if loc.get("attributes", {}).get("locale") == locale]
    if len(matches) > 1:
        raise AscError(f"несколько локалей {locale}; материалы не изменены")
    if not matches:
        body = {"data": {"type": "appStoreVersionLocalizations",
                         "attributes": {"locale": locale, "whatsNew": text},
                         "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}}}}}
        loc = asc.call("POST", "/v1/appStoreVersionLocalizations", json=body)["data"]
        print(f"создана локаль {locale}, «Что нового» записано")
        return [loc]
    loc = matches[0]
    old = loc["attributes"].get("whatsNew") or ""
    if old and old != text and not replace:
        raise AscError(f"в локали {locale} уже есть другой текст; для замены нужен --replace-whats-new")
    if old == text:
        print(f"«Что нового» в локали {locale} уже совпадает")
    else:
        body = {"data": {"type": "appStoreVersionLocalizations", "id": loc["id"], "attributes": {"whatsNew": text}}}
        asc.call("PATCH", f"/v1/appStoreVersionLocalizations/{loc['id']}", json=body)
        print(f"«Что нового» записано в локаль {locale}")
    return [loc]


def resolve_notes(version: str, locale: str, override: Path | None, root: Path = ROOT) -> Path | None:
    """Только точная версия и локаль; старое имя ru сохраняем для совместимости."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", locale):
        raise ValueError("неверный номер версии или локаль")
    if override is not None:
        return override
    store = root / "docs" / "store"
    names = [f"whats-new-{version}-{locale}.md"]
    if locale == "ru":
        names.append(f"whats-new-{version}.md")
    return next((store / name for name in names if (store / name).is_file()), None)


def repo_text(path: Path, root: Path = ROOT) -> str:
    """Автоматический источник должен оставаться внутри репозитория."""
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        raise ValueError("автоматический источник вне репозитория") from None
    return path.read_text(encoding="utf-8-sig")


def pending_draft(root: Path = ROOT) -> str:
    """Непроверенный материал для ручной подготовки, не для отправки в магазин."""
    files = sorted((root / "changelog.d" / "next").glob("*.md"))
    if not files:
        return "Непринятых заметок changelog.d/next нет."
    return "\n\n".join(f"[{p.name}]\n{repo_text(p, root).strip()}" for p in files)


def draft_for(version: str, root: Path = ROOT) -> tuple[str, str]:
    """Только явное соответствие iOS версии к одной секции общего CHANGELOG."""
    mapping = root / "docs" / "store" / "ios-changelog-map.json"
    if mapping.exists():
        parsed = json.loads(repo_text(mapping, root))
        if not isinstance(parsed, dict) or set(parsed) != {"ios"} or not isinstance(parsed["ios"], dict):
            raise ValueError("неверный формат карты соответствий iOS и CHANGELOG")
        if version in parsed["ios"]:
            bot_version = parsed["ios"][version]
            if not isinstance(bot_version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", bot_version):
                raise ValueError("неверная версия в карте соответствий")
            contents = repo_text(root / "CHANGELOG.md", root)
            headings = list(re.finditer(r"^### v(\d+\.\d+\.\d+)\b[^\n]*\n", contents, re.M))
            matches = [h for h in headings if h.group(1) == bot_version]
            if len(matches) != 1:
                raise ValueError("в CHANGELOG нужна ровно одна секция указанной версии")
            heading = matches[0]
            end = re.search(r"^#{2,3} ", contents[heading.end():], re.M)
            text = contents[heading.end():heading.end() + end.start() if end else len(contents)].strip()
            if not text:
                raise ValueError("указанная секция CHANGELOG пуста")
            return f"CHANGELOG.md: v{bot_version} (явная карта iOS {version})", text
    return "changelog.d/next (не привязано к версии)", pending_draft(root)


def png_or_jpg_size(path: Path) -> tuple[int, int]:
    from PIL import Image
    with Image.open(path) as im:
        return im.size


def upload_set(asc: Asc, loc_id: str, display_type: str, files: list[Path]) -> None:
    if asc.dry and loc_id == "DRY":
        print(f"[dry-run] новая локаль: {display_type}, файлов: {len(files)}")
        return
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
        print(f"  {display_type}: {safe_line(f.name)} загружен")


def attach_build(asc: Asc, app_id: str, version_id: str, version: str, number: str) -> None:
    builds = asc.get("/v1/builds", **{
        "filter[app]": app_id,
        "filter[preReleaseVersion.platform]": "IOS",
        "filter[preReleaseVersion.version]": version,
        "filter[version]": number,
        "filter[processingState]": "VALID",
        "filter[expired]": "false",
    })
    if len(builds) != 1:
        raise AscError(f"ожидалась одна обработанная сборка iOS {version} ({number}), найдено: {len(builds)}")
    build_id = builds[0]["id"]
    path = f"/v1/appStoreVersions/{version_id}/relationships/build"
    current = asc.call("GET", path).get("data")
    if not current or current["id"] != build_id:
        asc.call("PATCH", path, json={"data": {"type": "builds", "id": build_id}})
    print(f"сборка iOS {version} ({safe_line(number)}) {'выбрана или будет выбрана' if asc.dry else 'выбрана'}")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--whats-new", type=Path, help="ручной файл вместо автоматического выбора")
    ap.add_argument("--locale", default="ru", help="точная локаль App Store Connect")
    ap.add_argument("--replace-whats-new", action="store_true", help="заменить текст в редактируемой версии")
    ap.add_argument("--draft-output", type=Path, help="куда сохранить непроверенный черновик локально")
    ap.add_argument("--screens", type=Path, help="каталог скриншотов выбранной локали; без него не изменяются")
    ap.add_argument("--build-number")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    try:
        note = resolve_notes(a.version, a.locale, a.whats_new)
        if note is None:
            print(f"Нет готового текста для версии {a.version}, локали {a.locale}.", file=sys.stderr)
            if a.locale == "ru":
                source, draft = draft_for(a.version)
                description = (f"Черновик для iOS {a.version}, локаль {a.locale}. "
                               "Не отправлен в магазин: проверь состав, права, формат и сохрани готовый текст.")
                summary("Нужна проверка черновика", description, source, draft)
                if a.draft_output:
                    with a.draft_output.open("x", encoding="utf-8") as out:
                        out.write(f"ЧЕРНОВИК: {description}\nИсточник: {source}\n\n{draft}\n")
                    print(f"Черновик сохранён: {safe_line(a.draft_output)}")
                else:
                    print("Черновик показан в GitHub Summary при наличии; локально укажи --draft-output.")
            else:
                summary("Нужен проверенный текст", f"Для iOS {a.version}, локали {a.locale} "
                        "нет готового текста. Обращения к магазину не было.", "не найден", "")
            return 2
        text = (note.read_text(encoding="utf-8-sig") if a.whats_new else repo_text(note)).strip()
    except (OSError, UnicodeError, ValueError) as e:
        print(f"не удалось подготовить «Что нового»: {safe_line(e)}", file=sys.stderr)
        return 2
    if not text or len(text) > 4000:
        print("«Что нового»: пусто или длиннее 4000 знаков", file=sys.stderr)
        return 2
    print(f"«Что нового»: версия {a.version}, локаль {a.locale}, источник {safe_line(note)}")
    try:
        plan = (f"iOS {a.version}, локаль {a.locale}. "
                + ("Пробный прогон без записи. " if a.dry_run else "Будет проверена версия и заполнен текст. ")
                + ("Замена существующего текста разрешена. " if a.replace_whats_new else "Существующий текст защищён. ")
                + ("Скриншоты будут обработаны. " if a.screens else "Скриншоты не меняются. ")
                + ("Будет выбрана указанная сборка. " if a.build_number else "Выбор сборки не запрошен. ")
                + "На ревью не отправляется. Это план, а не подтверждение изменений.")
        summary("План карточки версии", plan, str(note), text)
    except OSError as e:
        print(f"не удалось записать Summary: {safe_line(e)}", file=sys.stderr)
        return 2
    key_id, issuer, p8 = (os.environ.get(k, "") for k in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8"))
    if not (key_id and issuer and p8):
        print("нет ASC_KEY_ID / ASC_ISSUER_ID / ASC_KEY_P8", file=sys.stderr)
        return 2
    asc = Asc(make_token(key_id, issuer, p8), a.dry_run)
    try:
        app_id = find_app(asc)
        version_id = ensure_version(asc, app_id, a.version)
        if version_id == "DRY":   # версии ещё нет, дальше без неё нечего проверять
            print(f"пробный прогон: ключ и приложение найдены, версию {a.version} создам при настоящем запуске")
            return 0
        locs = set_whats_new(asc, version_id, text, a.locale, replace=a.replace_whats_new)
        for folder, (display_type, size) in (SETS.items() if a.screens else []):
            files = sorted(p for p in (a.screens / folder).glob("*.jpg"))
            if not files:
                print(f"{folder}: файлов нет, пропускаю")
                continue
            bad = [p.name for p in files if png_or_jpg_size(p) != size]
            if bad:
                print(f"{folder}: размер не {size[0]}×{size[1]}: {safe_line(', '.join(bad))}", file=sys.stderr)
                return 2
            for loc in locs:
                try:
                    upload_set(asc, loc["id"], display_type, files)
                except AscError as e:
                    if folder != "appstore-6.3":   # 6,9″ обязателен, 6,3″ Apple умеет делать из него сам
                        raise
                    print(f"{folder}: не залился ({safe_line(e)}); 6,9″ достаточно, продолжаю", file=sys.stderr)
        if a.build_number:
            attach_build(asc, app_id, version_id, a.version, a.build_number)
    except (AscError, httpx.HTTPError) as e:
        print(f"ошибка: {safe_line(e)}", file=sys.stderr)
        return 1
    print("готово: на проверку НЕ отправлено, отправка выполняется отдельно в App Store Connect")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""
Сдача файла в задание СДО (Moodle, mod_assign) от имени студента — так же,
как это делает браузер:

1. GET view.php?id=<cmid>&action=editsubmission — форма ответа: sesskey,
   черновая область файлов (files_filemanager = draft itemid), настройки
   файлового менеджера (client_id, context, id репозитория «Загрузить файл»).
2. POST repository/repository_ajax.php?action=upload — файл в черновик.
   Если файл с таким именем уже есть — action=overwrite, как кнопка
   «Перезаписать» в браузере.
3. POST view.php — сохранить ответ (все поля формы как есть + submitbutton).
4. Если в задании нужно отдельно «Отправить на проверку» — action=submit
   и подтверждение (галочку «это моя работа» человек ставит в WebApp:
   экран «Файл уйдёт преподавателю от твоего имени»).

«Редактировать ответ» (владелец 09.10, 3.3) — тот же путь, но перед загрузкой
черновая область очищается от прежних файлов (draftfiles_ajax.php list/delete):
новые файлы заменяют старые. «Удалить ответ» — action=removesubmissionconfirm
и POST формы подтверждения (action=removesubmission, sesskey), как кнопка
«Продолжить» в браузере.

Ошибки — SubmitError с понятным текстом для WebApp.
"""

import json
import logging
import re

import httpx
from bs4 import BeautifulSoup, Tag

from kapibara.features.sdo import net as sdo_net
from kapibara.features.sdo import pilot_preflight
from kapibara.core.config import SDO_BASE_URL

logger = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 3            # за раз из WebApp (владелец: «до трёх файлов»)
UPLOAD_TIMEOUT = 120     # с на загрузку одного файла: PDF в пару МБ СДО принимает долго (3.3)
# СДО МИРЭА не открылось до сдачи (Никита 18.10: ошибку — там, где не прошло действие)
DOWN = "Сейчас СДО МИРЭА недоступно — попробуй чуть позже"
UNAVAILABLE = "СДО не ответило вовремя — файл, возможно, не дошёл; проверь в СДО и попробуй ещё раз"
RULES_UNAVAILABLE = "Не удалось проверить допустимые форматы этого задания в СДО."
CMID_RE = re.compile(r"/mod/(assign|quiz)/view\.php\?(?:[^#\s\"']*&)?id=(\d+)")


class SubmitError(Exception):
    pass


class PilotFileRejected(SubmitError):
    """Правила проверены на исходной форме, до первого запроса записи."""


class SdoUnavailable(SubmitError):
    """СДО не ответило или оборвало связь посреди сдачи — файл мог и дойти."""


class NoForm(SubmitError):
    """На странице сдачи нет формы с файлами — причину ищем на странице задания."""


def cmid_of(url: str, quiz: bool = False) -> int | None:
    """Номер задания (cmid) из ссылки mod/assign; quiz=True — и тестов (для
    отметки «сдал», sdo_done; сдавать файлом можно только assign)."""
    for m in CMID_RE.finditer(url or ""):
        if m.group(1) == "assign" or quiz:
            return int(m.group(2))
    return None


def _notice(soup: BeautifulSoup) -> str:
    """Текст ошибки Moodle со страницы (почему не даёт сдать). Плашки внутри
    <noscript> («JavaScript отключен…») — на каждой странице Moodle, живой
    тест 01.10: её показывали вместо настоящей причины."""
    for el in soup.find_all("noscript"):
        el.decompose()
    for sel in (".alert-danger", ".alert-warning", ".errormessage", ".box.errorbox", ".alert",
                "#id_error_files_filemanager", ".invalid-feedback", ".form-control-feedback"):
        hit = soup.select_one(sel)
        if hit and hit.get_text(strip=True):
            return hit.get_text(" ", strip=True)[:200]
    return ""


def _action(form) -> str:
    """Куда отправлять форму: её action, а нет его — страница задания."""
    return str((form.get("action") if form else "") or f"{SDO_BASE_URL}/mod/assign/view.php")


def _pilot_form(action, fields, cmid, expected_action):
    # Пробная сдача принимает только однозначную форму точно выбранного задания.
    expected_url = f"{SDO_BASE_URL}/mod/assign/view.php"
    if (action not in (expected_url, "/mod/assign/view.php", f"{expected_url}?id={cmid}")
            or fields.get("id") != str(cmid) or fields.get("action") != expected_action):
        raise SubmitError("СДО вернула другую форму. Проверь номер задания в Капибаре.")


async def _pilot_response(client, response, cmid):
    if response.is_success:
        return response
    canonical = f"{SDO_BASE_URL}/mod/assign/view.php?id={cmid}"
    location = response.headers.get("location")
    # Moodle может вернуть браузер на карточку после сохранения формы.
    if response.status_code in (302, 303) and location and str(response.url.join(location)) in (canonical, canonical + "&action=view"):
        from kapibara.features.sdo.net import get_checked
        response = await get_checked(client, canonical)
        if response.is_success:
            return response
    raise SdoUnavailable("СДО не подтвердила результат. Проверь задание в Капибаре.")


def form_fields(form) -> dict:
    """Поля формы так, как их отправил бы браузер (без кнопок)."""
    data = {}
    for el in form.find_all(["input", "textarea", "select"]):
        name = el.get("name")
        if not name or el.has_attr("disabled"):
            continue
        if el.name == "textarea":
            data[name] = el.get_text()
        elif el.name == "select":
            opt = el.find("option", selected=True) or el.find("option")
            data[name] = opt.get("value", opt.get_text()) if opt else ""
        else:
            kind = (el.get("type") or "text").lower()
            if kind in ("submit", "button", "image", "reset", "file"):
                continue
            if kind in ("checkbox", "radio") and not el.has_attr("checked"):
                continue
            data[name] = el.get("value", "")
    return data


def parse_edit_page(html: str, *, pilot_cmid: int | None = None) -> dict:
    """Форма ответа на странице editsubmission → всё, что нужно для загрузки."""
    soup = BeautifulSoup(html, "html.parser")
    area = soup.find("input", attrs={"name": "files_filemanager"})
    if not area:
        if soup.find(None, {"name": re.compile(r"^onlinetext")}):
            raise SubmitError("в этом задании ответ пишется текстом на сайте, файл не прикрепить")
        raise NoForm(_notice(soup))
    form = area.find_parent("form")
    if form is None:
        raise NoForm()
    itemid = str(area.get("value", ""))
    if pilot_cmid is not None:
        fields = pilot_preflight.check_edit_form(html, itemid)
        _pilot_form(_action(form), fields, pilot_cmid, "savesubmission")
    else:
        fields = form_fields(form)
    repo_id = None
    for block in re.findall(r"\{[^{}]*\"type\":\"upload\"[^{}]*\}", html):
        m = re.search(r"\"id\":\"?(\d+)", block)
        if m:
            repo_id = m.group(1)
            break
    opts = filemanager_options(html, itemid, strict=pilot_cmid is not None)
    ctx = (opts.get("context") or {}).get("id") if isinstance(opts.get("context"), dict) else None
    if not ctx:
        m = re.search(r"\"context\":\{\"id\":\"?(\d+)", html) or re.search(r"\"contextid\":\"?(\d+)", html)
        ctx = m and m.group(1)
    client = opts.get("client_id")
    if not client:
        m = re.search(r"\"client_id\":\"([0-9a-z]+)\"", html)
        client = m.group(1) if m else ""
    if pilot_cmid is not None:
        descriptions = soup.select(".form-filetypes-descriptions")
        if len(descriptions) > 1 or any(node.find_parent("form") is not form for node in descriptions):
            raise PilotFileRejected(RULES_UNAVAILABLE)
        accepted, labels = accepted_types(opts, form, strict=True)
    else:
        accepted, labels = accepted_types(opts, soup)
    if not (repo_id and ctx and fields.get("sesskey")):
        raise SubmitError("не разобрал форму сдачи в СДО — сдай на сайте")
    return {
        "action": _action(form),
        "fields": fields,
        "itemid": itemid,
        "sesskey": fields["sesskey"],
        "repo_id": repo_id,
        "ctx_id": str(ctx),
        "client_id": str(client),
        "maxbytes": _int(opts.get("maxbytes")),
        "maxfiles": _int(opts.get("maxfiles")),
        "accepted": accepted,
        "labels": labels,
    }


def _int(v) -> int:
    try:
        return max(0, int(v))          # -1 и 0 у Moodle — «без своего ограничения»
    except (TypeError, ValueError):
        return 0


def filemanager_options(html: str, itemid: str, *, strict: bool = False) -> dict:
    """Настройки файлового менеджера ответа — M.form_filemanager.init(Y, {…})
    с itemid поля files_filemanager. Только они: у редактора «ответ текстом»
    свои настройки со списком картинок (.gif … .svgz) и своими лимитами —
    живой случай 04.10: бот брал их и не пускал .docx в задание без
    ограничений. Не нашли — {} (тогда ничего не запрещаем, решает СДО)."""
    dec, found = json.JSONDecoder(), []
    for m in re.finditer(r"M\.form_filemanager\.init\(\s*Y\s*,\s*", html):
        try:
            obj, _ = dec.raw_decode(html, m.end())
        except ValueError:
            continue
        if isinstance(obj, dict):
            found.append(obj)
    matches = [obj for obj in found if str(obj.get("itemid")) == itemid]
    if strict and len(matches) != 1:
        raise PilotFileRejected(RULES_UNAVAILABLE)
    if matches:
        return matches[0]
    return found[0] if len(found) == 1 else {}


def accepted_types(opts: dict, soup: Tag, *, strict: bool = False) -> tuple[list[str], list[str]]:
    """Какие файлы принимает задание — из настроек файлового менеджера ответа и
    подписи СДО под полем файлов («Допустимые типы файлов: Архив (ZIP) .zip»).
    → ([".zip"], ["Архив (ZIP)"]); пустой список — любые. Живой случай 02.10:
    задание брало только ZIP, а бот молча пытался грузить PDF и Word."""
    extension = r"\.[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*"
    exts: list[str] = []
    has = "accepted_types" in opts
    if has:
        raw = opts["accepted_types"]
        raw = raw if isinstance(raw, list) else [raw]
        # MoodleQuickForm_filemanager::validateSubmitValue принимает и [], и ["*"] как любые типы.
        # Только явное поле у проверенного itemid может подтвердить отсутствие ограничений.
        if strict and raw not in ([], ["*"]) and any(
            not isinstance(e, str) or not re.fullmatch(extension, e.strip()) for e in raw
        ):
            raise PilotFileRejected(RULES_UNAVAILABLE)
        exts = [e.strip().lower() for e in raw if isinstance(e, str) and e.strip().startswith(".")]
        if any(isinstance(e, str) and e.strip() == "*" for e in raw):
            exts = []
    labels = []
    described: list[str] = []
    entries = soup.select(".form-filetypes-descriptions li")
    complete_description = bool(entries)
    for li in entries:
        small = li.find("small")
        tail = small.get_text(" ", strip=True) if small else ""
        if small:
            small.extract()
        name = li.get_text(" ", strip=True)
        if name:
            labels.append(name)
        if strict and not re.fullmatch(rf"{extension}(?:[\s,]+{extension})*", tail):
            complete_description = False
            continue
        described.extend(e.lower() for e in re.findall(extension if strict else r"\.[0-9A-Za-z]+", tail))
    if strict:
        if not has and not complete_description:
            raise PilotFileRejected(RULES_UNAVAILABLE)
        if has:
            allowed, visible = set(exts), set(described)
            # Частичная подпись может опускать типы, но не указывать заведомо другой формат.
            if (complete_description and visible != allowed) or (allowed and visible - allowed):
                raise PilotFileRejected(RULES_UNAVAILABLE)
    return list(dict.fromkeys(exts if has else described)), labels


def check_file_format(name: str, accepted: list[str], *, pilot: bool):
    if ext_ok(name, accepted):
        return
    if pilot:
        raise PilotFileRejected("Формат файла не подходит. Допустимые форматы: " + ", ".join(accepted) + ".")
    raise SubmitError(f"«{name}» не подойдёт: {only_text(accepted)}")


async def check_pilot_upload(cookie: str, cmid: int, name: str):
    """Прочитать форму тем же личным входом, не создавая черновик в СДО."""
    async with sdo_net.client(cookie) as client:
        client.follow_redirects = False
        pilot_preflight.pin_client(client, SDO_BASE_URL, cookie)
        response = await client.get(f"{SDO_BASE_URL}/mod/assign/view.php?id={cmid}&action=editsubmission")
        response.raise_for_status()
        page = parse_edit_page(response.text, pilot_cmid=cmid)
        check_file_format(name, page["accepted"], pilot=True)


def ext_ok(name: str, accepted: list[str]) -> bool:
    return not accepted or any(name.lower().endswith(e) for e in accepted)


def only_text(accepted: list[str]) -> str:
    """«СДО примет здесь только .zip — упакуй работу в ZIP-архив»."""
    text = "СДО примет здесь только " + ", ".join(accepted)
    if accepted == [".zip"]:
        text += " — упакуй работу в ZIP-архив"
    return text


async def submission_rules(cookie: str, cmid: int) -> dict:
    """Что принимает задание — до выбора файлов: {"accepted", "labels",
    "maxfiles", "maxbytes"} или {"closed": почему нельзя сдать}."""
    from kapibara.features.sdo.net import get_checked
    url = f"{SDO_BASE_URL}/mod/assign/view.php?id={cmid}"
    async with sdo_net.client(cookie) as client:
        try:
            resp = await get_checked(client, url + "&action=editsubmission")
            try:
                page = parse_edit_page(resp.text)
            except NoForm as e:
                view = await get_checked(client, url)
                why = str(e) or submission_summary(view.text)
                return {"closed": "СДО не даёт прикрепить файл" + (f": {why}" if why else " — сдача закрыта или срок вышел")}
            except SubmitError as e:
                return {"closed": str(e)}
        except httpx.HTTPError:
            raise SdoUnavailable(DOWN) from None
    return {k: page[k] for k in ("accepted", "labels", "maxfiles", "maxbytes")}


STATUS_ROWS = ("Состояние ответа", "Оставшееся время", "Последний срок", "Срок сдачи",
               "Submission status", "Time remaining")


def submission_summary(html: str) -> str:
    """Строки таблицы статуса задания: «Состояние ответа: Нет ответа · Оставшееся
    время: Задание просрочено на 5 дн.» — чтобы было видно, почему не сдать."""
    soup = BeautifulSoup(html, "html.parser")
    parts = []
    for row in soup.select("table tr"):
        th, td = row.find("th"), row.find("td")
        if not (th and td):
            continue
        name = th.get_text(" ", strip=True)
        if any(name.startswith(k) for k in STATUS_ROWS):
            parts.append(f"{name}: {td.get_text(' ', strip=True)}")
    return " · ".join(parts)[:300]


def status_text(html: str) -> str:
    """Статус ответа на странице задания: «Отправлено для оценивания» и т.п."""
    soup = BeautifulSoup(html, "html.parser")
    el = soup.select_one("td.submissionstatussubmitted, td.submissionstatusdraft, "
                         "[class*=submissionstatussubmitted], [class*=submissionstatusdraft]")
    return el.get_text(" ", strip=True) if el else ""


async def _upload(client: httpx.AsyncClient, page: dict, name: str, data: bytes, *, overwrite: bool = True):
    base = {
        "sesskey": page["sesskey"], "repo_id": page["repo_id"], "itemid": page["itemid"],
        "ctx_id": page["ctx_id"], "client_id": page["client_id"], "env": "filemanager",
        "savepath": "/", "title": name, "author": "", "license": "unknown",
        "maxbytes": str(page["maxbytes"] or -1), "areamaxbytes": "-1",
    }
    resp = await client.post(f"{SDO_BASE_URL}/repository/repository_ajax.php?action=upload",
                             data=base, files={"repo_upload_file": (name, data)}, timeout=UPLOAD_TIMEOUT)
    if not client.follow_redirects and not resp.is_success:
        raise SdoUnavailable("СДО не подтвердила загрузку файла. Проверь задание в Капибаре.")
    try:
        res = resp.json()
    except ValueError:
        raise SubmitError("СДО не принял файл (ответ не JSON)") from None
    if isinstance(res, dict) and res.get("error"):
        raise SubmitError("СДО не принял файл: " + str(res["error"])[:200])
    if isinstance(res, dict) and res.get("event") == "fileexists":
        if not overwrite:
            raise SubmitError("Файл с таким именем уже есть. Укажи другое имя или явно выбери замену.")
        new, old = res.get("newfile") or {}, res.get("existingfile") or {}
        resp = await client.post(f"{SDO_BASE_URL}/repository/repository_ajax.php?action=overwrite", data={
            "sesskey": page["sesskey"], "client_id": page["client_id"], "itemid": page["itemid"],
            "existingfilename": old.get("filename", name), "existingfilepath": old.get("filepath", "/"),
            "newfilename": new.get("filename", ""), "newfilepath": new.get("filepath", "/"),
        })
        try:
            res = resp.json()
        except ValueError:
            res = {}
        if isinstance(res, dict) and res.get("error"):
            raise SubmitError("не вышло заменить старый файл: " + str(res["error"])[:200])


async def _clear_draft(client: httpx.AsyncClient, page: dict):
    """Убрать из черновой области ответа прежние файлы: Moodle кладёт туда уже
    сданные файлы, и без этого новые добавились бы к старым."""
    base = {"sesskey": page["sesskey"], "client_id": page["client_id"], "itemid": page["itemid"]}
    resp = await client.post(f"{SDO_BASE_URL}/repository/draftfiles_ajax.php?action=list",
                             data=dict(base, filepath="/"))
    try:
        listing = resp.json()
    except ValueError:
        listing = None
    if (not resp.is_success or not isinstance(listing, dict) or listing.get("error")
            or listing.get("exception") or not isinstance(listing.get("list"), list)):
        raise SubmitError("СДО не показал прежние файлы ответа — замени их на сайте")
    if ("itemid" in listing and str(listing["itemid"]) != page["itemid"]
            or "tree" in listing and (not isinstance(listing["tree"], dict)
                                      or listing["tree"].get("children", []) != [])):
        raise SubmitError("СДО не показала все файлы ответа — замени их на сайте")
    if ("filecount" in listing and
            (type(listing["filecount"]) is not int or listing["filecount"] != len(listing["list"]))):
        raise SubmitError("СДО не показала все файлы ответа — замени их на сайте")
    for f in listing["list"]:
        if (not isinstance(f, dict) or not isinstance(f.get("filename"), str)
                or not f["filename"] or f["filename"] in (".", "..")
                or "/" in f["filename"] or f.get("type") not in ("file", "zip")
                or f.get("filepath") != "/"):
            raise SubmitError("СДО не показал прежние файлы ответа — замени их на сайте")
    for f in listing["list"]:
        resp = await client.post(f"{SDO_BASE_URL}/repository/draftfiles_ajax.php?action=delete", data=dict(
            base, filepath=f["filepath"], filename=f["filename"]))
        try:
            res = resp.json()
        except ValueError:
            res = None
        if (not resp.is_success or not isinstance(res, dict) or res.get("error")
                or res.get("exception") or res.get("filepath") != f["filepath"]):
            raise SubmitError(f"не вышло убрать старый файл «{f.get('filename', '')}» — замени на сайте")
    if listing["list"]:
        resp = await client.post(f"{SDO_BASE_URL}/repository/draftfiles_ajax.php?action=list",
                                 data=dict(base, filepath="/"))
        try:
            remaining = resp.json()
        except ValueError:
            remaining = None
        if (not resp.is_success or not isinstance(remaining, dict) or remaining.get("error")
                or remaining.get("exception") or not isinstance(remaining.get("list"), list)
                or remaining["list"] or ("itemid" in remaining and str(remaining["itemid"]) != page["itemid"])
                or ("tree" in remaining and (not isinstance(remaining["tree"], dict)
                                              or remaining["tree"].get("children", []) != []))
                or ("filecount" in remaining and
                    (type(remaining["filecount"]) is not int or remaining["filecount"] != 0))):
            raise SubmitError("СДО не подтвердила удаление прежних файлов — проверь ответ на сайте")


async def submit_file(cookie: str, cmid: int, name: str = "", data: bytes = b"",
                      files: list[tuple[str, bytes]] | None = None, replace: bool = False,
                      allow_statement: bool = True, overwrite: bool = True, before_write=None) -> dict:
    """Загрузить файл(ы) в задание cmid одним ответом (до MAX_FILES за раз, но
    не больше, чем разрешает задание); replace — прежние файлы ответа убрать
    («Редактировать ответ»). → {"status": текст статуса в СДО, "url": ...}"""
    from kapibara.features.sdo.net import SdoSessionExpired, get_checked
    files = files or [(name, data)]
    if before_write and (replace or len(files) != 1 or overwrite or allow_statement):
        raise SubmitError(pilot_preflight.ERROR)
    if not files or any(not d for _, d in files):
        raise SubmitError("пустой файл")
    if len(files) > MAX_FILES:
        raise SubmitError(f"за раз — не больше {MAX_FILES} файлов")
    if any(len(d) > MAX_BYTES for _, d in files):
        raise SubmitError("файл больше 20 МБ")
    url = f"{SDO_BASE_URL}/mod/assign/view.php?id={cmid}"
    async with sdo_net.client(cookie, timeout=60) as client:
        if before_write:
            # В пилоте POST никогда не повторяется на адресе из перенаправления.
            client.follow_redirects = False
            pilot_preflight.pin_client(client, SDO_BASE_URL, cookie)
        try:
            resp = await get_checked(client, url + "&action=editsubmission")
            try:
                if before_write:
                    resp.raise_for_status()
                page = parse_edit_page(resp.text, pilot_cmid=cmid if before_write else None)
            except NoForm as e:
                view = await get_checked(client, url)
                why = str(e) or submission_summary(view.text)
                logger.warning(f"СДО: нет формы сдачи в задании {cmid} (итоговый URL {resp.url}): {why}")
                raise SubmitError("СДО не даёт прикрепить файл"
                                  + (f": {why}" if why else " — сдача закрыта или срок вышел. Проверь задание на сайте")) from e
            if page["maxbytes"] > 0 and any(len(d) > page["maxbytes"] for _, d in files):
                if before_write:
                    raise PilotFileRejected(f"Допустимый размер файла: {page['maxbytes']} байт.")
                raise SubmitError(f"в этом задании файл не больше {page['maxbytes'] // (1024 * 1024) or 1} МБ")
            if page["maxfiles"] > 0 and len(files) > page["maxfiles"]:
                raise SubmitError(f"в этом задании можно прикрепить не больше {page['maxfiles']} файл(ов)")
            for name, _ in files:
                check_file_format(name, page["accepted"], pilot=before_write is not None)
            if before_write:
                await pilot_preflight.check_saved(client, SDO_BASE_URL, await get_checked(client, url))
                await pilot_preflight.check_draft(client, SDO_BASE_URL, page)
            if replace:
                await _clear_draft(client, page)
            for fname, fdata in files:
                if before_write:
                    await before_write()
                await _upload(client, page, fname, fdata, overwrite=overwrite)
            if before_write:
                await pilot_preflight.check_draft(client, SDO_BASE_URL, page, files[0])
                await pilot_preflight.check_saved(client, SDO_BASE_URL, await get_checked(client, url))
                await before_write()
            form = dict(page["fields"], submitbutton="Сохранить")
            action = f"{SDO_BASE_URL}/mod/assign/view.php" if before_write else page["action"]
            resp = await client.post(action, data=form)
            if before_write:
                resp = await _pilot_response(client, resp, cmid)
            if "/login/index.php" in str(resp.url):
                raise SdoSessionExpired("вход устарел")
            soup = BeautifulSoup(resp.text, "html.parser")
            if soup.find("input", attrs={"name": "files_filemanager"}):
                raise SubmitError("СДО не сохранил ответ: " + (_notice(soup) or "проверь задание на сайте"))
            if before_write:
                # Do not trust the response to save as proof of persisted contents.
                resp = await get_checked(client, url)
                await pilot_preflight.check_saved(client, SDO_BASE_URL, resp, files[0])
            # Черновики: ответ надо ещё «Отправить на проверку»
            if soup.find("input", attrs={"name": "action", "value": "submit"}) or "action=submit" in resp.text:
                resp = await get_checked(client, url + "&action=submit")
                confirm = BeautifulSoup(resp.text, "html.parser").find(
                    "input", attrs={"name": "action", "value": "confirmsubmit"})
                if confirm:
                    confirm_form = confirm.find_parent("form")
                    if before_write:
                        form, statement = pilot_preflight.check_confirm_form(confirm_form)
                        _pilot_form(_action(confirm_form), form, cmid, "confirmsubmit")
                        if statement:
                            return {"status": "Черновик", "url": url, "requires_student": True,
                                    "statement": confirm_form.get_text(" ", strip=True) if confirm_form else ""}
                        current = await get_checked(client, url)
                        await pilot_preflight.check_saved(client, SDO_BASE_URL, current, files[0], draft_only=True)
                        await before_write()
                    else:
                        form = form_fields(confirm_form)
                        box = confirm_form.find("input", attrs={"name": "submissionstatement"}) if confirm_form else None
                        if confirm_form is not None and box is not None and not allow_statement:
                            return {"status": "Черновик", "url": url, "requires_student": True,
                                    "statement": confirm_form.get_text(" ", strip=True)}
                        if box is not None:
                            form["submissionstatement"] = box.get("value") or "1"
                    form["submitbutton"] = "Продолжить"
                    resp = await client.post(f"{SDO_BASE_URL}/mod/assign/view.php", data=form)
                    if before_write:
                        await _pilot_response(client, resp, cmid)
            resp = await get_checked(client, url)
            if before_write:
                await pilot_preflight.check_saved(client, SDO_BASE_URL, resp, files[0])
        except pilot_preflight.UnverifiedSubmission as e:
            raise SubmitError(str(e)) from None
        except httpx.HTTPError as e:
            logger.warning(f"СДО: сдача в задание {cmid} оборвалась: {type(e).__name__}")
            raise SdoUnavailable(UNAVAILABLE) from e
    return {"status": status_text(resp.text), "url": url}


async def remove_submission(cookie: str, cmid: int) -> dict:
    """«Удалить ответ» в задании cmid: страница подтверждения → её форма
    (action=removesubmission, sesskey). → {"status": состояние ответа после}."""
    from kapibara.features.sdo.pages import parse_assign_page
    from kapibara.features.sdo.net import SdoSessionExpired, get_checked
    url = f"{SDO_BASE_URL}/mod/assign/view.php?id={cmid}"
    async with sdo_net.client(cookie) as client:
        try:
            resp = await get_checked(client, url + "&action=removesubmissionconfirm")
            soup = BeautifulSoup(resp.text, "html.parser")
            btn = soup.find("input", attrs={"name": "action", "value": "removesubmission"})
            if not btn or not btn.find_parent("form"):
                why = _notice(soup)
                raise SubmitError("СДО не даёт удалить ответ" + (f": {why}" if why else
                                                               " — ответ уже оценён или срок прошёл"))
            form = btn.find_parent("form")
            fields = form_fields(form)
            if not fields.get("sesskey"):
                raise SubmitError("не разобрал подтверждение в СДО — удали ответ на сайте")
            resp = await client.post(_action(form), data=fields)
            if "/login/index.php" in str(resp.url):
                raise SdoSessionExpired("вход устарел")
            view = await get_checked(client, url)
        except httpx.HTTPError:
            raise SdoUnavailable(DOWN) from None
    page = parse_assign_page(view.text)
    if page["submitted"] or "action=removesubmissionconfirm" in view.text:
        raise SubmitError("СДО не удалил ответ: " + (_notice(BeautifulSoup(resp.text, "html.parser"))
                                                     or "проверь задание на сайте"))
    return {"status": page["status"], "url": url}


def can_submit(deadline: dict) -> bool:
    return cmid_of(deadline.get("description") or "") is not None and bool(deadline.get("external_id"))


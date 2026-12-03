"""Strict Moodle evidence checks used only for the one-file pilot."""

import re
from urllib.parse import unquote

import httpx
from bs4 import BeautifulSoup, Tag

ERROR = "Не удалось подтвердить состав ответа в СДО. Открой задание и проверь его вручную."
_EMPTY_STATUS = {
    "нет ответа", "ответ ещё не отправлен", "ответ еще не отправлен", "ответы пока не отправлены",
    "ни одной попытки", "нет попыток", "no submissions have been made yet", "no attempt",
    "nothing has been submitted for this assignment",
}
_STATUS = {"состояние ответа", "состояние ответа на задание", "submission status"}
_METADATA = {
    "состояние оценивания", "статус оценивания", "grading status", "оставшееся время", "time remaining",
    "срок сдачи", "последний срок", "due date", "cut-off date", "последнее изменение", "last modified",
    "ограничение по времени", "time limit", "комментарии к ответу", "submission comments",
}
_FILE_ROW = {"файл", "файлы ответа", "файлы работы", "файлы", "ответ в виде файла",
             "отправка файлов", "представление файлов", "file submissions", "file submission", "files"}
_TEXT_ROW = {"ответ в виде текста", "текст ответа", "ответ текстом", "текст онлайн", "online text"}
_SAFE_TEXT_TAGS = {"p", "div", "br", "span"}
_SUBMISSION_LINK = re.compile(r"/pluginfile\.php/[1-9][0-9]*/assignsubmission_file/submission_files/[1-9][0-9]*/[^/]+")
_DRAFT_LINK = re.compile(r"/draftfile\.php/[1-9][0-9]*/user/draft/([1-9][0-9]*)/[^/]+")


class UnverifiedSubmission(ValueError):
    """A missing, unexpected or ambiguous response is unsafe for the pilot."""

    def __init__(self):
        super().__init__(ERROR)


def pin_client(client, base, cookie):
    """Reject unexpected hosts or Moodle replacing/duplicating the session."""
    origin = httpx.URL(base)

    async def guard(request):
        values = []
        for line in request.headers.get_list("Cookie"):
            for part in line.split(";"):
                name, _, value = part.strip().partition("=")
                if name.casefold() == "moodlesession":
                    values.append((name, value))
        if (request.url.scheme != origin.scheme or request.url.netloc != origin.netloc
                or request.url.username or request.url.password or values != [("MoodleSession", cookie)]):
            raise UnverifiedSubmission()

    client.event_hooks["request"].append(guard)


def _label(element):
    return " ".join(element.get_text(" ", strip=True).casefold().split()).rstrip(":.")


def _blank_html(html):
    soup = BeautifulSoup(html, "html.parser")
    return not soup.get_text(strip=True) and all(
        tag.name in _SAFE_TEXT_TAGS and not tag.attrs for tag in soup.find_all(True)
    )


_FORM_FIELDS = {
    "savesubmission": {"files_filemanager", "userid", "lastmodified", "_qf__mod_assign_submission_form"},
    "confirmsubmit": {"_qf__mod_assign_confirm_submission_form"},
}
_EDITOR_FIELDS = {"onlinetext_editor[text]", "onlinetext_editor[itemid]", "onlinetext_editor[format]"}
_BUTTONS = {"submitbutton", "cancel"}


def _form_values(form: Tag, action: str):
    if str(form.get("method", "")).casefold() != "post":
        raise UnverifiedSubmission()
    # External form-associated controls are not described by the form subtree.
    document = form
    while document.parent is not None:
        document = document.parent
    if any(control.get("form") == form.get("id") for control in document.select("[form]")
           if form.get("id")):
        raise UnverifiedSubmission()
    allowed = _FORM_FIELDS[action] | {"action", "id", "sesskey"}
    seen = set()
    payload = {}
    editor = {}
    statement = False
    for field in form.select("input[name], textarea[name], select[name], button[name], object[name]"):
        name = str(field["name"])
        kind = str(field.get("type", "")).casefold()
        if name in seen or field.has_attr("disabled"):
            raise UnverifiedSubmission()
        seen.add(name)
        if name in _BUTTONS:
            if field.name not in {"input", "button"} or kind != "submit":
                raise UnverifiedSubmission()
        elif name == "submissionstatement" and action == "confirmsubmit":
            # Do not forward a statement control of any kind.
            statement = True
        elif name in _EDITOR_FIELDS and action == "savesubmission":
            if name.endswith("[text]") and field.name == "textarea":
                editor[name] = field.get_text()
            elif name != "onlinetext_editor[text]" and field.name == "input" and kind == "hidden":
                editor[name] = str(field.get("value", ""))
            else:
                raise UnverifiedSubmission()
        elif field.name == "input" and kind == "hidden" and (
            name in allowed or re.fullmatch(r"mform_isexpanded_id_[a-z0-9_]+", name)
        ):
            value = str(field.get("value", ""))
            if name in {"userid", "lastmodified"} and not re.fullmatch(r"[0-9]+", value):
                raise UnverifiedSubmission()
            if name.startswith(("_qf__", "mform_isexpanded_id_")) and value not in {"0", "1"}:
                raise UnverifiedSubmission()
            if name != "userid" and not name.startswith("mform_isexpanded_id_"):
                # Moodle defaults omitted userid to the authenticated user.
                payload[name] = value
        else:
            raise UnverifiedSubmission()
    if not {"id", "action", "sesskey"} <= payload.keys() or not payload["sesskey"]:
        raise UnverifiedSubmission()
    if editor:
        # Refuse a positive editor draft item ID: we have not proved that
        # separate area empty. Only inert, attribute-free empty markup is OK.
        if ("onlinetext_editor[text]" not in editor or not _blank_html(editor["onlinetext_editor[text]"])
                or editor.get("onlinetext_editor[itemid]", "0") not in {"", "0"}
                or editor.get("onlinetext_editor[format]", "1") not in {"0", "1"}):
            raise UnverifiedSubmission()
        payload.update(editor)
    return payload, statement


def check_edit_form(html, itemid):
    """Validate and return the only payload the pilot may send to save."""
    soup = BeautifulSoup(html, "html.parser")
    areas = soup.select('input[name="files_filemanager"]')
    if (len(areas) != 1 or not re.fullmatch(r"[1-9][0-9]*", itemid)
            or not (form := areas[0].find_parent("form"))):
        raise UnverifiedSubmission()
    fields, _ = _form_values(form, "savesubmission")
    if fields.get("files_filemanager") != itemid:
        raise UnverifiedSubmission()
    return fields


def check_confirm_form(form: Tag | None):
    if form is None:
        raise UnverifiedSubmission()
    return _form_values(form, "confirmsubmit")


def saved_file(html, expected_name=None, *, draft_only=False):
    """Return the unique file link from a recognised submission status table."""
    soup = BeautifulSoup(html, "html.parser")
    summaries = soup.select(".submissionstatustable")
    if len(summaries) != 1 or not (table := summaries[0].find("table")):
        raise UnverifiedSubmission()
    statuses = []
    files = []
    for row in table.find_all("tr"):
        if row.find_parent("table") is not table:
            continue
        label, value = row.find("th", recursive=False), row.find("td", recursive=False)
        if label is None or value is None or len(row.find_all("td", recursive=False)) != 1:
            raise UnverifiedSubmission()
        title = _label(label)
        if title in _STATUS:
            statuses.append(value)
        elif title in _TEXT_ROW:
            if not _blank_html(value.decode_contents()):
                raise UnverifiedSubmission()
        elif title in _FILE_ROW:
            anchors = value.find_all("a", href=True)
            if len(anchors) != 1 or value.get_text(" ", strip=True) != anchors[0].get_text(" ", strip=True):
                raise UnverifiedSubmission()
            files.append(anchors[0]["href"])
        elif title not in _METADATA:
            raise UnverifiedSubmission()
    if len(statuses) != 1:
        raise UnverifiedSubmission()
    file_links = summaries[0].find_all(href=re.compile(r"assignsubmission_file/submission_files"))
    if expected_name is None:
        if (statuses[0].get("class", []) and any(
                value.startswith("submissionstatus") and value not in {"submissionstatus", "submissionstatusnew"}
                for value in statuses[0]["class"]
        )) or _label(statuses[0]) not in _EMPTY_STATUS or files or file_links:
            raise UnverifiedSubmission()
        return None
    allowed = {"submissionstatusdraft"} if draft_only else {"submissionstatusdraft", "submissionstatussubmitted"}
    if (not allowed.intersection(statuses[0].get("class", [])) or len(files) != 1
            or len(file_links) != 1):
        raise UnverifiedSubmission()
    return files[0]


def _file_url(base, href, pattern, name):
    try:
        origin = httpx.URL(base)
        url = origin.join(href)
        path = unquote(url.raw_path.decode().partition("?")[0], errors="strict")
    except (ValueError, TypeError, UnicodeError, httpx.InvalidURL):
        raise UnverifiedSubmission() from None
    matched = pattern.fullmatch(path)
    if (not matched or path.rsplit("/", 1)[-1] != name or url.scheme != origin.scheme
            or url.netloc != origin.netloc or url.username or url.password or url.fragment):
        raise UnverifiedSubmission()
    return url, matched


async def _same_bytes(client, url, data):
    # Bound the read to the already reviewed size, regardless of Content-Length.
    offset = 0
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            raise UnverifiedSubmission()
        async for chunk in response.aiter_bytes():
            if chunk != data[offset:offset + len(chunk)]:
                raise UnverifiedSubmission()
            offset += len(chunk)
    if offset != len(data):
        raise UnverifiedSubmission()


async def check_draft(client, base, page, expected=None):
    # Moodle's 'list' action is read-only; it also includes recursive totals
    # and the directory tree, unlike 'dir' or a root-file listing alone.
    response = await client.post(
        f"{base}/repository/draftfiles_ajax.php?action=list",
        data={key: page[key] for key in ("sesskey", "client_id", "itemid")} | {"filepath": "/"},
    )
    if response.status_code != 200:
        raise UnverifiedSubmission()
    try:
        listing = response.json()
    except ValueError:
        raise UnverifiedSubmission() from None
    count, size = (1, len(expected[1])) if expected else (0, 0)
    if (not isinstance(listing, dict) or "error" in listing
            or type(listing.get("filecount")) is not int or listing["filecount"] != count
            or type(listing.get("filesize")) is not int or listing["filesize"] != size
            or not isinstance(listing.get("list"), list) or len(listing["list"]) != count
            or not isinstance(listing.get("path"), list) or len(listing["path"]) != 1
            or not isinstance(listing["path"][0], dict) or listing["path"][0].get("path") != "/"
            or not isinstance(listing.get("tree"), dict) or listing["tree"].get("children") != []):
        raise UnverifiedSubmission()
    if expected is None:
        return
    name, data = expected
    item = listing["list"][0]
    if (not isinstance(item, dict) or item.get("filename") != name or item.get("filepath") != "/"
            or item.get("type") not in {"file", "zip"} or item.get("isref") is not False
            or type(item.get("size")) is not int or item["size"] != size or not isinstance(item.get("url"), str)):
        raise UnverifiedSubmission()
    url, matched = _file_url(base, item["url"], _DRAFT_LINK, name)
    if matched[1] != page["itemid"]:
        raise UnverifiedSubmission()
    await _same_bytes(client, url, data)


async def check_saved(client, base, response, expected=None, *, draft_only=False):
    if response.status_code != 200:
        raise UnverifiedSubmission()
    href = saved_file(response.text, expected[0] if expected else None, draft_only=draft_only)
    if expected:
        url, _ = _file_url(base, href, _SUBMISSION_LINK, expected[0])
        await _same_bytes(client, url, expected[1])

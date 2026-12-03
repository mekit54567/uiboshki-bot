"""Synthetic Moodle transport for the exact-file checkpoints of the pilot."""

import base64
import json
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import HTTPException

from kapibara.features.sdo import accounts, done, submit
from webapp.routes import sdo

BASE = "https://moodle.pilot-fixture.invalid"
CMID = 15015
CARD = "/mod/assign/view.php"
EDIT = f"{CARD}?id={CMID}&action=editsubmission"
VIEW = f"{CARD}?id={CMID}"
SUBMIT = f"{VIEW}&action=submit"
UPLOAD = "/repository/repository_ajax.php?action=upload"
LIST = "/repository/draftfiles_ajax.php?action=list"
NAME = "answer.docx"
DATA = b"synthetic answer"
DRAFT_FILE = f"/draftfile.php/191/user/draft/721/{NAME}"
SAVED_FILE = f"/pluginfile.php/190/assignsubmission_file/submission_files/22/{NAME}"
EXTRA = "<tr><th>Ответ в виде текста</th><td>Другой ответ</td></tr>"
FORM = f"""
<form method="post" action="{CARD}">
  <input type="hidden" name="id" value="{CMID}">
  <input type="hidden" name="action" value="savesubmission">
  <input type="hidden" name="sesskey" value="synthetic">
  <input type="hidden" name="files_filemanager" value="721">
  <input type="hidden" name="userid" value="101">
  <input type="hidden" name="lastmodified" value="1800000000">
  <input type="hidden" name="_qf__mod_assign_submission_form" value="1">
  <input type="submit" name="submitbutton" value="Сохранить">
  <input type="submit" name="cancel" value="Отмена">
</form>
<script>
M.form_filemanager.init(Y, {json.dumps({"itemid": 721, "accepted_types": "*", "context": {"id": 190}, "client_id": "synthetic"})});
var upload = {{"type":"upload","id":12}};
</script>
"""


def summary(state, extra=""):
    css, label = {
        "empty": ("", "Нет ответа"),
        "draft": ("submissionstatusdraft", "Черновик"),
        "submitted": ("submissionstatussubmitted", "Отправлено для оценивания"),
    }[state]
    files = f'<tr><th>Файлы ответа</th><td><a href="{SAVED_FILE}">{NAME}</a></td></tr>' if state != "empty" else ""
    action = f'<a href="{SUBMIT}">Отправить</a>' if state == "draft" else ""
    return (f'<div class="submissionstatustable"><table>'
            f'<tr><th>Состояние ответа</th><td class="{css}">{label}</td></tr>'
            f'{files}{extra}</table>{action}</div>')


@pytest.mark.parametrize(
    "case,expected,expected_actions",
    [
        ("revoked", 403, ["upload"]),
        ("changed_cookie_before_save", 403, ["upload"]),
        ("changed_cookie_before_confirm", 403, ["upload", "savesubmission"]),
        ("redirect_307", 502, ["upload", "savesubmission"]),
        ("same_card_303", "submitted", ["upload", "savesubmission"]),
        ("confirmed_draft", "submitted", ["upload", "savesubmission", "confirmsubmit"]),
        ("prior_text", 400, []),
        ("prior_saved_file", 400, []),
        ("edit_text", 400, []),
        ("edit_extra_control", 400, []),
        ("edit_duplicate_field", 400, []),
        ("edit_unknown_select", 400, []),
        ("edit_added_textarea", 400, []),
        ("edit_positive_text_itemid", 400, []),
        ("edit_text_attributes", 400, []),
        ("statement_in_edit", 400, []),
        ("prior_draft_file", 400, []),
        ("draft_folder", 400, []),
        ("no_draft_list", 400, []),
        ("draft_network_error", 502, []),
        ("rotate_on_edit", 400, []),
        ("rotate_on_list", 400, []),
        ("rotate_on_upload", 400, ["upload"]),
        ("extra_after_upload", 400, ["upload"]),
        ("different_draft_bytes", 400, ["upload"]),
        ("saved_answer_changed_before_save", 400, ["upload"]),
        ("text_after_save", 400, ["upload", "savesubmission"]),
        ("different_saved_bytes", 400, ["upload", "savesubmission"]),
        ("text_added_during_confirmation", 400, ["upload", "savesubmission"]),
        ("statement_at_confirmation", "draft", ["upload", "savesubmission"]),
        ("text_control_at_confirmation", 400, ["upload", "savesubmission"]),
        ("duplicate_confirm_id", 400, ["upload", "savesubmission"]),
        ("unknown_confirm_control", 400, ["upload", "savesubmission"]),
        ("text_after_confirm", 400, ["upload", "savesubmission", "confirmsubmit"]),
        ("different_bytes_after_confirm", 400, ["upload", "savesubmission", "confirmsubmit"]),
    ],
)
async def test_pilot_moodle_checkpoints(monkeypatch, case, expected, expected_actions):
    events = []
    writes = []
    permit_live = True
    confirming = False

    async def cookie_for(_user_id):
        pytest.fail("Pilot must rely only on the cookie supplied by the before_write checkpoint")

    async def mark(user_id, cmids):
        assert (user_id, cmids) == (22, [CMID])
        events.append(("mark", CMID))

    async def recheck():
        events.append(("checkpoint", permit_live))
        if not permit_live:
            raise HTTPException(403, "Тестовый допуск отозван")
        if ((case == "changed_cookie_before_save" and writes)
                or (case == "changed_cookie_before_confirm" and confirming)):
            return "other-synthetic-fixture"
        return "synthetic-fixture"

    async def moodle(request):
        nonlocal permit_live, confirming
        assert request.url.host == "moodle.pilot-fixture.invalid"
        assert request.headers.get("cookie") == "MoodleSession=synthetic-fixture"
        swapped = {"Set-Cookie": "MoodleSession=replaced-fixture; Path=/"}
        path = request.url.raw_path.decode()
        events.append((request.method, path))
        if (request.method, path) == ("GET", EDIT):
            added = {
                "edit_text": '<textarea name="onlinetext_editor[text]">&lt;p&gt;Старый текст&lt;/p&gt;</textarea>',
                "edit_extra_control": '<input type="hidden" name="custom_submission" value="not-empty">',
                "edit_duplicate_field": f'<input type="hidden" name="id" value="{CMID}">',
                "edit_unknown_select": '<select name="custom"><option value="1">Плагин</option></select>',
                "edit_added_textarea": '<textarea name="other_text"></textarea>',
                "edit_positive_text_itemid": (
                    '<textarea name="onlinetext_editor[text]"></textarea>'
                    '<input type="hidden" name="onlinetext_editor[itemid]" value="871">'
                ),
                "edit_text_attributes": (
                    '<textarea name="onlinetext_editor[text]">&lt;p style="color:red"&gt;&lt;/p&gt;</textarea>'
                ),
                "statement_in_edit": '<input type="checkbox" name="submissionstatement">',
            }.get(case, "")
            return httpx.Response(200, text=FORM.replace("</form>", added + "</form>"),
                                  headers=swapped if case == "rotate_on_edit" else {})
        if (request.method, path) == ("GET", VIEW):
            saved = "savesubmission" in writes
            if saved or case == "prior_saved_file":
                state = "draft" if case in {
                    "confirmed_draft", "text_after_save", "text_added_during_confirmation", "statement_at_confirmation",
                    "text_control_at_confirmation", "duplicate_confirm_id", "unknown_confirm_control",
                    "text_after_confirm", "different_bytes_after_confirm", "changed_cookie_before_confirm",
                } and "confirmsubmit" not in writes else "submitted"
            else:
                state = "empty"
            extra = EXTRA if (case == "prior_text" or (case == "text_after_save" and saved)
                              or (case == "saved_answer_changed_before_save" and writes)
                              or (case == "text_added_during_confirmation" and confirming)
                              or (case == "text_after_confirm" and "confirmsubmit" in writes)) else ""
            return httpx.Response(200, text=summary(state, extra))
        if (request.method, path) == ("POST", LIST):
            params = parse_qs((await request.aread()).decode())
            assert params == {"sesskey": ["synthetic"], "client_id": ["synthetic"], "itemid": ["721"], "filepath": ["/"]}
            if case == "draft_network_error":
                raise httpx.ConnectError("synthetic outage", request=request)
            doc = {"filename": NAME, "filepath": "/", "size": len(DATA), "isref": False,
                   "type": "file", "url": DRAFT_FILE}
            listing = [doc] if writes or case == "prior_draft_file" else []
            if case == "extra_after_upload" and writes:
                listing.append({**doc, "filename": "unexpected.docx"})
            tree = {"children": [{"filepath": "/extra/"}] if case == "draft_folder" else []}
            result = {"path": [{"path": "/"}], "filecount": len(listing), "filesize": len(listing) * len(DATA),
                      "tree": tree}
            if case != "no_draft_list":
                result["list"] = listing
            return httpx.Response(200, json=result, headers=swapped if case == "rotate_on_list" else {})
        if (request.method, path) == ("POST", UPLOAD):
            assert DATA in await request.aread()
            writes.append("upload")
            if case == "revoked":
                permit_live = False
            return httpx.Response(200, json={"file": NAME}, headers=swapped if case == "rotate_on_upload" else {})
        if (request.method, path) == ("GET", DRAFT_FILE):
            return httpx.Response(200, content=DATA.upper() if case == "different_draft_bytes" else DATA)
        if (request.method, path) == ("GET", SAVED_FILE):
            mismatch = case == "different_saved_bytes" or (case == "different_bytes_after_confirm" and "confirmsubmit" in writes)
            return httpx.Response(200, content=DATA.upper() if mismatch else DATA)
        if (request.method, path) == ("GET", SUBMIT):
            confirming = True
            statement = {
                "statement_at_confirmation": '<textarea name="submissionstatement">Подтверждаю</textarea>',
                "text_control_at_confirmation": '<textarea name="onlinetext_editor[text]">Чужой текст</textarea>',
                "duplicate_confirm_id": f'<input type="hidden" name="id" value="{CMID}">',
                "unknown_confirm_control": '<input type="hidden" name="new_submission_plugin" value="1">',
            }.get(case, "")
            return httpx.Response(200, text=f"""
                <form method="post" action="{CARD}">
                  <input type="hidden" name="id" value="{CMID}">
                  <input type="hidden" name="sesskey" value="synthetic">
                  <input type="hidden" name="_qf__mod_assign_confirm_submission_form" value="1">
                  <input type="hidden" name="action" value="confirmsubmit">{statement}
                </form>""")
        if (request.method, path) == ("POST", CARD):
            payload = parse_qs((await request.aread()).decode())
            assert payload["id"] == [str(CMID)] and payload["sesskey"] == ["synthetic"]
            assert "submissionstatement" not in payload and "userid" not in payload
            action, = payload["action"]
            if action == "savesubmission":
                assert payload["lastmodified"] == ["1800000000"]
                assert payload["_qf__mod_assign_submission_form"] == ["1"]
            else:
                assert payload["_qf__mod_assign_confirm_submission_form"] == ["1"]
            writes.append(action)
            return httpx.Response(307 if case == "redirect_307" else 303, headers={"Location": VIEW})
        raise AssertionError("Unexpected method or target in the synthetic Moodle transport")

    def client(cookie, timeout):
        assert cookie == "synthetic-fixture"
        return httpx.AsyncClient(transport=httpx.MockTransport(moodle), cookies={"MoodleSession": cookie},
                                 follow_redirects=True, trust_env=False)

    monkeypatch.setattr(accounts, "cookie_for", cookie_for)
    monkeypatch.setattr(done, "mark", mark)
    monkeypatch.setattr(submit, "SDO_BASE_URL", BASE)
    monkeypatch.setattr(submit.sdo_net, "client", client)

    body = sdo.SdoSubmit(cmid=CMID, files=[sdo.SdoFile(name=NAME, data=base64.b64encode(DATA).decode())])
    user = {"id": 22, "via": "personal_ai"}
    if isinstance(expected, int):
        with pytest.raises(HTTPException) as error:
            await sdo.submit_checked(body, user, before_write=recheck)
        assert error.value.status_code == expected
        assert ("mark", CMID) not in events
    else:
        result = await sdo.submit_checked(body, user, before_write=recheck)
        assert result["state"] == expected
        assert ("mark", CMID) in events if expected == "submitted" else ("mark", CMID) not in events
    assert writes == expected_actions
    if case == "revoked":
        assert events[-1] == ("checkpoint", False)
    if case == "redirect_307":
        assert events[-1] == ("POST", CARD)
    if case == "same_card_303":
        after_save = events[events.index(("POST", CARD)) + 1:-1]
        assert after_save and ("GET", VIEW) in after_save and all(event[0] == "GET" for event in after_save)

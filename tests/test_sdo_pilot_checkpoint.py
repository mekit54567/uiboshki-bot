"""Synthetic Moodle transport tests for the write checkpoints of the pilot."""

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
UPLOAD = "/repository/repository_ajax.php?action=upload"
FORM = f"""
<form method="post" action="{CARD}">
  <input type="hidden" name="id" value="{CMID}">
  <input type="hidden" name="action" value="savesubmission">
  <input type="hidden" name="sesskey" value="synthetic">
  <input type="hidden" name="files_filemanager" value="721">
</form>
<script>
M.form_filemanager.init(Y, {json.dumps({"itemid": 721, "context": {"id": 190}, "client_id": "synthetic"})});
var upload = {{"type":"upload","id":12}};
</script>
"""
SUBMITTED = '<table><td class="submissionstatussubmitted">Отправлено для оценивания</td></table>'


@pytest.mark.parametrize(
    "case,save_status,result",
    [("revoked", 200, 403), ("redirect_307", 307, 502), ("same_card_303", 303, "submitted")],
)
async def test_pilot_moodle_checkpoint_does_not_repeat_or_skip_writes(monkeypatch, case, save_status, result):
    events = []
    permit_live = True

    async def cookie_for(user_id):
        assert user_id == 22
        return "synthetic-fixture"

    async def mark(user_id, cmids):
        assert (user_id, cmids) == (22, [CMID])
        events.append(("mark", CMID))

    async def recheck():
        events.append(("checkpoint", permit_live))
        if not permit_live:
            raise HTTPException(403, "Тестовый допуск отозван")

    async def moodle(request):
        nonlocal permit_live
        assert request.url.host == "moodle.pilot-fixture.invalid"
        path = request.url.raw_path.decode()
        events.append((request.method, path))
        if (request.method, path) == ("GET", EDIT):
            return httpx.Response(200, text=FORM)
        if (request.method, path) == ("POST", UPLOAD):
            assert b"synthetic answer" in await request.aread()
            if case == "revoked":
                permit_live = False
            return httpx.Response(200, json={"file": "answer.docx"})
        if (request.method, path) == ("POST", CARD):
            payload = parse_qs((await request.aread()).decode())
            assert payload["id"] == [str(CMID)] and payload["action"] == ["savesubmission"]
            assert payload["sesskey"] == ["synthetic"]
            assert case != "revoked", "Saving form after revoke must never reach Moodle"
            return httpx.Response(save_status, headers={"Location": VIEW})
        if (request.method, path) == ("GET", VIEW):
            assert case == "same_card_303"
            return httpx.Response(200, text=SUBMITTED)
        raise AssertionError("Unexpected method or target in the synthetic Moodle transport")

    def client(cookie, timeout):
        assert cookie == "synthetic-fixture"
        return httpx.AsyncClient(transport=httpx.MockTransport(moodle), follow_redirects=True, trust_env=False)

    monkeypatch.setattr(accounts, "cookie_for", cookie_for)
    monkeypatch.setattr(done, "mark", mark)
    monkeypatch.setattr(submit, "SDO_BASE_URL", BASE)
    monkeypatch.setattr(submit.sdo_net, "client", client)

    body = sdo.SdoSubmit(cmid=CMID, files=[
        sdo.SdoFile(name="answer.docx", data=base64.b64encode(b"synthetic answer").decode()),
    ])
    user = {"id": 22, "via": "personal_ai"}
    initial = [("GET", EDIT), ("checkpoint", True), ("POST", UPLOAD)]
    if isinstance(result, int):
        with pytest.raises(HTTPException) as error:
            await sdo.submit_checked(body, user, before_write=recheck)
        assert error.value.status_code == result
        if case == "revoked":
            assert events == [*initial, ("checkpoint", False)]
        else:
            assert events == [*initial, ("checkpoint", True), ("POST", CARD)]
    else:
        submitted = await sdo.submit_checked(body, user, before_write=recheck)
        assert submitted["state"] == result
        # Any request after save can only read the exact canonical target.
        assert events[:5] == [*initial, ("checkpoint", True), ("POST", CARD)]
        assert events[5:-1] and all(event == ("GET", VIEW) for event in events[5:-1])
        assert events[-1] == ("mark", CMID)

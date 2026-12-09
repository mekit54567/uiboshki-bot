import base64
from datetime import datetime, UTC
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tools.rustore_stage import (Api, ORIGIN, PACKAGE, READY_URL, StageError, VERSIONS, get_identity, read_state, report,
                           signed_request, stage, staging_lock, verify_ready)

NOTES = 'В расписании теперь отдельные метки для сессии.'
FAKE_APK = b'fixture apk data'
APK_HASH = sha256(FAKE_APK).hexdigest()
APK_NAME = f'kapibara-412-{APK_HASH}.apk'
IDENTITY = {'package': PACKAGE, 'versionName': '2.0.2', 'versionCode': 412, 'apkSize': len(FAKE_APK),
            'apkSha256': APK_HASH, 'filename': APK_NAME, 'certificateSha256': 'a' * 64, 'readySha': 'c' * 40}
APP_ID = 4098
DRAFT_ID = 7811
DETAIL = f'/public/v2/application/{PACKAGE}/version/{DRAFT_ID}'
UPLOAD = f'{VERSIONS}/{DRAFT_ID}/apk'
COMMIT = f'{VERSIONS}/{DRAFT_ID}/commit'


def ok(body=None):
    return httpx.Response(200, json={'code': 'OK', 'body': body})


class Store:
    def __init__(self):
        self.draft = None
        self.other_draft = None
        self.post_calls = []
        self.uncertain_before = None
        self.uncertain_after = None
        self.wrong_file = False
        self.commit_pending_reads = 0
        self.commit_accepted = False
        self.wrong_type = False
        self.result_client = Api(httpx.Client(base_url=ORIGIN, transport=httpx.MockTransport(self.handle)))
        self.result_client.token = 'fixture-token'

    def handle(self, request):
        assert request.headers['Public-Token'] == 'fixture-token'
        path = request.url.path
        if request.method == 'POST':
            self.post_calls.append(path)
            if self.uncertain_before == path:
                raise httpx.ReadTimeout('secret fixture error', request=request)
            response = self.mutate(request, path)
            if self.uncertain_after == path:
                raise httpx.ReadTimeout('secret fixture error', request=request)
            return response
        assert request.method == 'GET'
        if path == '/public/v1/application':
            assert request.url.params['appPackage'] == PACKAGE
            return ok({'content': [{'appId': APP_ID, 'packageName': PACKAGE}]})
        if path == VERSIONS:
            if request.url.params['filterTestingType'] == 'ALL':
                assert request.url.params['page'] == '0'
                items = [{'versionId': 4, 'versionCode': 380, 'versionName': '2.0.0', 'versionStatus': 'ACTIVE'}]
                if self.draft:
                    items.append({'versionId': DRAFT_ID, 'versionStatus': self.draft['versionStatus']})
            else:
                assert request.url.params['filterTestingType'] == 'BETA'
                assert request.url.params['versionStatuses'] == 'DRAFT'
                items = [{'versionId': 21, 'versionStatus': 'DRAFT'}] if self.other_draft else []
            return ok({'pageNumber': 0, 'totalPages': 1, 'content': items})
        assert path == DETAIL
        if self.commit_accepted and self.commit_pending_reads:
            self.commit_pending_reads -= 1
            return ok({**self.draft, 'versionStatus': 'DRAFT'})
        return ok(self.draft)

    def mutate(self, request, path):
        if path == VERSIONS:
            assert json.loads(request.content) == {'publishType': 'MANUAL', 'partialValue': 100, 'whatsNew': NOTES}
            assert self.draft is None
            self.draft = {'appId': APP_ID, 'versionId': DRAFT_ID, 'publishType': 'INSTANTLY' if self.wrong_type else 'MANUAL',
                          'partialValue': 100, 'testingType': 'PRODUCTION', 'versionStatus': 'DRAFT', 'whatsNew': NOTES,
                          'packages': []}
            return ok(DRAFT_ID)
        if path == UPLOAD:
            assert request.url.params['isMainApk'] == 'true'
            assert APK_NAME.encode() in request.content and FAKE_APK in request.content
            self.draft['packages'] = [{'isMainApk': True, 'fileName': APK_NAME, 'size': len(FAKE_APK),
                                       'verName': '2.0.2', 'verCode': 411 if self.wrong_file else 412}]
            return ok()
        assert path == COMMIT
        assert self.draft['publishType'] == 'MANUAL'
        self.draft['versionStatus'] = 'TAKEN_FOR_MODERATION'
        self.commit_accepted = True
        return ok()


@pytest.fixture
def release(tmp_path):
    store = Store()
    apk = tmp_path / 'fixture.apk'
    apk.write_bytes(FAKE_APK)
    yield store, tmp_path / 'state.json', apk
    store.result_client.client.close()


def send(release, preflight=lambda: None):
    store, journal, apk = release
    return stage(store.result_client, journal, apk, IDENTITY, NOTES, '', preflight)


def test_signature_is_rsa_pkcs1_sha512_and_login_reads_jwe():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_der = private.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
    key = base64.b64encode(key_der).decode()
    fixed = datetime(2026, 12, 9, tzinfo=UTC)
    proof = signed_request('fixture-id', key, fixed)
    assert proof['timestamp'] == '2026-12-09T00:00:00.000+00:00'

    def validate(proof):
        private.public_key().verify(base64.b64decode(proof['signature']),
                                    (proof['keyId'] + proof['timestamp']).encode(), padding.PKCS1v15(), hashes.SHA512())

    def handle(request):
        assert request.method == 'POST' and request.url.path == '/public/auth/'
        assert 'Public-Token' not in request.headers
        validate(json.loads(request.content))
        return ok({'jwe': 'fixture-jwe', 'ttl': 900})

    validate(proof)
    with httpx.Client(base_url=ORIGIN, transport=httpx.MockTransport(handle)) as client:
        api = Api(client)
        api.login('fixture-id', key)
        assert api.token == 'fixture-jwe'


def test_signed_artifact_gate_checks_package_version_and_trusted_signature(release):
    _, _, apk = release
    badging = SimpleNamespace(stdout="package: name='ru.uiboshki.app' versionCode='412' versionName='2.0.2'\n")
    signer = SimpleNamespace(stdout=f"Signer #1 certificate SHA-256 digest: {'a' * 64}\n")
    with patch('tools.rustore_stage.subprocess.run', side_effect=[badging, signer]):
        result = get_identity(apk, '2.0.2', 412, 'a' * 64, 'aapt2', 'apksigner', APK_HASH)
    assert result['apkSha256'] == APK_HASH and result['filename'] == APK_NAME
    with patch('tools.rustore_stage.subprocess.run', side_effect=[badging, signer]), pytest.raises(StageError):
        get_identity(apk, '2.0.2', 412, 'b' * 64, 'aapt2', 'apksigner', APK_HASH)
    with patch('tools.rustore_stage.subprocess.run', return_value=badging), pytest.raises(StageError):
        get_identity(apk, '2.0.1', 412, 'a' * 64, 'aapt2', 'apksigner', APK_HASH)


@pytest.mark.parametrize(('reported_sha', 'db', 'accepted'), [('c' * 7, True, True), ('c' * 40, True, True),
                                                              ('d' * 7, True, False), ('c' * 7, False, False)])
def test_ready_sha_gate(reported_sha, db, accepted):
    def handle(request):
        assert request.method == 'GET' and str(request.url) == READY_URL
        return httpx.Response(200, json={'ok': True, 'db': db, 'commit': reported_sha})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        if accepted:
            verify_ready(client, 'c' * 40)
        else:
            with pytest.raises(StageError):
                verify_ready(client, 'c' * 40)


def test_full_manual_flow_checks_ready_before_each_post_and_reports_ready_on_resume(release):
    store, journal, _ = release
    checkpoints = []
    result = send(release, lambda: checkpoints.append(list(store.post_calls)))
    assert checkpoints == [[], [VERSIONS], [VERSIONS, UPLOAD]]
    assert result['versionId'] == DRAFT_ID and result['versionCode'] == 412
    assert result['publishType'] == 'MANUAL' and result['versionStatus'] == 'TAKEN_FOR_MODERATION'
    assert store.post_calls == [VERSIONS, UPLOAD, COMMIT]
    store.draft['versionStatus'] = 'READY_FOR_PUBLICATION'
    assert send(release)['versionStatus'] == 'READY_FOR_PUBLICATION'
    assert report(store.result_client, read_state(journal))['versionStatus'] == 'READY_FOR_PUBLICATION'
    assert store.post_calls == [VERSIONS, UPLOAD, COMMIT]


def test_preflight_halts_when_runtime_changes_before_commit(release):
    store, journal, _ = release

    def preflight():
        if UPLOAD in store.post_calls:
            raise StageError('wrong production revision')

    with pytest.raises(StageError, match='wrong production revision'):
        send(release, preflight)
    assert store.post_calls == [VERSIONS, UPLOAD]
    assert read_state(journal)['phase'] == 'upload_pending'
    assert send(release)['versionStatus'] == 'TAKEN_FOR_MODERATION'
    assert store.post_calls == [VERSIONS, UPLOAD, COMMIT]


@pytest.mark.parametrize('testing_type', ['release', 'beta'])
def test_existing_draft_is_preserved(release, testing_type):
    store, _, _ = release
    if testing_type == 'beta':
        store.other_draft = True
    else:
        store.draft = {'versionStatus': 'DRAFT'}
    with pytest.raises(StageError, match='уже есть черновик'):
        send(release)
    assert store.post_calls == []


def test_ambiguous_create_never_reposts_or_adopts_unconfirmed_draft(release):
    store, journal, _ = release
    store.uncertain_after = VERSIONS
    with pytest.raises(StageError, match='ответ не подтверждён') as initial:
        send(release)
    assert 'secret fixture error' not in str(initial.value)
    assert read_state(journal)['phase'] == 'create_pending'
    with pytest.raises(StageError, match='Создание черновика не подтверждено'):
        send(release)
    assert store.post_calls == [VERSIONS] and store.draft['versionStatus'] == 'DRAFT'


@pytest.mark.parametrize(('uncertain', 'expected_phase'), [(UPLOAD, 'upload_pending'), (COMMIT, 'submit_pending')])
def test_reconcile_ambiguous_response_when_post_succeeded(release, uncertain, expected_phase):
    store, journal, _ = release
    store.uncertain_after = uncertain
    with pytest.raises(StageError, match='ответ не подтверждён'):
        send(release)
    assert read_state(journal)['phase'] == expected_phase
    assert send(release)['versionStatus'] == 'TAKEN_FOR_MODERATION'
    assert store.post_calls == [VERSIONS, UPLOAD, COMMIT]


@pytest.mark.parametrize('uncertain', [UPLOAD, COMMIT])
def test_do_not_retry_post_when_remote_does_not_confirm(release, uncertain):
    store, _, _ = release
    store.uncertain_before = uncertain
    with pytest.raises(StageError):
        send(release)
    with pytest.raises(StageError):
        send(release)
    assert store.post_calls.count(uncertain) == 1
    assert store.draft['versionStatus'] == 'DRAFT'


def test_cannot_submit_wrong_code_or_automatic_publication(release):
    store, journal, _ = release
    store.wrong_file = True
    with pytest.raises(StageError, match='другой APK'):
        send(release)
    assert store.post_calls == [VERSIONS, UPLOAD]
    store.draft['packages'][0]['verCode'] = 412
    store.draft['publishType'] = 'INSTANTLY'
    with pytest.raises(StageError, match='отличается'):
        send(release)
    assert store.post_calls == [VERSIONS, UPLOAD] and read_state(journal)['phase'] == 'upload_pending'


def test_rejected_state_is_an_error_and_no_retry(release):
    store, journal, _ = release
    send(release)
    store.draft['versionStatus'] = 'REJECTED_BY_MODERATOR'
    with pytest.raises(StageError, match='REJECTED_BY_MODERATOR'):
        report(store.result_client, read_state(journal))
    assert store.post_calls == [VERSIONS, UPLOAD, COMMIT]


def test_stage_single_writer_with_same_journal(release):
    _, journal, _ = release
    with staging_lock(), pytest.raises(StageError, match='используется'), staging_lock():
        pytest.fail('lock allowed another writer')


def test_delayed_commit_confirmation_polls_get_and_does_not_repeat_post(release):
    store, _, _ = release
    store.commit_pending_reads = 1
    with patch('tools.rustore_stage.sleep') as delay:
        assert send(release)['versionStatus'] == 'TAKEN_FOR_MODERATION'
    delay.assert_called_once_with(2)
    assert store.post_calls == [VERSIONS, UPLOAD, COMMIT]


def test_approved_apk_digest_is_required(tmp_path):
    apk = tmp_path / 'approved.apk'
    apk.write_bytes(FAKE_APK)
    sdk = [SimpleNamespace(stdout="package: name='ru.uiboshki.app' versionCode='412' versionName='2.0.2'"),
           SimpleNamespace(stdout="Signer #1 certificate SHA-256 digest: " + 'a' * 64)]
    with patch('tools.rustore_stage.subprocess.run', side_effect=sdk), pytest.raises(StageError, match='SHA-256 APK'):
        get_identity(apk, '2.0.2', 412, 'a' * 64, 'aapt2', 'apksigner', 'b' * 64)

"""tools/asc_listing.py: токен для App Store Connect и разбор аргументов без сети."""
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

jwt = pytest.importorskip("jwt")
ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import asc_listing  # noqa: E402


def _p8() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    priv = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()
    pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                        serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return priv, pub


def test_token_claims():
    priv, pub = _p8()
    token = asc_listing.make_token("KEY123", "issuer-1", priv)
    head = jwt.get_unverified_header(token)
    assert head["kid"] == "KEY123" and head["alg"] == "ES256"
    claims = jwt.decode(token, pub, algorithms=["ES256"], audience="appstoreconnect-v1")
    assert claims["iss"] == "issuer-1"
    assert claims["exp"] - claims["iat"] <= 20 * 60


def test_no_keys_is_error(monkeypatch, tmp_path):
    for k in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8"):
        monkeypatch.delenv(k, raising=False)
    f = tmp_path / "n.md"
    f.write_text("текст", encoding="utf-8")
    assert asc_listing.main(["--version", "2.0.1", "--whats-new", str(f), "--screens", str(tmp_path)]) == 2


def test_new_ios_version_releases_only_after_approval(capsys):
    asc = Mock(dry=False)
    asc.get.return_value = []
    asc.call.return_value = {"data": {"id": "new-version"}}

    assert asc_listing.ensure_version(asc, "app-id", "2.1.0") == "new-version"
    asc.get.assert_called_once_with("/v1/apps/app-id/appStoreVersions", **{
        "filter[versionString]": "2.1.0", "filter[platform]": "IOS",
    })
    asc.call.assert_called_once_with("POST", "/v1/appStoreVersions", json={"data": {
        "type": "appStoreVersions",
        "attributes": {"platform": "IOS", "versionString": "2.1.0", "releaseType": "AFTER_APPROVAL"},
        "relationships": {"app": {"data": {"type": "apps", "id": "app-id"}}},
    }})
    assert "после одобрения Apple" in capsys.readouterr().out


@pytest.mark.parametrize("release_type", ["MANUAL", "SCHEDULED", "AFTER_APPROVAL", None])
def test_existing_version_keeps_release_setting(release_type, capsys):
    attributes = {"appStoreState": "PREPARE_FOR_SUBMISSION"}
    if release_type is not None:
        attributes["releaseType"] = release_type
    asc = Mock(dry=False)
    asc.get.return_value = [{"id": "existing-version", "attributes": attributes}]

    assert asc_listing.ensure_version(asc, "app-id", "2.1.0") == "existing-version"
    asc.call.assert_not_called()  # даже черновик с MANUAL или SCHEDULED не меняем
    output = capsys.readouterr().out
    assert (release_type or "не указан в ответе") in output
    assert "существующая настройка не изменена" in output


def test_dry_run_does_not_send_creation(monkeypatch, capsys):
    asc = asc_listing.Asc("synthetic-token", dry=True)
    monkeypatch.setattr(asc, "get", Mock(return_value=[]))
    request = Mock(side_effect=AssertionError("dry run must not write"))
    monkeypatch.setattr(asc.http, "request", request)
    try:
        assert asc_listing.ensure_version(asc, "app-id", "2.1.0") == "DRY"
        request.assert_not_called()
        output = capsys.readouterr().out
        assert "[dry-run] POST /v1/appStoreVersions" in output
        assert "будет создана" in output and "после одобрения Apple" in output
    finally:
        asc.http.close()


@pytest.mark.parametrize("existing", [False, True])
def test_listing_does_not_submit_or_change_existing_release(monkeypatch, tmp_path, existing):
    for name in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8"):
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.setattr(asc_listing, "make_token", Mock(return_value="synthetic"))
    calls = []

    class FakeAsc:
        dry = False

        def get(self, path, **_params):
            if path == "/v1/apps":
                return [{"id": "app"}]
            if path == "/v1/apps/app/appStoreVersions":
                return ([{"id": "version", "attributes": {"appStoreState": "PREPARE_FOR_SUBMISSION",
                                                             "releaseType": "MANUAL"}}] if existing else [])
            if path == "/v1/appStoreVersions/version/appStoreVersionLocalizations":
                return [{"id": "ru", "attributes": {"locale": "ru"}}]
            raise AssertionError(path)

        def call(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            if path == "/v1/appStoreVersions":
                return {"data": {"id": "version"}}
            return {"data": {}}

    monkeypatch.setattr(asc_listing, "Asc", lambda *_: FakeAsc())
    note = tmp_path / "note.md"
    note.write_text("Изменения", encoding="utf-8")
    assert asc_listing.main(["--version", "2.1.0", "--whats-new", str(note), "--screens", str(tmp_path)]) == 0
    assert [(method, path) for method, path, _ in calls] == (
        ([] if existing else [("POST", "/v1/appStoreVersions")]) +
        [("PATCH", "/v1/appStoreVersionLocalizations/ru")]
    )
    if not existing:
        assert calls[0][2]["json"]["data"]["attributes"]["releaseType"] == "AFTER_APPROVAL"


@pytest.mark.parametrize(("folder", "display_type"), [
    ("appstore-6.9", "APP_IPHONE_67"),
    ("appstore-6.3", "APP_IPHONE_61"),
])
def test_upload_uses_apple_display_type(monkeypatch, tmp_path, folder, display_type):
    for name in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setattr(asc_listing, "make_token", Mock(return_value="token"))
    monkeypatch.setattr(asc_listing, "find_app", Mock(return_value="app"))
    monkeypatch.setattr(asc_listing, "ensure_version", Mock(return_value="version"))
    monkeypatch.setattr(asc_listing, "set_whats_new", Mock(return_value=[{"id": "ru"}]))
    monkeypatch.setattr(asc_listing, "png_or_jpg_size", Mock(return_value=asc_listing.SETS[folder][1]))
    upload = Mock()
    monkeypatch.setattr(asc_listing, "upload_set", upload)
    note = tmp_path / "note.md"
    note.write_text("Что нового", encoding="utf-8")
    (tmp_path / folder).mkdir()
    shot = tmp_path / folder / "1-today.jpg"
    shot.touch()

    assert asc_listing.main(["--version", "2.0.1", "--whats-new", str(note), "--screens", str(tmp_path)]) == 0
    assert upload.call_args.args[1:] == ("ru", display_type, [shot])


def test_attach_build_only_for_requested_ios_version():
    asc = Mock(dry=False)
    asc.get.return_value = [{"id": "processed-build"}]
    asc.call.return_value = {"data": None}

    asc_listing.attach_build(asc, "app-id", "version-id", "2.0.1", "369")

    asc.get.assert_called_once_with("/v1/builds", **{
        "filter[app]": "app-id", "filter[preReleaseVersion.platform]": "IOS",
        "filter[preReleaseVersion.version]": "2.0.1", "filter[version]": "369",
        "filter[processingState]": "VALID", "filter[expired]": "false",
    })
    asc.call.assert_called_with("PATCH", "/v1/appStoreVersions/version-id/relationships/build",
                                json={"data": {"type": "builds", "id": "processed-build"}})


def test_automatic_notes_are_version_and_locale_specific(tmp_path):
    store = tmp_path / 'docs' / 'store'
    store.mkdir(parents=True)
    old = store / 'whats-new-2.0.1.md'
    old.write_text('old', encoding='utf-8')
    ru = store / 'whats-new-2.0.3-ru.md'
    ru.write_text('новый', encoding='utf-8')
    en = store / 'whats-new-2.0.3-en-US.md'
    en.write_text('new', encoding='utf-8')
    assert asc_listing.resolve_notes('2.0.1', 'ru', None, tmp_path) == old
    assert asc_listing.resolve_notes('2.0.3', 'ru', None, tmp_path) == ru
    assert asc_listing.resolve_notes('2.0.3', 'en-US', None, tmp_path) == en
    assert asc_listing.resolve_notes('2.0.4', 'ru', None, tmp_path) is None
    assert asc_listing.resolve_notes('2.0.1', 'en-US', None, tmp_path) is None
    assert asc_listing.resolve_notes('2.0.4', 'ru', old, tmp_path) == old


@pytest.mark.parametrize(('version', 'locale'), [('../2.0.1', 'ru'), ('2.0.1', '../ru'), ('2.0.1', '')])
def test_invalid_version_or_locale_cannot_escape_store(version, locale, tmp_path):
    with pytest.raises(ValueError):
        asc_listing.resolve_notes(version, locale, None, tmp_path)


def test_missing_note_prints_unapproved_draft_and_never_uses_apple(monkeypatch, tmp_path, capsys):
    pending = tmp_path / 'changelog.d' / 'next'
    pending.mkdir(parents=True)
    (pending / 'feature.md').write_text('- Удобнее искать лекции.', encoding='utf-8')
    monkeypatch.setattr(asc_listing, 'resolve_notes', lambda *args: None)
    monkeypatch.setattr(asc_listing, 'draft_for', lambda version: ('next (не привязано к версии)',
                                                                  '[feature.md]\n- Удобнее искать лекции.'))
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    apple = Mock(side_effect=AssertionError('no Apple calls'))
    monkeypatch.setattr(asc_listing, 'Asc', apple)
    assert asc_listing.main(['--version', '2.0.4', '--screens', str(tmp_path)]) == 2
    output = capsys.readouterr()
    assert '[feature.md]' not in output.out
    assert 'не привязано к версии' in summary.read_text(encoding='utf-8')
    assert '[feature.md]' in summary.read_text(encoding='utf-8')
    assert '2.0.4' in output.err
    apple.assert_not_called()


def test_pending_draft_contains_sources(tmp_path):
    notes = tmp_path / 'changelog.d' / 'next'
    notes.mkdir(parents=True)
    (notes / 'a.md').write_text('- Пример', encoding='utf-8')
    assert asc_listing.pending_draft(tmp_path) == '[a.md]\n- Пример'


def test_only_requested_locale_changes_and_existing_text_is_preserved():
    asc = Mock(dry=False)
    asc.get.return_value = [
        {'id': 'en-id', 'attributes': {'locale': 'en-US', 'whatsNew': 'English'}},
        {'id': 'ru-id', 'attributes': {'locale': 'ru', 'whatsNew': 'старый'}},
    ]
    with pytest.raises(asc_listing.AscError, match='--replace-whats-new'):
        asc_listing.set_whats_new(asc, 'version', 'новый')
    asc.call.assert_not_called()
    result = asc_listing.set_whats_new(asc, 'version', 'новый', replace=True)
    assert [loc['id'] for loc in result] == ['ru-id']
    asc.call.assert_called_once_with('PATCH', '/v1/appStoreVersionLocalizations/ru-id', json={'data': {
        'type': 'appStoreVersionLocalizations', 'id': 'ru-id', 'attributes': {'whatsNew': 'новый'}}})


def test_matching_text_is_not_patched():
    asc = Mock(dry=False)
    loc = {'id': 'ru', 'attributes': {'locale': 'ru', 'whatsNew': 'готово'}}
    asc.get.return_value = [loc]
    assert asc_listing.set_whats_new(asc, 'version', 'готово') == [loc]
    asc.call.assert_not_called()


def test_missing_locale_created_without_changing_other_locales():
    asc = Mock(dry=False)
    asc.get.return_value = [{'id': 'en', 'attributes': {'locale': 'en-US', 'whatsNew': 'keep'}}]
    asc.call.return_value = {'data': {'id': 'ru'}}
    assert asc_listing.set_whats_new(asc, 'version', 'текст') == [{'id': 'ru'}]
    body = asc.call.call_args.kwargs['json']['data']
    assert body['attributes'] == {'locale': 'ru', 'whatsNew': 'текст'}
    assert asc.call.call_args.args == ('POST', '/v1/appStoreVersionLocalizations')


@pytest.mark.parametrize('state', ['READY_FOR_SALE', 'WAITING_FOR_REVIEW', None])
def test_noneditable_version_cannot_be_changed_even_with_replace(state):
    asc = Mock(dry=False)
    asc.get.return_value = [{'id': 'version', 'attributes': {'appStoreState': state}}]
    with pytest.raises(asc_listing.AscError, match='не в состоянии подготовки'):
        asc_listing.ensure_version(asc, 'app', '2.0.3')
    asc.call.assert_not_called()


def test_workflow_auto_selection_and_manual_options():
    import yaml

    workflow = Path(__file__).resolve().parents[1] / '.github' / 'workflows' / 'asc-listing.yml'
    data = yaml.safe_load(workflow.read_text(encoding='utf-8'))
    inputs = data[True]['workflow_dispatch']['inputs']
    assert inputs['whats_new']['required'] is False
    assert 'default' not in inputs['whats_new']
    assert inputs['locale']['default'] == 'ru'
    assert inputs['replace_whats_new']['default'] is False
    run = data['jobs']['listing']['steps'][-1]['run']
    assert '--version "$VERSION" --locale "$LOCALE"' in run
    assert 'if [ "$LOCALE" = "ru" ]; then ARGS+=(--screens docs/store/screens/framed); fi' in run
    assert 'if [ -n "$WHATS_NEW" ]' in run
    assert '--replace-whats-new' in run


def test_committed_203_notes_do_not_mix_with_other_versions():
    path = asc_listing.resolve_notes('2.0.3', 'ru', None)
    assert path is not None and path.name == 'whats-new-2.0.3-ru.md'
    assert 'Подключить AI-агента' in path.read_text(encoding='utf-8')
    assert asc_listing.resolve_notes('2.0.3', 'en-US', None) is None


def test_main_automatically_picks_exact_release_and_locale(monkeypatch, tmp_path):
    for key in ('ASC_KEY_ID', 'ASC_ISSUER_ID', 'ASC_KEY_P8'):
        monkeypatch.setenv(key, 'synthetic')
    monkeypatch.setattr(asc_listing, 'make_token', Mock(return_value='synthetic'))
    monkeypatch.setattr(asc_listing, 'Asc', Mock())
    monkeypatch.setattr(asc_listing, 'find_app', Mock(return_value='app'))
    monkeypatch.setattr(asc_listing, 'ensure_version', Mock(return_value='version'))
    write = Mock(return_value=[{'id': 'ru'}])
    monkeypatch.setattr(asc_listing, 'set_whats_new', write)
    assert asc_listing.main(['--version', '2.0.3', '--screens', str(tmp_path)]) == 0
    assert write.call_args.args[2] == (asc_listing.ROOT / 'docs/store/whats-new-2.0.3-ru.md').read_text(encoding='utf-8').strip()
    assert write.call_args.args[3] == 'ru' and write.call_args.kwargs['replace'] is False


def test_dry_run_new_locale_does_not_read_nonexistent_remote_screenshot_set(tmp_path):
    asc = Mock(dry=True)
    asc_listing.upload_set(asc, 'DRY', 'APP_IPHONE_67', [tmp_path / '1.jpg'])
    asc.get.assert_not_called()
    asc.call.assert_not_called()


def test_main_without_screens_never_changes_images(monkeypatch, tmp_path):
    for key in ('ASC_KEY_ID', 'ASC_ISSUER_ID', 'ASC_KEY_P8'):
        monkeypatch.setenv(key, 'synthetic')
    monkeypatch.setattr(asc_listing, 'make_token', Mock(return_value='synthetic'))
    monkeypatch.setattr(asc_listing, 'Asc', Mock())
    monkeypatch.setattr(asc_listing, 'find_app', Mock(return_value='app'))
    monkeypatch.setattr(asc_listing, 'ensure_version', Mock(return_value='version'))
    monkeypatch.setattr(asc_listing, 'set_whats_new', Mock(return_value=[{'id': 'en'}]))
    upload = Mock(side_effect=AssertionError('screens must not be changed'))
    monkeypatch.setattr(asc_listing, 'upload_set', upload)
    note = tmp_path / 'en.md'
    note.write_text('Updated', encoding='utf-8')
    assert asc_listing.main(['--version', '2.0.3', '--locale', 'en-US', '--whats-new', str(note)]) == 0
    upload.assert_not_called()


def test_exact_ios_mapping_uses_only_corresponding_changelog_section(tmp_path):
    import json

    store = tmp_path / 'docs' / 'store'
    store.mkdir(parents=True)
    (store / 'ios-changelog-map.json').write_text(json.dumps({'ios': {'2.0.4': '5.123.9'}}), encoding='utf-8')
    (tmp_path / 'CHANGELOG.md').write_text(
        '### v5.123.8 «Старое»\n- не включать\n\n'
        '### v5.123.9 «Новое»\n- Удобнее искать лекции.\n\n'
        '### v5.124.0 «Другое»\n- тоже не включать\n', encoding='utf-8')
    source, draft = asc_listing.draft_for('2.0.4', tmp_path)
    assert '5.123.9' in source and '2.0.4' in source
    assert draft == '- Удобнее искать лекции.'
    assert 'не привязано' in asc_listing.draft_for('2.0.5', tmp_path)[0]


def test_ambiguous_mapped_section_fails_closed(tmp_path):
    import json

    store = tmp_path / 'docs' / 'store'
    store.mkdir(parents=True)
    (store / 'ios-changelog-map.json').write_text(json.dumps({'ios': {'2.0.4': '5.123.9'}}), encoding='utf-8')
    (tmp_path / 'CHANGELOG.md').write_text('### v5.123.9 A\nтекст\n### v5.123.9 B\nтекст\n', encoding='utf-8')
    with pytest.raises(ValueError, match='ровно одна'):
        asc_listing.draft_for('2.0.4', tmp_path)


def test_summary_escapes_untrusted_changelog_and_never_logs_it(monkeypatch, tmp_path, capsys):
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setattr(asc_listing, 'resolve_notes', lambda *args: None)
    unsafe = '::error::not-a-command\n</pre><script>bad</script>\n[ссылка](https://example.test/)'
    monkeypatch.setattr(asc_listing, 'draft_for', lambda version: ('CHANGELOG.md: v5.1.1', unsafe))
    apple = Mock(side_effect=AssertionError('no Apple calls'))
    monkeypatch.setattr(asc_listing, 'Asc', apple)
    assert asc_listing.main(['--version', '2.0.4']) == 2
    captured = capsys.readouterr()
    assert '::error::not-a-command' not in captured.out + captured.err
    rendered = summary.read_text(encoding='utf-8')
    assert '&lt;/pre&gt;&lt;script&gt;' in rendered
    assert '<script>' not in rendered
    assert '<pre>' in rendered and '</pre>' in rendered
    assert '[ссылка](https://example.test/)' in rendered
    apple.assert_not_called()


def test_local_draft_output_is_explicit_and_never_logged(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    monkeypatch.setattr(asc_listing, 'resolve_notes', lambda *args: None)
    monkeypatch.setattr(asc_listing, 'draft_for', lambda version: ('next', 'черновик\n::warning::текст'))
    dest = tmp_path / 'draft.txt'
    assert asc_listing.main(['--version', '2.0.4', '--draft-output', str(dest)]) == 2
    assert '::warning::' in dest.read_text(encoding='utf-8')
    assert '::warning::' not in capsys.readouterr().out


def test_log_values_cannot_inject_workflow_command():
    assert '\n' not in asc_listing.safe_line('имя\n::error::ложь')
    assert '\r' not in asc_listing.safe_line('имя\r::error::ложь')


def test_automatic_source_outside_repository_is_rejected(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    external = tmp_path / 'outside.md'
    external.write_text('private', encoding='utf-8')
    with pytest.raises(ValueError, match='вне репозитория'):
        asc_listing.repo_text(external, root)


def test_draft_output_never_overwrites_existing_file(monkeypatch, tmp_path):
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    monkeypatch.setattr(asc_listing, 'resolve_notes', lambda *args: None)
    monkeypatch.setattr(asc_listing, 'draft_for', lambda version: ('next', 'черновик'))
    dest = tmp_path / 'draft.txt'
    dest.write_text('сохранить', encoding='utf-8')
    assert asc_listing.main(['--version', '2.0.4', '--draft-output', str(dest)]) == 2
    assert dest.read_text(encoding='utf-8') == 'сохранить'

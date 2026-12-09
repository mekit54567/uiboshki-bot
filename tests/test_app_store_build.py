"""Сборки для магазинов (docs/store/): подпись iPhone для App Store только в
CI и только с секретами, «Вход через Apple» — только в магазинной сборке,
Android — APK и AAB с номером сборки из запуска."""
import json
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tools import ios_store_signing as sign

ROOT = Path(__file__).resolve().parent.parent
IOS = ROOT / "app" / "ios"
PBXPROJ = IOS / "Runner.xcodeproj" / "project.pbxproj"
WF = ROOT / ".github" / "workflows" / "app-build.yml"


def _ent(name):
    return plistlib.loads((IOS / "Runner" / name).read_bytes())


def test_apple_signin_only_in_store_entitlements():
    """AltStore с правами applesignin и aps-environment не ставит — они только в RunnerStore."""
    alt, store = _ent("Runner.entitlements"), _ent("RunnerStore.entitlements")
    assert "com.apple.developer.applesignin" not in alt
    assert store["com.apple.developer.applesignin"] == ["Default"]
    assert store["aps-environment"] == "production" and "aps-environment" not in alt
    # всё остальное (App Group для виджета) — как в обычной сборке
    only_store = {"com.apple.developer.applesignin", "aps-environment"}
    assert {k: v for k, v in store.items() if k not in only_store} == alt


def test_patch_signs_app_and_extensions_with_own_profiles():
    out = sign.patch(PBXPROJ.read_text(encoding="utf-8"), "ABCDE12345", "Kap App", "Kap Widget", "Kap Notify")
    blocks = [b for _, b, _ in sign._BLOCK.findall(out)]
    app = [b for b in blocks if f"PRODUCT_BUNDLE_IDENTIFIER = {sign.APP_ID};" in b]
    widget = [b for b in blocks if f"PRODUCT_BUNDLE_IDENTIFIER = {sign.WIDGET_ID};" in b]
    notify = [b for b in blocks if f"PRODUCT_BUNDLE_IDENTIFIER = {sign.NOTIFY_ID};" in b]
    assert len(app) == 3 and len(widget) == 3 and len(notify) == 3  # Debug, Release, Profile
    for b in app:
        assert 'PROVISIONING_PROFILE_SPECIFIER = "Kap App";' in b
        assert "CODE_SIGN_ENTITLEMENTS = Runner/RunnerStore.entitlements;" in b
    for b in widget:
        assert 'PROVISIONING_PROFILE_SPECIFIER = "Kap Widget";' in b
        assert "CODE_SIGN_ENTITLEMENTS = KapibaraWidget/KapibaraWidget.entitlements;" in b
        assert b.count("CODE_SIGN_STYLE") == 1           # заменён, не продублирован
    for b in notify:
        assert 'PROVISIONING_PROFILE_SPECIFIER = "Kap Notify";' in b
        assert "CODE_SIGN_ENTITLEMENTS = KapibaraNotify/KapibaraNotify.entitlements;" in b
    for b in app + widget + notify:
        assert "CODE_SIGN_STYLE = Manual;" in b and "DEVELOPMENT_TEAM = ABCDE12345;" in b
        assert '"CODE_SIGN_IDENTITY[sdk=iphoneos*]" = "Apple Distribution";' in b
    assert '"1,2"' not in out                            # только iPhone
    assert "PRODUCT_BUNDLE_IDENTIFIER = ru.uiboshki.app.RunnerTests;" in out


def test_patch_rejects_bad_team():
    with pytest.raises(ValueError):
        sign.patch(PBXPROJ.read_text(encoding="utf-8"), "abc", "a", "b", "c")


def test_repo_project_stays_unsigned_for_altstore():
    """В git проект без команды и без applesignin — так его ставит AltStore."""
    text = PBXPROJ.read_text(encoding="utf-8")
    assert "RunnerStore.entitlements" not in text
    assert "DEVELOPMENT_TEAM" not in text


def test_workflow_builds_store_files():
    text = WF.read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    assert "flutter build appbundle" in text and "flutter build apk" in text
    assert "tools/ios_store_signing.py" in text and "flutter build ipa" in text
    names = [s.get("name", "") for s in wf["jobs"]["ios"]["steps"]]
    assert any("без подписи" in n for n in names)        # без секретов CI зелёный
    inputs = wf[True]["workflow_dispatch"]["inputs"]     # yaml: «on» → True
    assert set(inputs) >= {"version", "testflight"}


def test_notify_extension_is_built_and_embedded():
    """Расширение KapibaraNotify расшифровывает пуш на iPhone: цель в проекте,
    вложена в приложение и подписывается в обеих сборках."""
    text = PBXPROJ.read_text(encoding="utf-8")
    assert "NotificationService.swift in Sources */," in text
    assert "KapibaraNotify.appex in Embed Foundation Extensions */," in text
    assert text.count("PRODUCT_BUNDLE_IDENTIFIER = ru.uiboshki.app.KapibaraNotify;") == 3
    info = plistlib.loads((IOS / "KapibaraNotify" / "Info.plist").read_bytes())
    assert info["NSExtension"]["NSExtensionPointIdentifier"] == "com.apple.usernotifications.service"
    wf = WF.read_text(encoding="utf-8")
    assert "PlugIns/KapibaraNotify.appex" in wf and "IOS_PROFILE_NOTIFY" in wf


@pytest.mark.skipif(not shutil.which("jq"), reason="для проверки shell-шага нужен jq")
@pytest.mark.parametrize(("expected", "ready_commit", "ready_db", "api_status", "tree_matches", "success"), [
    ("508bc96" + "0" * 33, "508bc96", True, 401, True, True),
    ("508bc96" + "0" * 33, "038bb59", True, 401, True, False),
    ("508bc96" + "0" * 33, "508bc96", False, 401, True, False),
    ("508bc96" + "0" * 33, "508bc96", True, 503, True, False),
    ("508bc96", "508bc96", True, 401, True, False),
    ("508bc96" + "0" * 33, None, True, 401, True, False),
    ("508bc96" + "0" * 33, "508bc96", True, 401, False, False),
])
def test_testflight_requires_expected_deployment(tmp_path, monkeypatch, expected, ready_commit, ready_db,
                                                api_status, tree_matches, success):
    job = yaml.safe_load(WF.read_text(encoding="utf-8"))["jobs"]["ios"]
    assert job["env"]["EXPECTED_DEPLOY_SHA"] == "${{ inputs.expected_deploy_sha }}"
    guard, upload = [step for step in job["steps"] if "check_app_store_deploy.sh" in step.get("run", "")]
    assert guard["if"] == "inputs.testflight"
    assert upload["run"].index("check_app_store_deploy.sh") < upload["run"].index("xcrun altool")
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/bash
case " $* " in
  *"/ready "*) printf '%s' "$READY" ;;
  *"/api/v1/my-ai "*) printf '%s' '{"detail":"Not authenticated"}' >"$RUNNER_TEMP/my-ai.json"
                       printf '%s' "$API_STATUS" ;;
  *) exit 2 ;;
esac
""", encoding="utf-8")
    curl.chmod(0o700)
    git = tmp_path / "git"
    git.write_text("""#!/bin/bash
case "$1:$2:$3" in
  cat-file:-e:*) exit 0 ;;
  rev-parse:--verify:HEAD:app) echo "$LOCAL_TREE" ;;
  rev-parse:--verify:"$EXPECTED_DEPLOY_SHA:app") echo 'deployed-tree' ;;
  *) exit 2 ;;
esac
""", encoding='utf-8')
    git.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("READY", json.dumps({"ok": True, "db": ready_db, "commit": ready_commit}))
    monkeypatch.setenv("API_STATUS", str(api_status))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("EXPECTED_DEPLOY_SHA", expected)
    monkeypatch.setenv("LOCAL_TREE", "deployed-tree" if tree_matches else "different-tree")
    result = subprocess.run(["bash", ROOT / "tools/check_app_store_deploy.sh"], capture_output=True, text=True)
    assert (result.returncode == 0) == success, result.stdout + result.stderr


@pytest.mark.skipif(not shutil.which("jq"), reason="для проверки shell-шага нужен jq")
@pytest.mark.parametrize(("source", "sha_matches", "same_tree", "number", "upload", "success"), [
    ("", True, True, 123, "success", True),
    ("", False, True, 123, "success", False),
    ("", True, True, 124, "success", False),
    ("", True, True, 123, "skipped", False),
    ("b" * 40, True, True, 123, "success", True),
    ("b" * 40, False, True, 123, "success", False),
    ("b" * 40, True, False, 123, "success", False),
    ("unexpected", True, True, 123, "success", False),
])
def test_app_review_requires_matching_testflight_upload(tmp_path, monkeypatch, source, sha_matches,
                                                        same_tree, number, upload, success):
    sha = "a" * 40
    expected = source or sha
    run = {"path": ".github/workflows/app-build.yml", "event": "workflow_dispatch", "status": "completed",
           "conclusion": "success", "head_sha": expected if sha_matches else "c" * 40, "run_number": number}
    jobs = {"jobs": [{"name": "ios", "conclusion": "success",
                      "steps": [{"name": "Загрузка в TestFlight", "conclusion": upload}]}]}
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/bash
case "$2" in
  repos/example/kapibara/actions/runs/400) printf '%s' "$RUN" ;;
  repos/example/kapibara/actions/runs/400/jobs?filter=latest) printf '%s' "$JOBS" ;;
  *) exit 2 ;;
esac
""", encoding='utf-8')
    git = tmp_path / "git"
    git.write_text("""#!/bin/bash
case "$1:$2:$3" in
  cat-file:-e:*) exit 0 ;;
  cat-file:-t:build-tree) echo tree ;;
  rev-parse:--verify:"$BUILD_SOURCE_SHA:app") echo build-tree ;;
  rev-parse:--verify:"$GITHUB_SHA:app") echo "$LISTING_TREE" ;;
  *) exit 2 ;;
esac
""", encoding='utf-8')
    git.chmod(0o700)
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("RUN", json.dumps(run))
    monkeypatch.setenv("JOBS", json.dumps(jobs, ensure_ascii=False))
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/kapibara")
    monkeypatch.setenv("GITHUB_SHA", sha)
    monkeypatch.setenv("BUILD_RUN_ID", "400")
    monkeypatch.setenv("BUILD_NUMBER", "123")
    monkeypatch.setenv("BUILD_SOURCE_SHA", source)
    monkeypatch.setenv("LISTING_TREE", "build-tree" if same_tree else "different-tree")
    result = subprocess.run(["bash", ROOT / "tools/check_app_store_build.sh"], capture_output=True, text=True)
    assert (result.returncode == 0) == success, result.stdout + result.stderr

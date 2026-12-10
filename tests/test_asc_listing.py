"""tools/asc_listing.py: токен для App Store Connect и разбор аргументов без сети."""
import json
import sys
from pathlib import Path
from unittest.mock import Mock, call

import httpx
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


@pytest.mark.parametrize(("folder", "display_type"), [
    ("appstore-6.9", "APP_IPHONE_67"),
    ("appstore-6.3", "APP_IPHONE_61"),
])
def test_upload_uses_apple_display_type(monkeypatch, tmp_path, folder, display_type):
    for name in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setattr(asc_listing, "make_token", Mock(return_value="token"))
    monkeypatch.setattr(asc_listing, "find_app", Mock(return_value="app"))
    monkeypatch.setattr(asc_listing, "find_version", Mock(return_value={"id": "version"}))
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

    build = asc_listing.find_build(asc, "app-id", "2.0.1", "369")
    asc_listing.attach_build(asc, "version-id", build)

    asc.get.assert_called_once_with("/v1/builds", **{
        "filter[app]": "app-id", "filter[preReleaseVersion.platform]": "IOS",
        "filter[preReleaseVersion.version]": "2.0.1", "filter[version]": "369",
        "filter[processingState]": "VALID", "filter[expired]": "false", "filter[buildAudienceType]": "APP_STORE_ELIGIBLE",
    })
    asc.call.assert_called_with("PATCH", "/v1/appStoreVersions/version-id/relationships/build",
                                json={"data": {"type": "builds", "id": "processed-build"}})


@pytest.fixture
def args(monkeypatch, tmp_path):
    for name in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setattr(asc_listing, "make_token", Mock(return_value="fixture-token"))
    note = tmp_path / "note.md"
    note.write_text("Что нового", encoding="utf-8")
    return ["--version", "2.0.2", "--whats-new", str(note), "--screens", str(tmp_path), "--build-number", "370"]


@pytest.fixture
def mock_api(monkeypatch):
    """Fixture API returns only explicitly listed endpoints, never requests a network transport."""
    routes, requests = {}, []

    def handle(request):
        key = (request.method, request.url.path)
        requests.append((key, json.loads(request.content) if request.content else None))
        if key not in routes:
            pytest.fail(f"unexpected API request {key!r}")
        payload = routes[key]
        if callable(payload):
            payload = payload(request)
        if isinstance(payload, httpx.Response):
            return payload
        return httpx.Response(200, json=payload.pop(0) if isinstance(payload, list) else payload)

    def asc(token, dry):
        api = original(token, dry)
        api.http.close()
        api.http = httpx.Client(base_url=asc_listing.API, transport=httpx.MockTransport(handle))
        return api

    original = asc_listing.Asc
    monkeypatch.setattr(asc_listing, "Asc", asc)
    routes[("GET", "/v1/apps")] = {"data": [{"id": "app"}]}
    routes[("GET", "/v1/builds")] = {"data": [{"id": "build"}]}
    routes[("GET", "/v1/apps/app/appStoreVersions")] = {"data": []}
    routes[("GET", "/v1/apps/app/betaGroups")] = {"data": [
        {"id": "internal", "attributes": {"isInternalGroup": True}},
        {"id": "external", "attributes": {"isInternalGroup": False}},
    ]}
    return routes, requests


@pytest.mark.parametrize("flag", ["--submit-for-review", "--beta-group-id=internal"])
def test_distribution_requires_deployed_sha(args, mock_api, flag):
    _, requests = mock_api
    with pytest.raises(SystemExit) as exc:
        asc_listing.main(args + [flag])
    assert exc.value.code == 2
    assert not requests


@pytest.mark.parametrize(("ok", "db", "commit", "return_code"), [
    (True, True, "a" * 7, 0), (True, True, "a" * 40, 0), (False, True, "a" * 7, 1),
    (True, True, "b" * 7, 1), (True, False, "a" * 7, 1), (True, True, "a", 1),
])
def test_deploy_is_checked_before_apple(args, mock_api, monkeypatch, ok, db, commit, return_code):
    _, requests = mock_api
    ready = httpx.Response(200, json={"ok": ok, "db": db, "commit": commit},
                           request=httpx.Request("GET", asc_listing.READY_URL))
    monkeypatch.setattr(httpx, "get", Mock(return_value=ready))
    assert asc_listing.main(args + ["--beta-group-id=internal", "--dry-run", "--expected-deploy-sha", "a" * 40]) == return_code
    if return_code:
        assert not requests


@pytest.mark.parametrize(("group", "mode"), [("external", "MANUAL"), ("internal", "AFTER_APPROVAL")])
def test_group_and_manual_release_required_before_writes(args, mock_api, monkeypatch, group, mode):
    routes, requests = mock_api
    routes[("GET", "/v1/apps/app/appStoreVersions")] = {"data": [
        {"id": "version", "attributes": {"releaseType": mode, "appVersionState": "PREPARE_FOR_SUBMISSION"}},
    ]}
    monkeypatch.setattr(asc_listing, "require_deploy", Mock())
    assert asc_listing.main(args + ["--beta-group-id", group, "--submit-for-review",
                                    "--expected-deploy-sha", "a" * 40]) == 1
    assert requests and all(key[0] == "GET" for key, _ in requests)


def test_dry_distribution_plans_actions_without_writes(args, mock_api, capsys):
    routes, requests = mock_api
    routes[("GET", "/v1/apps/app/reviewSubmissions")] = {"data": []}
    previous_published(routes)
    assert asc_listing.main(args + ["--beta-group-id=auto", "--submit-for-review", "--dry-run"]) == 0
    assert all(key[0] == "GET" for key, _ in requests)
    assert "будет добавлена в TestFlight internal" in capsys.readouterr().out


def test_missing_processed_build_stops_before_writes(args, mock_api, monkeypatch):
    routes, requests = mock_api
    routes[("GET", "/v1/builds")] = {"data": []}
    monkeypatch.setattr(asc_listing, "require_deploy", Mock())
    assert asc_listing.main(args + ["--submit-for-review", "--expected-deploy-sha", "a" * 40]) == 1
    assert all(key[0] == "GET" for key, _ in requests)


def test_second_deploy_check_stops_distribution(args, mock_api, monkeypatch):
    routes, requests = mock_api
    routes[("GET", "/v1/apps/app/appStoreVersions")] = {"data": [
        {"id": "version", "attributes": {"releaseType": "MANUAL", "appVersionState": "PREPARE_FOR_SUBMISSION"}},
    ]}
    routes[("GET", "/v1/apps/app/reviewSubmissions")] = {"data": []}
    routes[("GET", "/v1/appStoreVersions/version/relationships/build")] = {"data": {"id": "build"}}
    routes[("GET", "/v1/appStoreVersions/version/appStoreReviewDetail")] = review_info()
    monkeypatch.setattr(asc_listing, "upload_listing", Mock())
    monkeypatch.setattr(asc_listing, "require_deploy", Mock(side_effect=[None, asc_listing.AscError("сервер сменился")]))
    assert asc_listing.main(args + ["--beta-group-id=internal", "--submit-for-review",
                                    "--expected-deploy-sha", "a" * 40]) == 1
    assert all(key[0] == "GET" for key, _ in requests)


def test_already_submitted_build_is_not_rewritten(args, mock_api, monkeypatch):
    routes, requests = mock_api
    routes[("GET", "/v1/apps/app/appStoreVersions")] = {"data": [
        {"id": "version", "attributes": {"releaseType": "MANUAL", "appVersionState": "WAITING_FOR_REVIEW"}},
    ]}
    routes[("GET", "/v1/appStoreVersions/version/relationships/build")] = {"data": {"id": "build"}}
    monkeypatch.setattr(asc_listing, "require_deploy", Mock())
    assert asc_listing.main(args + ["--submit-for-review", "--expected-deploy-sha", "a" * 40]) == 0
    assert all(key[0] == "GET" for key, _ in requests)


def test_review_targets_selected_build_group_and_version(args, mock_api, monkeypatch):
    routes, requests = mock_api
    item = {"id": "item", "relationships": {"appStoreVersion": {"data": {"id": "version"}}}}
    previous_published(routes)
    routes.update({
        ("GET", "/v1/apps/app/reviewSubmissions"): {"data": []},
        ("POST", "/v1/appStoreVersions"): {"data": {"id": "version"}},
        ("GET", "/v1/appStoreVersions/version/appStoreVersionLocalizations"): {"data": []},
        ("POST", "/v1/appStoreVersionLocalizations"): {"data": {"id": "ru"}},
        ("GET", "/v1/appStoreVersions/version/relationships/build"): {"data": {"id": "build"}},
        ("GET", "/v1/appStoreVersions/version/appStoreReviewDetail"): [{"data": None}, review_info(), review_info()],
        ("POST", "/v1/appStoreReviewDetails"): review_info(),
        ("GET", "/v1/betaGroups/internal/relationships/builds"): [{"data": []}, {"data": [{"id": "build"}]}],
        ("POST", "/v1/betaGroups/internal/relationships/builds"): {},
        ("GET", "/v1/builds/build/buildBetaDetail"): {"data": {
            "attributes": {"internalBuildState": "IN_BETA_TESTING"},
        }},
        ("GET", "/v1/appStoreVersions/version"): {"data": {"attributes": {"releaseType": "MANUAL"}}},
        ("POST", "/v1/reviewSubmissions"): {"data": {"id": "review"}},
        ("POST", "/v1/reviewSubmissionItems"): {"data": {"id": "item"}},
        ("GET", "/v1/reviewSubmissions/review/items"): {"data": [item]},
        ("PATCH", "/v1/reviewSubmissions/review"): {"data": {"attributes": {"state": "WAITING_FOR_REVIEW"}}},
    })
    gate = Mock()
    monkeypatch.setattr(asc_listing, "require_deploy", gate)
    assert asc_listing.main(args + ["--beta-group-id=internal", "--submit-for-review",
                                    "--expected-deploy-sha", "a" * 40]) == 0
    assert gate.call_args_list == [call("a" * 40), call("a" * 40)]
    mutations = {key: body for key, body in requests if key[0] != "GET"}
    assert mutations[("POST", "/v1/appStoreVersions")]["data"]["attributes"]["releaseType"] == "MANUAL"
    assert mutations[("POST", "/v1/appStoreReviewDetails")]["data"]["relationships"]["appStoreVersion"] == {
        "data": {"type": "appStoreVersions", "id": "version"},
    }
    assert mutations[("POST", "/v1/betaGroups/internal/relationships/builds")]["data"] == [
        {"type": "builds", "id": "build"},
    ]
    assert mutations[("POST", "/v1/reviewSubmissionItems")]["data"]["relationships"]["appStoreVersion"]["data"] == {
        "type": "appStoreVersions", "id": "version",
    }
    assert requests[-1] == (("PATCH", "/v1/reviewSubmissions/review"), {"data": {
        "type": "reviewSubmissions", "id": "review", "attributes": {"submitted": True},
    }})


def test_review_draft_refuses_other_items():
    asc = Mock()
    asc.call.side_effect = [{"data": [{"id": "review"}]}, {"data": [
        {"relationships": {"appStoreVersion": {"data": {"id": "version"}}}}, {"id": "other-item"},
    ]}]
    with pytest.raises(asc_listing.AscError, match="другие материалы"):
        asc_listing.review_draft(asc, "app", "version")
    assert all(invocation.args[0] == "GET" for invocation in asc.call.call_args_list)


def test_unconfirmed_beta_link_reports_partial_progress():
    asc = Mock()
    asc.call.side_effect = [{"data": []}, {}, {"data": []}]
    with pytest.raises(asc_listing.AscError, match="пока не подтвердил"):
        asc_listing.add_to_beta_group(asc, {"id": "group", "attributes": {}}, "build")
    assert [c.args[0] for c in asc.call.call_args_list] == ["GET", "POST", "GET"]


def test_truncated_beta_list_fails_closed():
    asc = Mock()
    asc.call.return_value = {"data": [], "links": {"next": "/v1/betaGroups/group/relationships/builds?cursor=2"}}
    with pytest.raises(asc_listing.AscError, match="неполный список"):
        asc_listing.add_to_beta_group(asc, {"id": "group", "attributes": {}}, "build")
    assert [c.args[0] for c in asc.call.call_args_list] == ["GET"]


def test_membership_is_not_enough_for_installable_beta():
    asc = Mock()
    asc.call.side_effect = [{"data": [{"id": "build"}]}, {"data": {
        "attributes": {"internalBuildState": "MISSING_EXPORT_COMPLIANCE"},
    }}]
    with pytest.raises(asc_listing.AscError, match="готовность к установке"):
        asc_listing.add_to_beta_group(asc, {"id": "group", "attributes": {}}, "build")
    assert [c.args[0] for c in asc.call.call_args_list] == ["GET", "GET"]


def test_unclear_review_result_is_read_once_and_never_resubmitted():
    asc = Mock()
    version_id, build_id, review_id = "version", "build", "review"
    asc.call.side_effect = [
        {"data": {"attributes": {"releaseType": "MANUAL"}}}, {"data": {"id": build_id}},
        review_info(), {"data": [{"relationships": {"appStoreVersion": {"data": {"id": version_id}}}}]},
        {}, {"data": {"attributes": {"state": "READY_FOR_REVIEW"}}},
    ]
    with pytest.raises(asc_listing.AscError, match="не подтвердил подачу"):
        asc_listing.submit_review(asc, "app", version_id, build_id, review_id, True)
    path = f"/v1/reviewSubmissions/{review_id}"
    assert [c.args for c in asc.call.call_args_list[-2:]] == [("PATCH", path), ("GET", path)]


def review_info(**attrs):
    return {"data": {"id": "detail", "attributes": {
        "contactFirstName": "Test", "contactLastName": "Operator", "contactEmail": "test@example.invalid",
        "contactPhone": "+15550100101", "demoAccountRequired": True, "demoAccountName": "fixture-demo",
        "demoAccountPassword": "fixture-password", "notes": "Fixture app review steps", **attrs,
    }}}


def previous_published(routes):
    def versions(request):
        if request.url.params.get("filter[versionString]"):
            return {"data": []}
        return {"data": [
            {"id": "other-platform", "attributes": {"appVersionState": "READY_FOR_DISTRIBUTION", "platform": "MAC_OS",
                                                     "versionString": "2.0.1"}},
            {"id": "expired", "attributes": {"appVersionState": "REPLACED_WITH_NEW_VERSION", "platform": "IOS",
                                             "versionString": "2.0.1"}},
            {"id": "previous", "attributes": {"appVersionState": "READY_FOR_DISTRIBUTION", "platform": "IOS",
                                              "versionString": "2.0.1"}},
        ]}

    routes[("GET", "/v1/apps/app/appStoreVersions")] = versions
    routes[("GET", "/v1/appStoreVersions/previous/appStoreReviewDetail")] = review_info()


def test_incomplete_review_details_block_before_mutations(args, mock_api, monkeypatch, capsys):
    routes, requests = mock_api
    routes[("GET", "/v1/apps/app/appStoreVersions")] = {"data": [
        {"id": "version", "attributes": {"releaseType": "MANUAL", "appVersionState": "PREPARE_FOR_SUBMISSION"}},
    ]}
    routes[("GET", "/v1/apps/app/reviewSubmissions")] = {"data": []}
    routes[("GET", "/v1/appStoreVersions/version/appStoreReviewDetail")] = review_info(demoAccountPassword="••••••")
    monkeypatch.setattr(asc_listing, "require_deploy", Mock())
    assert asc_listing.main(args + ["--submit-for-review", "--expected-deploy-sha", "a" * 40]) == 1
    assert all(key[0] == "GET" for key, _ in requests)
    error = capsys.readouterr().err
    assert "demoAccountPassword" in error
    assert "••••••" not in error
    assert "test@example.invalid" not in error


def test_metadata_inherited_by_apple_is_never_overwritten():
    asc = Mock(dry=False)
    asc.call.return_value = review_info(demoAccountPassword="new-review-code")
    asc_listing.fill_review_details(asc, "version", review_info()["data"]["attributes"])
    asc.call.assert_called_once_with("GET", "/v1/appStoreVersions/version/appStoreReviewDetail", missing_ok=True)


def test_existing_empty_review_details_are_patched_and_read_back():
    asc = Mock(dry=False)
    values = review_info()["data"]["attributes"]
    asc.call.side_effect = [{"data": {"id": "empty", "attributes": {"demoAccountRequired": False}}}, {}, review_info()]
    asc_listing.fill_review_details(asc, "version", values)
    assert asc.call.call_args_list[1] == call("PATCH", "/v1/appStoreReviewDetails/empty", json={"data": {
        "type": "appStoreReviewDetails", "id": "empty", "attributes": values,
    }})


def test_missing_donor_details_stop_before_creating_version(args, mock_api, monkeypatch):
    routes, requests = mock_api
    previous_published(routes)
    routes[("GET", "/v1/apps/app/reviewSubmissions")] = {"data": []}
    routes[("GET", "/v1/appStoreVersions/previous/appStoreReviewDetail")] = httpx.Response(404)
    monkeypatch.setattr(asc_listing, "require_deploy", Mock())
    assert asc_listing.main(args + ["--submit-for-review", "--expected-deploy-sha", "a" * 40]) == 1
    assert all(key[0] == "GET" for key, _ in requests)


def test_review_api_error_never_logs_credentials(args, mock_api, monkeypatch, capsys):
    routes, _ = mock_api
    previous_published(routes)
    routes[("GET", "/v1/apps/app/reviewSubmissions")] = {"data": []}
    routes[("GET", "/v1/appStoreVersions/previous/appStoreReviewDetail")] = httpx.Response(
        403, json={"errors": [{"detail": "fixture-password and test@example.invalid"}]}
    )
    monkeypatch.setattr(asc_listing, "require_deploy", Mock())
    assert asc_listing.main(args + ["--submit-for-review", "--expected-deploy-sha", "a" * 40]) == 1
    error = capsys.readouterr().err
    assert "403" in error
    assert "fixture-password" not in error
    assert "test@example.invalid" not in error


def test_auto_group_prefers_unique_automatic_group_and_honors_explicit_choice():
    asc = Mock()
    manual = {"id": "internal", "attributes": {"isInternalGroup": True}}
    auto = {"id": "all-internal", "attributes": {"isInternalGroup": True, "hasAccessToAllBuilds": True}}
    external = {"id": "public", "attributes": {"isInternalGroup": False, "hasAccessToAllBuilds": True}}
    asc.call.return_value = {"data": [manual, external, auto]}
    assert asc_listing.internal_group(asc, "app", "auto") == auto
    assert asc_listing.internal_group(asc, "app", "internal") == manual
    asc.call.return_value = {"data": [manual, {"id": "other", "attributes": manual["attributes"]}]}
    with pytest.raises(asc_listing.AscError, match="не определяется однозначно"):
        asc_listing.internal_group(asc, "app", "auto")


@pytest.fixture
def replacement(args, mock_api, monkeypatch):
    routes, requests = mock_api
    version_path = "/v1/appStoreVersions/version"
    attached_path = version_path + "/relationships/build"
    review_path = "/v1/apps/app/reviewSubmissions"
    version = {"id": "version", "attributes": {"releaseType": "MANUAL", "appVersionState": "WAITING_FOR_REVIEW"}}
    previous = {"id": "old-review", "attributes": {"platform": "IOS", "state": "WAITING_FOR_REVIEW"}}
    link = {"id": "old-build", "type": "builds"}
    single_item = {"id": "one", "relationships": {"appStoreVersion": {"data": {"id": "version"}}}}
    groups = {"data": [{"id": "automatic", "attributes": {"isInternalGroup": True, "hasAccessToAllBuilds": True}}]}
    metadata = {"data": [{"id": "ru", "attributes": {"locale": "ru", "whatsNew": "Прежний текст"}}]}

    def list_builds(request):
        assert request.url.params["filter[app]"] == "app"
        assert request.url.params["filter[preReleaseVersion.version]"] == "2.0.2"
        assert request.url.params["filter[processingState]"] == "VALID"
        assert request.url.params["filter[buildAudienceType]"] == "APP_STORE_ELIGIBLE"
        versions = {"421": "old-build", "422": "build"}
        return {"data": [{"id": versions[request.url.params["filter[version]"]]}]}

    def list_reviews(request):
        query = request.url.params["filter[state]"]
        assert request.url.params["filter[platform]"] == "IOS"
        return {"data": [previous] if previous["attributes"]["state"] in query.split(",") else []}

    def cancel(request):
        assert json.loads(request.content) == {"data": {
            "type": "reviewSubmissions", "id": "old-review", "attributes": {"canceled": True},
        }}
        version["attributes"]["appVersionState"] = "DEVELOPER_REJECTED"
        previous["attributes"]["state"] = "COMPLETE"
        return {"data": {"attributes": {"state": "CANCELING"}}}

    def attach(request):
        assert version["attributes"]["appVersionState"] == "DEVELOPER_REJECTED"
        link.update(json.loads(request.content)["data"])
        return httpx.Response(204)

    def submit(request):
        assert json.loads(request.content)["data"]["attributes"] == {"submitted": True}
        assert link["id"] == "build"
        version["attributes"]["appVersionState"] = "WAITING_FOR_REVIEW"
        return {"data": {"attributes": {"state": "WAITING_FOR_REVIEW"}}}

    routes.update({
        ("GET", "/v1/builds"): list_builds,
        ("GET", "/v1/apps/app/appStoreVersions"): {"data": [version]},
        ("GET", version_path): {"data": version},
        ("GET", attached_path): {"data": link},
        ("GET", version_path + "/appStoreReviewDetail"): review_info(),
        ("GET", version_path + "/appStoreVersionLocalizations"): metadata,
        ("GET", "/v1/apps/app/betaGroups"): groups,
        ("GET", "/v1/builds/build/buildBetaDetail"): {"data": {"attributes": {"internalBuildState": "READY_FOR_BETA_TESTING"}}},
        ("GET", review_path): list_reviews,
        ("GET", "/v1/reviewSubmissions/old-review/items"): {"data": [single_item]},
        ("GET", "/v1/reviewSubmissions/new-review/items"): {"data": [single_item]},
        ("PATCH", "/v1/reviewSubmissions/old-review"): cancel,
        ("PATCH", attached_path): attach,
        ("PATCH", "/v1/appStoreVersionLocalizations/ru"): {},
        ("POST", "/v1/reviewSubmissions"): {"data": {"id": "new-review"}},
        ("POST", "/v1/reviewSubmissionItems"): {"data": {"id": "one"}},
        ("PATCH", "/v1/reviewSubmissions/new-review"): submit,
    })
    monkeypatch.setattr(asc_listing, "require_deploy", Mock())
    monkeypatch.setattr(asc_listing, "screenshot_sets", Mock(side_effect=AssertionError("replacement changes screenshots")))
    options = args[:-1] + ["422", "--replace-build-number", "421", "--submit-for-review", "--expected-deploy-sha", "a" * 40]
    return options, routes, requests, version["attributes"], previous["attributes"], link


def test_replacement_dry_run_reads_eligible_build_and_single_review_without_writes(replacement, capsys):
    options, _, requests, *_ = replacement
    assert asc_listing.main(options + ["--dry-run"]) == 0
    assert all(key[0] == "GET" for key, _ in requests)
    assert ("GET", "/v1/reviewSubmissions/old-review/items") in [key for key, _ in requests]
    assert "проверена заявка old-review" in capsys.readouterr().out


@pytest.mark.parametrize(("initial", "review_state"), [
    ("WAITING_FOR_REVIEW", "WAITING_FOR_REVIEW"),
    ("IN_REVIEW", "IN_REVIEW"),
    ("PENDING_DEVELOPER_RELEASE", "COMPLETE"),
])
def test_replacement_cancels_then_resubmits_manual_version(replacement, initial, review_state):
    options, _, requests, version_attrs, review_attrs, _ = replacement
    version_attrs["appVersionState"] = initial
    review_attrs["state"] = review_state
    assert asc_listing.main(options) == 0
    writes = [key for key, _ in requests if key[0] != "GET"]
    assert writes == [
        ("PATCH", "/v1/reviewSubmissions/old-review"),
        ("PATCH", "/v1/appStoreVersions/version/relationships/build"),
        ("PATCH", "/v1/appStoreVersionLocalizations/ru"),
        ("POST", "/v1/reviewSubmissions"),
        ("POST", "/v1/reviewSubmissionItems"),
        ("PATCH", "/v1/reviewSubmissions/new-review"),
    ]
    assert version_attrs["releaseType"] == "MANUAL"


@pytest.mark.parametrize(("attached", "app_state", "attach_calls", "new_review_calls"), [
    ("old-build", "DEVELOPER_REJECTED", 1, 1),
    ("build", "DEVELOPER_REJECTED", 0, 1),
    ("build", "WAITING_FOR_REVIEW", 0, 0),
])
def test_replacement_resumes_without_repeating_cancel_or_build_attachment(replacement, attached, app_state,
                                                                          attach_calls, new_review_calls):
    options, _, requests, version_attrs, _, link = replacement
    version_attrs["appVersionState"] = app_state
    link["id"] = attached
    assert asc_listing.main(options) == 0
    writes = [key for key, _ in requests if key[0] != "GET"]
    assert ("PATCH", "/v1/reviewSubmissions/old-review") not in writes
    assert writes.count(("PATCH", "/v1/appStoreVersions/version/relationships/build")) == attach_calls
    assert writes.count(("POST", "/v1/reviewSubmissions")) == new_review_calls


@pytest.mark.parametrize("problem", ["release-mode", "other-build", "other-review-item", "pagination", "demo", "beta", "published"])
def test_replacement_preflight_blocks_cancel_on_ambiguous_or_incomplete_state(replacement, problem):
    options, routes, requests, attrs, _, link = replacement
    items = routes[("GET", "/v1/reviewSubmissions/old-review/items")]
    if problem == "release-mode":
        attrs["releaseType"] = "AFTER_APPROVAL"
    elif problem == "published":
        attrs["appVersionState"] = "READY_FOR_DISTRIBUTION"
    elif problem == "other-build":
        link["id"] = "unexpected-build"
    elif problem == "other-review-item":
        items["data"].append({"id": "second"})
    elif problem == "pagination":
        items["links"] = {"next": "/v1/reviewSubmissions/old-review/items?cursor=2"}
    elif problem == "demo":
        routes[("GET", "/v1/appStoreVersions/version/appStoreReviewDetail")] = review_info(demoAccountPassword="")
    else:
        routes[("GET", "/v1/builds/build/buildBetaDetail")] = {"data": {
            "attributes": {"internalBuildState": "MISSING_EXPORT_COMPLIANCE"},
        }}
    assert asc_listing.main(options) == 1
    assert all(key[0] == "GET" for key, _ in requests)


def test_replacement_waits_for_existing_cancellation_without_repeating_it(replacement):
    options, routes, requests, version_attrs, review_attrs, _ = replacement
    review_attrs["state"] = "CANCELING"
    previous = routes[("GET", "/v1/appStoreVersions/version")]

    def editable_after_guard(_):
        if [key for key, _ in requests].count(("GET", "/v1/appStoreVersions/version")) > 1:
            version_attrs["appVersionState"] = "DEVELOPER_REJECTED"
        return previous

    routes[("GET", "/v1/appStoreVersions/version")] = editable_after_guard
    assert asc_listing.main(options) == 0
    assert ("PATCH", "/v1/reviewSubmissions/old-review") not in [key for key, _ in requests]


def test_replacement_does_not_cancel_when_review_item_changes_during_preflight(replacement):
    options, routes, requests, *_ = replacement
    path = ("GET", "/v1/reviewSubmissions/old-review/items")
    original = routes[path]
    routes[path] = [original, {"data": [*original["data"], {"id": "added"}]}]
    assert asc_listing.main(options) == 1
    assert all(key[0] == "GET" for key, _ in requests)


LEGACY_LOOKUP = ("GET", "/v1/appStoreVersions/version/appStoreVersionSubmission")
LEGACY_LINK = ("GET", "/v1/appStoreVersions/version/relationships/appStoreVersionSubmission")
LEGACY_REMOVE = ("DELETE", "/v1/appStoreVersionSubmissions/legacy-id")


@pytest.fixture
def legacy_replacement(replacement):
    options, routes, requests, version, review, link = replacement
    version["appVersionState"] = "PENDING_DEVELOPER_RELEASE"
    review["state"] = "COMPLETE"
    items = routes[("GET", "/v1/reviewSubmissions/old-review/items")]["data"]
    items[0]["attributes"] = {"state": "APPROVED"}
    legacy = {"data": {
        "type": "appStoreVersionSubmissions", "id": "legacy-id",
    }}

    def remove(_):
        version["appVersionState"] = "DEVELOPER_REJECTED"
        return httpx.Response(204)

    routes[LEGACY_LOOKUP] = legacy
    routes[LEGACY_LINK] = {"data": dict(legacy["data"])}
    routes[LEGACY_REMOVE] = remove
    return options + ["--legacy-version-submission-id", "legacy-id"], routes, requests, version, link, legacy


def test_legacy_replacement_dry_run_checks_relation_without_writing(legacy_replacement, capsys):
    options, _, requests, *_ = legacy_replacement
    assert asc_listing.main(options + ["--dry-run"]) == 0
    assert all(key[0] == "GET" for key, _ in requests)
    assert "будет снята заявка версии legacy-id" in capsys.readouterr().out


def test_legacy_replacement_removes_only_exact_relation_and_resubmits(legacy_replacement):
    options, _, requests, version, link, _ = legacy_replacement
    assert asc_listing.main(options) == 0
    writes = [key for key, _ in requests if key[0] != "GET"]
    assert writes[0] == LEGACY_REMOVE
    assert ("PATCH", "/v1/reviewSubmissions/old-review") not in writes
    assert writes[-1] == ("PATCH", "/v1/reviewSubmissions/new-review")
    assert [key for key, _ in requests].count(LEGACY_LOOKUP) == 2
    assert [key for key, _ in requests].count(LEGACY_LINK) == 2
    assert version["releaseType"] == "MANUAL"
    assert link["id"] == "build"


@pytest.mark.parametrize("problem", ["missing", "wrong-link", "wrong-id", "changed-id", "changed-deploy"])
def test_legacy_replacement_stops_when_identity_or_deploy_is_unconfirmed(legacy_replacement, problem):
    options, routes, requests, *_, legacy = legacy_replacement
    if problem == "missing":
        routes[LEGACY_LOOKUP] = httpx.Response(404)
    elif problem == "wrong-link":
        routes[LEGACY_LINK]["data"]["id"] = "other-submission"
    elif problem == "wrong-id":
        legacy["data"]["id"] = "other-submission"
        routes[LEGACY_LINK]["data"]["id"] = "other-submission"
    elif problem == "changed-id":
        routes[LEGACY_LOOKUP] = [legacy, {"data": {**legacy["data"], "id": "other-submission"}}]
    else:
        asc_listing.require_deploy.side_effect = [None, None, asc_listing.AscError("сервер обновился")]
    assert asc_listing.main(options) == 1
    assert all(key[0] == "GET" for key, _ in requests)


def test_legacy_replacement_does_not_try_another_write_after_apple_rejection(legacy_replacement, capsys):
    options, routes, requests, *_ = legacy_replacement
    routes[LEGACY_REMOVE] = httpx.Response(404, text="fixture review contents")
    assert asc_listing.main(options) == 1
    assert [key for key, _ in requests if key[0] != "GET"] == [LEGACY_REMOVE]
    assert "fixture review contents" not in capsys.readouterr().err

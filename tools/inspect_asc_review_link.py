"""Read sanitized App Store review linkage for the exact 2.0.2 version."""

import json
import os
import re
import sys

import httpx

from asc_listing import API, make_token

BUNDLE = "ru.uiboshki.app"
VERSION = "2.0.2"


def state(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Z_]{1,60}", value) else None


def check(client, path, **params):
    try:
        reply = client.get(path, params=params)
    except httpx.HTTPError:
        return 0, {}
    return reply.status_code, reply.json() if reply.status_code == 200 and reply.content else {}


def linked_id(row, relation):
    return (((row.get("relationships") or {}).get(relation) or {}).get("data") or {}).get("id")


def legacy_id(payload):
    data = payload.get("data") or {}
    value = data.get("id") if data.get("type") == "appStoreVersionSubmissions" else None
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", value, re.I):
        return value
    return None


def inspect(client):
    code, response = check(client, "/v1/apps", **{"filter[bundleId]": BUNDLE, "fields[apps]": "bundleId"})
    apps = response.get("data", [])
    if len(apps) != 1 or apps[0]["attributes"]["bundleId"] != BUNDLE:
        print(json.dumps({"appLookup": code, "matches": len(apps)}))
        return 1
    app_id = apps[0]["id"]
    version_path = f"/v1/apps/{app_id}/appStoreVersions"
    version_filters = {"filter[platform]": "IOS", "filter[versionString]": VERSION}
    code, response = check(client, version_path, **version_filters)
    versions = response.get("data", [])
    if len(versions) != 1 or versions[0]["attributes"].get("versionString") != VERSION:
        print(json.dumps({"versionLookup": code, "matches": len(versions)}))
        return 1
    version = versions[0]
    attrs = version["attributes"]
    version_id = version["id"]
    base = f"/v1/appStoreVersions/{version_id}"
    code, build = check(client, f"{base}/build", **{"fields[builds]": "version"})
    if code != 200:
        _, relation = check(client, f"{base}/relationships/build")
        if build_id := (relation.get("data") or {}).get("id"):
            code, build = check(client, f"/v1/builds/{build_id}", **{"fields[builds]": "version"})
    number = ((build.get("data") or {}).get("attributes") or {}).get("version")
    print(json.dumps({
        "version": VERSION,
        "state": state(attrs.get("appVersionState") or attrs.get("appStoreState")),
        "releaseType": state(attrs.get("releaseType")),
        "attachedBuild": number if isinstance(number, str) and re.fullmatch(r"[0-9]{1,12}", number) else None,
        "buildHTTP": code,
    }))
    for suffix in ("appStoreVersionSubmission", "relationships/appStoreVersionSubmission"):
        code, result = check(client, f"{base}/{suffix}")
        info = {"legacyEndpoint": suffix, "http": code}
        if value := legacy_id(result):
            info["id"] = value
        print(json.dumps(info))
    code, result = check(client, f"/v1/apps/{app_id}/reviewSubmissions", limit=50, include="appStoreVersionForReview", **{
        "filter[platform]": "IOS",
        "filter[state]": "WAITING_FOR_REVIEW,IN_REVIEW,CANCELING,COMPLETE,READY_FOR_REVIEW",
    })
    print(json.dumps({"reviewListHTTP": code, "moreReviewRows": bool(result.get("links", {}).get("next"))}))
    for review in result.get("data", []):
        if linked_id(review, "appStoreVersionForReview") != version_id:
            continue
        code, items = check(client, f"/v1/reviewSubmissions/{review['id']}/items", limit=25, include="appStoreVersion")
        print(json.dumps({
            "reviewState": state(review["attributes"].get("state")),
            "itemsHTTP": code,
            "items": [
                {"appVersionMatches": linked_id(item, "appStoreVersion") == version_id,
                 "state": state(item["attributes"].get("state"))}
                for item in items.get("data", [])
            ],
        }))
    return 0


if __name__ == "__main__":
    keys = [os.environ.get(name) for name in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8")]
    if not all(keys):
        sys.exit("Missing App Store Connect credentials")
    with httpx.Client(base_url=API, timeout=20, headers={"Authorization": f"Bearer {make_token(*keys)}"}) as client:
        sys.exit(inspect(client))

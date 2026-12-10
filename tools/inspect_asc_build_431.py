"""Read and print only build status fields for the iOS 2.0.2 (431) upload."""

import json
import os
import re
import sys

import httpx

from asc_listing import API, make_token

BUNDLE = "ru.uiboshki.app"
VERSION = "2.0.2"
NUMBER = "431"


def state(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Z_]{1,60}", value):
        return value
    return None


def get(client, route, **params):
    try:
        response = client.get(route, params=params)
    except httpx.HTTPError:
        print(json.dumps({"endpoint": route.split("/")[-1], "error": "transport"}))
        return {}
    if response.status_code != 200:
        print(json.dumps({"endpoint": route.split("/")[-1], "http": response.status_code}))
        return {}
    return response.json()


def inspect(client):
    apps = get(client, "/v1/apps", **{"filter[bundleId]": BUNDLE, "fields[apps]": "bundleId"}).get("data", [])
    if len(apps) != 1 or apps[0]["attributes"]["bundleId"] != BUNDLE:
        print(json.dumps({"matchingApps": len(apps)}))
        return 1
    app_id = apps[0]["id"]
    builds = get(client, "/v1/builds", include="preReleaseVersion", **{
        "filter[app]": app_id,
        "filter[preReleaseVersion.platform]": "IOS",
        "filter[version]": NUMBER,
        "fields[builds]": "version,processingState,buildAudienceType,expired,usesNonExemptEncryption,preReleaseVersion",
        "fields[preReleaseVersions]": "version,platform",
    })
    if builds:
        print(json.dumps({"recordsForNumber": len(builds.get("data", []))}))
    trains = {row["id"]: row["attributes"] for row in builds.get("included", [])}
    for build in builds.get("data", []):
        attrs = build["attributes"]
        train_id = build.get("relationships", {}).get("preReleaseVersion", {}).get("data", {}).get("id")
        train = trains.get(train_id, {})
        beta = get(client, f"/v1/builds/{build['id']}/buildBetaDetail").get("data") or {}
        print(json.dumps({
            "build": NUMBER,
            "expectedVersion": train.get("version") == VERSION,
            "processing": state(attrs.get("processingState")),
            "audience": state(attrs.get("buildAudienceType")),
            "expired": attrs.get("expired"),
            "nonExemptEncryption": attrs.get("usesNonExemptEncryption"),
            "internalBeta": state(beta.get("attributes", {}).get("internalBuildState")),
        }))
    uploads = get(client, f"/v1/apps/{app_id}/buildUploads", limit=50, **{
        "fields[buildUploads]": "cfBundleShortVersionString,cfBundleVersion,state,platform",
    })
    matches = [row["attributes"] for row in uploads.get("data", [])
               if row["attributes"].get("cfBundleVersion") == NUMBER and row["attributes"].get("platform") == "IOS"]
    if uploads:
        print(json.dumps({"recentUploadsForNumber": len(matches), "moreRecords": bool(uploads.get("links", {}).get("next"))}))
    for upload in matches:
        payload = upload.get("state")
        print(json.dumps({
            "upload": NUMBER,
            "expectedVersion": upload.get("cfBundleShortVersionString") == VERSION,
            "uploadState": state(payload.get("state") if isinstance(payload, dict) else payload),
        }))
    return 0


if __name__ == "__main__":
    credentials = [os.environ.get(name) for name in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_P8")]
    if not all(credentials):
        sys.exit("Missing App Store Connect credentials")
    token = make_token(*credentials)
    with httpx.Client(base_url=API, timeout=20, headers={"Authorization": f"Bearer {token}"}) as client:
        sys.exit(inspect(client))

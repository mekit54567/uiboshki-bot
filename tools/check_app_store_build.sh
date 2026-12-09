#!/bin/bash
set -euo pipefail

if [[ ! "$BUILD_RUN_ID" =~ ^[0-9]+$ || ! "$BUILD_NUMBER" =~ ^[0-9]+$ ]]; then
  echo "::error::Укажи ID успешного запуска сборки и её номер."
  exit 1
fi
run="repos/$GITHUB_REPOSITORY/actions/runs/$BUILD_RUN_ID"
if ! gh api "$run" | jq -e --arg sha "$GITHUB_SHA" --arg number "$BUILD_NUMBER" '
  .path == ".github/workflows/app-build.yml" and .event == "workflow_dispatch" and
  .status == "completed" and .conclusion == "success" and .head_sha == $sha and
  (.run_number | tostring) == $number' >/dev/null; then
  echo "::error::Номер сборки и SHA не совпадают с успешным ручным запуском app-build."
  exit 1
fi
if ! gh api "$run/jobs?filter=latest" | jq -e '
  any(.jobs[]; .name == "ios" and .conclusion == "success" and
    any(.steps[]; .name == "Загрузка в TestFlight" and .conclusion == "success"))' >/dev/null; then
  echo "::error::В этом запуске не подтверждена загрузка IPA в TestFlight."
  exit 1
fi

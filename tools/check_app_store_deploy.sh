#!/bin/bash
set -euo pipefail

expected=${EXPECTED_DEPLOY_SHA:-}
if [[ ! "$expected" =~ ^[0-9a-f]{40}$ ]]; then
  echo "::error::Для TestFlight укажи полный SHA проверенной боевой выкладки."
  exit 1
fi
base=https://www.uiboshki.ru
if ! curl --fail --silent --show-error --max-time 15 "$base/ready" |
  jq -e --arg sha "$expected" '. as $ready |
    .ok == true and .db == true and
    (.commit | type == "string" and test("^([0-9a-f]{7}|[0-9a-f]{40})$")) and
    ($sha | startswith($ready.commit))' >/dev/null; then
  echo "::error::На сайте не подтверждён SHA $expected."
  exit 1
fi
if ! git cat-file -e "$expected^{commit}" 2>/dev/null; then
  git fetch --no-tags --depth=1 origin "$expected"
fi
deployed_tree=$(git rev-parse --verify "$expected:app")
local_tree=$(git rev-parse --verify HEAD:app)
if [ "$deployed_tree" != "$local_tree" ]; then
  echo "::error::Исходники приложения отличаются от подтверждённой выкладки."
  exit 1
fi
code=$(curl --silent --show-error --max-time 15 -o "$RUNNER_TEMP/my-ai.json" \
  -w '%{http_code}' "$base/api/v1/my-ai")
if [ "$code" != 401 ] || ! jq -e '.detail | type == "string"' "$RUNNER_TEMP/my-ai.json" >/dev/null; then
  echo "::error::Сервер не подтвердил доступность /api/v1/my-ai (HTTP $code)."
  exit 1
fi

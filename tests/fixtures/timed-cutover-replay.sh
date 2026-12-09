#!/bin/bash
# Только одноразовый GitHub-hosted runner. В контейнерах нет маршрута наружу.
set -euo pipefail
test "${RUNNER_ENVIRONMENT:-}" = github-hosted

fixture="$GITHUB_WORKSPACE/tests/fixtures/cutover_fixture.py"
root=$(mktemp -d "$RUNNER_TEMP/capy-cutover.XXXXXXXX")
container="capy-cutover-$GITHUB_RUN_ID"
images="capy-cutover-$GITHUB_RUN_ID"
mkdir -m 700 "$root/proof"
cleanup() {
  if docker inspect "$container" >/dev/null 2>&1; then
    docker logs --tail 70 "$container" || true
    docker rm --force "$container" >/dev/null
  fi
}
trap cleanup EXIT

build() {
  local name=$1 sha=$2
  mkdir "$root/$name"
  git archive "$sha" | tar -xf - -C "$root/$name"
  printf '{"commit":"%s","full_commit":"%s"}\n' "${sha:0:7}" "$sha" > "$root/$name/build-info.json"
  docker build --quiet --label "org.opencontainers.image.revision=$sha" --tag "$images:$name" "$root/$name"
  test "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$images:$name")" = "$sha"
}
build old "$LEGACY_SHA"
build candidate "$CANDIDATE_SHA"
build bridge "$BRIDGE_SHA"

args=(--network none --read-only --cap-drop ALL --security-opt no-new-privileges
  --pull never --user "$(id -u):$(id -g)" --workdir /app --tmpfs /tmp:rw,noexec,nosuid,size=32m
  --mount "type=bind,src=$root/proof,dst=/proof"
  --mount "type=bind,src=$fixture,dst=/qa/cutover_fixture.py,readonly"
  -e HOME=/proof -e DATABASE_PATH=/proof/mirea_bot.db -e PORT=8080
  -e BOT_TOKEN=123456:TEST-TOKEN-NOT-REAL-AAAAAAAAAAAAAAAAAAA -e STAROSTA_ID=111 -e GROUP_CHAT_ID=0
  -e TELEGRAM_API_BASE=http://127.0.0.1:8090 -e SDO_CRYPT_PASSPHRASE=synthetic-fixture-only)

docker run --rm "${args[@]}" --entrypoint python "$images:old" /qa/cutover_fixture.py sdo initialize 222

start() {
  local image=$1 polling=${2:-}
  test -z "$(docker ps -q --filter "volume=$root/proof")"
  docker run --detach --name "$container" "${args[@]}" -e "QA_POLLING=$polling" \
    --entrypoint bash "$images:$image" -c '
      python /qa/cutover_fixture.py telegram 8090 ${QA_POLLING:+--reject-polling} &
      exec sh docker/start.sh
    ' >/dev/null
}

inside() { timeout 12s docker exec "$container" "$@"; }
live() {
  inside python /qa/cutover_fixture.py http 8080 200 "$1" &&
    inside python -m kapibara.ops.lifecycle status | jq -e --arg sha "$1" '
      .commit == $sha and .phase == "running" and .polling == "ok" and
      (.last_success_age_seconds | type == "number" and . <= 60)' >/dev/null
}

within() {
  local deadline=$((SECONDS + $1))
  shift
  until "$@"; do
    if (( SECONDS >= deadline )); then
      echo "Истекло ожидание: $*" >&2
      return 1
    fi
    sleep 1
  done
}

drained() {
  inside python -m kapibara.ops.lifecycle status | jq -e '.phase == "drained" and .http_requests == 0' >/dev/null
}
stop() {
  timeout 30s docker stop --time 25 "$container" >/dev/null
  test "$(docker inspect --format '{{.State.ExitCode}}' "$container")" = 0
  docker rm "$container" >/dev/null
}

quiesce() {
  inside python -m kapibara.ops.lifecycle quiesce >/dev/null
  inside python /qa/cutover_fixture.py http 8080 503 ''
  within 15 drained
  stop
}

start old
within 35 live "$LEGACY_SHA"
inside python /qa/cutover_fixture.py sdo check 222

switch_start=$SECONDS
quiesce
docker run --rm "${args[@]}" --entrypoint python "$images:old" /qa/cutover_fixture.py snapshot /proof/backup
start candidate
within 35 live "$CANDIDATE_SHA"
switch_seconds=$((SECONDS - switch_start))
inside python /qa/cutover_fixture.py sdo check 222
inside python /qa/cutover_fixture.py sdo add 333

rollback_start=$SECONDS
quiesce
start candidate broken
within 35 inside python /qa/cutover_fixture.py http 8080 200 "$CANDIDATE_SHA"
inside python -m kapibara.ops.lifecycle status | jq -e --arg sha "$CANDIDATE_SHA" '
  .phase == "running" and .commit == $sha and .polling != "ok"' >/dev/null
stop
start bridge
within 35 live "$BRIDGE_SHA"
rollback_seconds=$((SECONDS - rollback_start))
inside python /qa/cutover_fixture.py sdo check 222
inside python /qa/cutover_fixture.py sdo check 333
quiesce

test "$switch_seconds" -le 300
test "$rollback_seconds" -le 300
printf '{"candidate":"%s","bridge":"%s","cutover_seconds":%s,"rollback_seconds":%s,"sdo_fixture_preserved":true}\n' \
  "$CANDIDATE_SHA" "$BRIDGE_SHA" "$switch_seconds" "$rollback_seconds" | tee "$RUNNER_TEMP/cutover-result.json"

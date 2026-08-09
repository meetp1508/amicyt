#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

COMPOSE=(
  docker compose
  -f compose.prod.yml
  -p amicyt-prod
)

current="$(cat .deploy/active-color 2>/dev/null || true)"
previous="$(cat .deploy/previous-color 2>/dev/null || true)"

PUBLIC_HEALTH_URL="${PUBLIC_HEALTH_URL:-http://127.0.0.1/health}"

if [[ -z "$current" || -z "$previous" ]]; then
  echo "No rollback target has been recorded." >&2
  exit 1
fi

rollback_service="app_${previous}"

container_id="$("${COMPOSE[@]}" ps -q "$rollback_service")"

if [[ -z "$container_id" ]]; then
  echo "Rollback target $rollback_service is not running." >&2
  exit 1
fi

health="$(
  docker inspect \
    --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
    "$container_id"
)"

if [[ "$health" != "healthy" ]]; then
  echo "Rollback target is not healthy: $health" >&2
  exit 1
fi

./scripts/render-upstream.sh "$previous"

"${COMPOSE[@]}" exec -T proxy nginx -t
"${COMPOSE[@]}" exec -T proxy nginx -s reload

headers="$(
  curl \
    -fsS \
    --max-time 10 \
    -D - \
    -o /dev/null \
    "$PUBLIC_HEALTH_URL"
)"

active_slot="$(
  printf '%s' "$headers" |
    tr -d '\r' |
    awk -F': ' \
      'tolower($1)=="x-amicyt-slot" {print $2}'
)"

if [[ "$active_slot" != "$previous" ]]; then
  echo "Rollback verification failed." >&2
  echo "Reported active slot: ${active_slot:-unknown}" >&2
  exit 1
fi

printf '%s\n' "$current" > .deploy/previous-color
printf '%s\n' "$previous" > .deploy/active-color

echo "Rollback complete."
echo "Active slot: $previous"
echo "Inactive slot: $current"
#!/usr/bin/env bash
set -Eeuo pipefail

IMAGE="${1:?Usage: deploy.sh <immutable-image-tag>}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

COMPOSE=(
  docker compose
  -f compose.prod.yml
  -p amicyt-prod
)

STATE_DIR=".deploy"
ACTIVE_FILE="$STATE_DIR/active-color"
PREVIOUS_FILE="$STATE_DIR/previous-color"

PUBLIC_HEALTH_URL="${PUBLIC_HEALTH_URL:-http://127.0.0.1/health}"

# Change this to /ready after implementing a deeper readiness endpoint.
SMOKE_PATH="${SMOKE_PATH:-/health}"

HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-240}"

mkdir -p "$STATE_DIR" nginx/runtime

current="$(cat "$ACTIVE_FILE" 2>/dev/null || true)"

case "$current" in
  blue)
    target="green"
    service="app_green"
    image_variable="GREEN_IMAGE"
    ;;

  green)
    target="blue"
    service="app_blue"
    image_variable="BLUE_IMAGE"
    ;;

  "")
    # First deployment starts blue.
    target="blue"
    service="app_blue"
    image_variable="BLUE_IMAGE"
    ;;

  *)
    echo "Invalid active color in $ACTIVE_FILE: $current" >&2
    exit 2
    ;;
esac

echo "Current slot: ${current:-none}"
echo "Target slot:  $target"
echo "Image:        $IMAGE"

# Use SKIP_PULL=1 when testing with a locally built image.
if [[ "${SKIP_PULL:-0}" != "1" ]]; then
  docker pull "$IMAGE"
fi

# Optional but particularly useful for your application because /health
# does not exercise XGBoost/LightGBM model loading.
if [[ "${RUN_GOLDEN_TEST:-0}" == "1" ]]; then
  docker run --rm "$IMAGE" \
    pytest -p no:cacheprovider \
    tests/test_golden_predictions.py
fi

# Start only the inactive slot.
env "$image_variable=$IMAGE" \
  "${COMPOSE[@]}" \
  --profile "$target" \
  up -d \
  --no-deps \
  --force-recreate \
  "$service"

container_id="$("${COMPOSE[@]}" ps -q "$service")"

if [[ -z "$container_id" ]]; then
  echo "Could not find the container for $service" >&2
  exit 1
fi

echo "Checking Docker health status for $service..."

deadline=$((SECONDS + HEALTH_TIMEOUT))

while (( SECONDS < deadline )); do
  state="$(
    docker inspect \
      --format '{{.State.Status}}' \
      "$container_id"
  )"

  health="$(
    docker inspect \
      --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
      "$container_id"
  )"

  if [[ "$state" == "running" && "$health" == "healthy" ]]; then
    break
  fi

  if [[ "$state" == "exited" ||
        "$state" == "dead" ||
        "$health" == "unhealthy" ]]; then

    docker logs --tail 200 "$container_id" >&2 || true
    exit 1
  fi

  sleep 3
done

health="$(
  docker inspect \
    --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
    "$container_id"
)"

if [[ "$health" != "healthy" ]]; then
  docker logs --tail 200 "$container_id" >&2 || true
  echo "$service did not become healthy within ${HEALTH_TIMEOUT}s" >&2
  exit 1
fi

# Run a smoke request directly inside the candidate container.
docker exec \
  -e SMOKE_PATH="$SMOKE_PATH" \
  "$container_id" \
  python -c \
  'import os, urllib.request
urllib.request.urlopen(
    "http://127.0.0.1:8000" + os.environ["SMOKE_PATH"],
    timeout=15
).read()'

echo "$service passed its health and smoke checks."

# Back up the currently active proxy configuration.
had_old_config=0

if [[ -f nginx/runtime/active-upstream.conf ]]; then
  cp \
    nginx/runtime/active-upstream.conf \
    nginx/runtime/active-upstream.conf.backup

  had_old_config=1
fi

./scripts/render-upstream.sh "$target"

proxy_id="$("${COMPOSE[@]}" ps -q proxy)"

if [[ -z "$proxy_id" ]]; then
  # First deployment: the proxy is not running yet.
  if ! "${COMPOSE[@]}" up -d proxy; then
    if (( had_old_config )); then
      mv \
        nginx/runtime/active-upstream.conf.backup \
        nginx/runtime/active-upstream.conf
    fi

    exit 1
  fi
else
  # Existing deployment: validate before reloading.
  if ! "${COMPOSE[@]}" exec -T proxy nginx -t; then
    if (( had_old_config )); then
      mv \
        nginx/runtime/active-upstream.conf.backup \
        nginx/runtime/active-upstream.conf
    fi

    exit 1
  fi

  "${COMPOSE[@]}" exec -T proxy nginx -s reload
fi

rm -f nginx/runtime/active-upstream.conf.backup

echo "Traffic switched to $target. Verifying through Nginx..."

post_switch_ok=0

for _ in {1..10}; do
  headers="$(
    curl \
      -fsS \
      --max-time 10 \
      -D - \
      -o /dev/null \
      "$PUBLIC_HEALTH_URL" 2>/dev/null || true
  )"

  active_slot="$(
    printf '%s' "$headers" |
      tr -d '\r' |
      awk -F': ' \
        'tolower($1)=="x-amicyt-slot" {print $2}'
  )"

  if [[ "$active_slot" == "$target" ]]; then
    post_switch_ok=1
    break
  fi

  sleep 2
done

if (( ! post_switch_ok )); then
  echo "Post-switch verification failed." >&2

  # Restore the previously active slot automatically.
  if [[ -n "$current" ]]; then
    echo "Restoring traffic to $current..." >&2

    ./scripts/render-upstream.sh "$current"

    "${COMPOSE[@]}" exec -T proxy nginx -t
    "${COMPOSE[@]}" exec -T proxy nginx -s reload
  fi

  exit 1
fi

if [[ -n "$current" ]]; then
  printf '%s\n' "$current" > "$PREVIOUS_FILE"
fi

printf '%s\n' "$target" > "$ACTIVE_FILE"
printf '%s\n' "$IMAGE" > "$STATE_DIR/image-$target"

echo "Deployment complete."
echo "Active slot: $target"
echo "Active image: $IMAGE"

if [[ -n "$current" ]]; then
  echo "Previous slot $current remains running for rollback and request draining."
fi
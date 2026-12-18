#!/usr/bin/env bash
# Build an overlay Forge image on the VPS and swap the running container.
# Runs on the VPS after deploy_vps.sh has extracted the release archive into
# the current working directory.
#
# Usage:
#   scripts/remote_deploy.sh <tag> [base-image]
#
# Environment overrides:
#   APP_DIR         Application directory (default: /home/yo/forge-harness)
#   CONTAINER_NAME  Container name (default: forge-harness)
#   ENV_FILE        Env file passed to docker run (default: $APP_DIR/forge.env)
#   WORK_VOLUME     Host workspace mounted at /work (default: $APP_DIR/work)
#   HOST_BIND       Port binding (default: 127.0.0.1:8000:8000)
#   HEALTH_URL      Local health endpoint (default: http://127.0.0.1:8000/health)
#   LEGACY_BASE_IMAGE  Existing full image reused as base if BASE_IMAGE is missing
#                      (default: forge-harness:sprint1-2)
#
# The env file contents are never printed or copied. The previous image is kept
# for manual rollback; if the new container fails its health check, the script
# restores the previous image, prints failure logs and exits nonzero.
set -euo pipefail

TAG="${1:-}"
BASE_IMAGE="${2:-forge-harness:base}"

APP_DIR="${APP_DIR:-/home/yo/forge-harness}"
CONTAINER_NAME="${CONTAINER_NAME:-forge-harness}"
ENV_FILE="${ENV_FILE:-$APP_DIR/forge.env}"
WORK_VOLUME="${WORK_VOLUME:-$APP_DIR/work}"
HOST_BIND="${HOST_BIND:-127.0.0.1:8000:8000}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/health}"
LEGACY_BASE_IMAGE="${LEGACY_BASE_IMAGE:-forge-harness:sprint1-2}"

log() {
  echo "remote_deploy: $*"
}

die() {
  echo "remote_deploy: ERROR: $*" >&2
  exit 1
}

[ -n "$TAG" ] || die "usage: $0 <tag> [base-image]"
[[ "$TAG" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || die "invalid image tag: $TAG"
[[ "$BASE_IMAGE" =~ ^[A-Za-z0-9][A-Za-z0-9_./:@-]*$ ]] || die "invalid base image: $BASE_IMAGE"
[[ "$CONTAINER_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || die "invalid container name: $CONTAINER_NAME"

[ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE"
[ -r "$ENV_FILE" ] || die "env file not readable: $ENV_FILE"
[[ "$WORK_VOLUME" = /* ]] || die "WORK_VOLUME must be an absolute path: $WORK_VOLUME"
[[ "$WORK_VOLUME" =~ ^/[A-Za-z0-9_.@+/=-]+$ ]] || die "invalid WORK_VOLUME: $WORK_VOLUME"
case "/$WORK_VOLUME/" in
  */../*|*/./*) die "WORK_VOLUME must not contain relative segments: $WORK_VOLUME" ;;
esac
if [ ! -e "$WORK_VOLUME" ]; then
  mkdir -p "$WORK_VOLUME" || die "failed to create work volume directory: $WORK_VOLUME"
fi
[ -d "$WORK_VOLUME" ] || die "work volume path is not a directory: $WORK_VOLUME"

command -v docker >/dev/null 2>&1 || die "docker is not installed or not in PATH"
docker info >/dev/null 2>&1 || die "cannot talk to Docker daemon as $(id -un 2>/dev/null || echo current-user); check docker group membership"

[ -f scripts/Dockerfile.overlay ] || die "scripts/Dockerfile.overlay is missing from the release directory"
[ -d src/harness ] || die "src/harness is missing from the release directory"

# Ensure the base image is available: reuse the legacy full image if needed,
# otherwise fall back to building the full Dockerfile (requires PyPI access).
if ! docker image inspect "$BASE_IMAGE" >/dev/null 2>&1; then
  if [ "$BASE_IMAGE" != "$LEGACY_BASE_IMAGE" ] && docker image inspect "$LEGACY_BASE_IMAGE" >/dev/null 2>&1; then
    log "Base image $BASE_IMAGE missing; tagging $LEGACY_BASE_IMAGE as $BASE_IMAGE"
    docker tag "$LEGACY_BASE_IMAGE" "$BASE_IMAGE" || die "failed to tag $LEGACY_BASE_IMAGE as $BASE_IMAGE"
  elif [ -f Dockerfile ]; then
    log "Base image $BASE_IMAGE missing; building from Dockerfile (may need network/PyPI access)"
    if ! docker build --platform linux/amd64 -t "$BASE_IMAGE" -f Dockerfile .; then
      die "failed to build base image $BASE_IMAGE; no container was changed"
    fi
  else
    die "base image $BASE_IMAGE not found and no legacy image or Dockerfile is available; initialise it first (e.g. docker tag $LEGACY_BASE_IMAGE $BASE_IMAGE)"
  fi
fi

IMAGE_TAG="forge-harness:${TAG}"
log "Building overlay image $IMAGE_TAG from base $BASE_IMAGE"
if ! docker build \
  --platform linux/amd64 \
  --build-arg "BASE_IMAGE=$BASE_IMAGE" \
  -f scripts/Dockerfile.overlay \
  -t "$IMAGE_TAG" \
  .; then
  die "overlay image build failed; existing container was left untouched"
fi
docker image inspect "$IMAGE_TAG" >/dev/null 2>&1 || die "built image $IMAGE_TAG not found"

CONTAINER_EXISTS=0
PREVIOUS_IMAGE=""
PREVIOUS_WORK_VOLUME=""
if docker inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
  CONTAINER_EXISTS=1
  PREVIOUS_IMAGE="$(docker inspect -f '{{.Config.Image}}' "$CONTAINER_NAME" 2>/dev/null || true)"
  PREVIOUS_WORK_VOLUME="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/work"}}{{.Source}}{{end}}{{end}}' "$CONTAINER_NAME" 2>/dev/null || true)"
fi

http_get() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 2 "$HEALTH_URL"
  else
    python3 - "$HEALTH_URL" <<'PY'
import sys
import urllib.request

with urllib.request.urlopen(sys.argv[1], timeout=2) as response:
    sys.stdout.write(response.read().decode("utf-8", "replace"))
PY
  fi
}

wait_for_health() {
  local container_id="$1"
  local attempt body state
  for attempt in $(seq 1 30); do
    body="$(http_get 2>/dev/null || true)"
    if printf '%s' "$body" | grep -Eq '"status"[[:space:]]*:[[:space:]]*"ok"'; then
      return 0
    fi
    state="$(docker inspect -f '{{.State.Running}}' "$container_id" 2>/dev/null || true)"
    if [ "$state" = "false" ]; then
      return 1
    fi
    sleep 1
  done
  return 1
}

run_container() {
  local image="$1"
  local volume="${2:-$WORK_VOLUME}"
  docker run -d \
    --name "$CONTAINER_NAME" \
    --restart unless-stopped \
    --env-file "$ENV_FILE" \
    -v "$volume:/work" \
    -p "$HOST_BIND" \
    "$image"
}

rollback() {
  local failed_id="${1:-}"
  if [ -n "$failed_id" ]; then
    log "Logs from failed container (last 100 lines):"
    docker logs --tail 100 "$failed_id" >&2 || true
  fi
  docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
  if [ -z "$PREVIOUS_IMAGE" ]; then
    echo "remote_deploy: ERROR: no previous image available for rollback" >&2
    return 1
  fi
  local rollback_volume="${PREVIOUS_WORK_VOLUME:-$WORK_VOLUME}"
  log "Rolling back to previous image: $PREVIOUS_IMAGE (work volume: $rollback_volume)"
  local rollback_id
  if ! rollback_id="$(run_container "$PREVIOUS_IMAGE" "$rollback_volume")"; then
    echo "remote_deploy: ERROR: failed to start previous image $PREVIOUS_IMAGE" >&2
    return 1
  fi
  if wait_for_health "$rollback_id"; then
    log "Rollback succeeded: container $CONTAINER_NAME ($rollback_id) running $PREVIOUS_IMAGE and healthy at $HEALTH_URL with work volume $rollback_volume"
    return 0
  fi
  echo "remote_deploy: ERROR: rollback container failed health check" >&2
  docker logs --tail 100 "$rollback_id" >&2 || true
  return 1
}

log "Deploying $IMAGE_TAG into container $CONTAINER_NAME (local health: $HEALTH_URL, work volume: $WORK_VOLUME)"
if [ "$CONTAINER_EXISTS" = "1" ]; then
  log "Removing existing container $CONTAINER_NAME (previous image: ${PREVIOUS_IMAGE:-unknown}, previous work volume: ${PREVIOUS_WORK_VOLUME:-unmounted})"
  if ! docker rm -f "$CONTAINER_NAME" >/dev/null; then
    die "failed to remove existing container $CONTAINER_NAME"
  fi
fi

NEW_CONTAINER_ID=""
if ! NEW_CONTAINER_ID="$(run_container "$IMAGE_TAG")"; then
  echo "remote_deploy: ERROR: failed to start container from $IMAGE_TAG" >&2
  rollback "" || true
  exit 1
fi

if wait_for_health "$NEW_CONTAINER_ID"; then
  log "Deployment healthy: $IMAGE_TAG in container $CONTAINER_NAME ($NEW_CONTAINER_ID)"
  log "Local health URL: $HEALTH_URL"
  if [ -n "$PREVIOUS_IMAGE" ]; then
    log "Previous image kept for manual rollback: $PREVIOUS_IMAGE"
  fi
  if [ -n "$PREVIOUS_WORK_VOLUME" ]; then
    log "Original work volume preserved for rollback: $PREVIOUS_WORK_VOLUME"
  fi
  exit 0
fi

echo "remote_deploy: ERROR: new container did not become healthy at $HEALTH_URL within 30s" >&2
rollback "$NEW_CONTAINER_ID" || true
exit 1

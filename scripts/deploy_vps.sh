#!/usr/bin/env bash
# Package the minimal harness source tree and deploy it to the VPS over SSH.
#
# Usage:
#   scripts/deploy_vps.sh [--help]
#
# Environment variables:
#   VPS_HOST                 (required) SSH host, IP or ~/.ssh/config alias (e.g. my-vps)
#   VPS_USER                 SSH user (default: yo)
#   VPS_PORT                 SSH port (default: 22)
#   VPS_SSH_KEY_FILE         Path to private key; omit to use ssh-agent/config
#   VPS_KNOWN_HOSTS_FILE     known_hosts path (default: ~/.ssh/known_hosts).
#                            StrictHostKeyChecking=yes is used when the file exists.
#   DEPLOY_TAG               Image tag suffix for forge-harness:<tag>
#                            (default: 12-char git SHA, or UTC timestamp outside git)
#   BASE_IMAGE               Base image on the VPS (default: forge-harness:base)
#   PUBLIC_URL               Optional public base URL; when set, /health is verified
#                            after the remote deployment succeeds
#   SSH_OPTS                 Optional extra whitespace-separated ssh options
#
# The remote release archive contains only:
#   src/harness, scripts/Dockerfile.overlay, scripts/remote_deploy.sh,
#   Dockerfile, pyproject.toml, README.md
# It is extracted to /tmp/forge-release-<DEPLOY_TAG> on the VPS, deployed via
# scripts/remote_deploy.sh, and removed afterwards. The env file on the VPS is
# never read, printed or copied.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/deploy_vps.sh [--help]

Uploads the minimal Forge source archive to the VPS and builds/activates an
overlay image (forge-harness:<DEPLOY_TAG>) while preserving the existing
container's env file, /work volume and host port binding.

Required environment:
  VPS_HOST                 SSH host, IP or ~/.ssh/config alias (e.g. my-vps)

Optional environment:
  VPS_USER                 SSH user (default: yo)
  VPS_PORT                 SSH port (default: 22)
  VPS_SSH_KEY_FILE         Private key path (omit to use ssh-agent/config)
  VPS_KNOWN_HOSTS_FILE     known_hosts path (default: ~/.ssh/known_hosts)
  DEPLOY_TAG               Tag suffix (default: git short SHA or UTC timestamp)
  BASE_IMAGE               Base image (default: forge-harness:base)
  WORK_VOLUME              Host work volume path mounted at /work; original is kept for rollback
  PUBLIC_URL               Public URL to health-check after deployment
  SSH_OPTS                 Extra whitespace-separated ssh options

Example (local alias or explicit host):
  VPS_HOST=my-vps ./scripts/deploy_vps.sh
  VPS_HOST=62.171.140.128 VPS_USER=yo VPS_SSH_KEY_FILE=~/.ssh/id_ed25519 \
    PUBLIC_URL=https://forge.yautomations.com ./scripts/deploy_vps.sh
EOF
}

for arg in "$@"; do
  case "$arg" in
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "deploy_vps: unknown argument: $arg" >&2
      usage >&2
      exit 2
      ;;
  esac
done

die() {
  echo "deploy_vps: ERROR: $*" >&2
  exit 1
}

log() {
  echo "deploy_vps: $*"
}

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

VPS_HOST="${VPS_HOST:-}"
VPS_USER="${VPS_USER:-yo}"
VPS_PORT="${VPS_PORT:-22}"
VPS_SSH_KEY_FILE="${VPS_SSH_KEY_FILE:-}"
BASE_IMAGE="${BASE_IMAGE:-forge-harness:base}"
WORK_VOLUME="${WORK_VOLUME:-}"
PUBLIC_URL="${PUBLIC_URL:-}"
SSH_OPTS="${SSH_OPTS:-}"

if [ -z "$VPS_HOST" ]; then
  echo "deploy_vps: ERROR: VPS_HOST is required" >&2
  usage >&2
  exit 2
fi

[[ "$VPS_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9._:-]*$ ]] || die "invalid VPS_HOST: $VPS_HOST"
[[ "$VPS_USER" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]] || die "invalid VPS_USER: $VPS_USER"

if ! [[ "$VPS_PORT" =~ ^[0-9]+$ ]] || [ "$VPS_PORT" -lt 1 ] || [ "$VPS_PORT" -gt 65535 ]; then
  die "invalid VPS_PORT: $VPS_PORT"
fi

if [ -n "$VPS_SSH_KEY_FILE" ]; then
  [ -f "$VPS_SSH_KEY_FILE" ] || die "SSH key file not found: $VPS_SSH_KEY_FILE"
  [ -r "$VPS_SSH_KEY_FILE" ] || die "SSH key file not readable: $VPS_SSH_KEY_FILE"
fi

if [ -n "${VPS_KNOWN_HOSTS_FILE:-}" ]; then
  [ -f "$VPS_KNOWN_HOSTS_FILE" ] || die "known_hosts file not found: $VPS_KNOWN_HOSTS_FILE"
  known_hosts_file="$VPS_KNOWN_HOSTS_FILE"
else
  known_hosts_file="$HOME/.ssh/known_hosts"
fi

if [ -z "${DEPLOY_TAG:-}" ]; then
  if git -C "$ROOT" rev-parse --short=12 HEAD >/dev/null 2>&1; then
    DEPLOY_TAG="$(git -C "$ROOT" rev-parse --short=12 HEAD)"
  else
    DEPLOY_TAG="$(date -u +%Y%m%d-%H%M%S)"
  fi
fi
[[ "$DEPLOY_TAG" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || die "invalid DEPLOY_TAG: $DEPLOY_TAG"
[[ "$BASE_IMAGE" =~ ^[A-Za-z0-9][A-Za-z0-9_./:@-]*$ ]] || die "invalid BASE_IMAGE: $BASE_IMAGE"
if [ -n "$WORK_VOLUME" ]; then
  [[ "$WORK_VOLUME" = /* ]] || die "WORK_VOLUME must be an absolute path: $WORK_VOLUME"
  [[ "$WORK_VOLUME" =~ ^/[A-Za-z0-9_.@+/=-]+$ ]] || die "invalid WORK_VOLUME: $WORK_VOLUME"
  case "/$WORK_VOLUME/" in
    */../*|*/./*) die "WORK_VOLUME must not contain relative segments: $WORK_VOLUME" ;;
  esac
fi

if [ -n "$PUBLIC_URL" ]; then
  [[ "$PUBLIC_URL" =~ ^https?://[^[:space:]]+$ ]] || die "invalid PUBLIC_URL: $PUBLIC_URL"
  PUBLIC_URL="${PUBLIC_URL%/}"
  command -v curl >/dev/null 2>&1 || die "curl is required when PUBLIC_URL is set"
fi

SSH_CMD=(ssh
  -o BatchMode=yes
  -o ConnectTimeout=10
  -o ServerAliveInterval=15
  -o ServerAliveCountMax=4
  -p "$VPS_PORT"
)
if [ -n "$VPS_SSH_KEY_FILE" ]; then
  SSH_CMD+=(-i "$VPS_SSH_KEY_FILE" -o IdentitiesOnly=yes)
fi
if [ -f "$known_hosts_file" ]; then
  SSH_CMD+=(-o UserKnownHostsFile="$known_hosts_file" -o StrictHostKeyChecking=yes)
else
  SSH_CMD+=(-o StrictHostKeyChecking=accept-new)
fi
if [ -n "$SSH_OPTS" ]; then
  # Intentionally split on whitespace so callers can pass simple flags.
  read -r -a EXTRA_SSH_OPTS <<< "$SSH_OPTS"
  SSH_CMD+=("${EXTRA_SSH_OPTS[@]}")
fi

REMOTE_TARGET="${VPS_USER}@${VPS_HOST}"
SSH_CMD+=("$REMOTE_TARGET")

check_public_health() {
  local url="${PUBLIC_URL}/health"
  local body
  if ! body="$(curl -fsS --retry 5 --retry-delay 2 --retry-connrefused --max-time 10 "$url")"; then
    echo "deploy_vps: ERROR: public health check failed: $url" >&2
    return 1
  fi
  if ! printf '%s' "$body" | grep -Eq '"status"[[:space:]]*:[[:space:]]*"ok"'; then
    echo "deploy_vps: ERROR: unexpected health response from $url: $body" >&2
    return 1
  fi
  log "Public health OK: $url ($body)"
}

TAR_FILES=(src/harness scripts/Dockerfile.overlay scripts/remote_deploy.sh Dockerfile pyproject.toml README.md)
for path in "${TAR_FILES[@]}"; do
  [ -e "$ROOT/$path" ] || die "missing required file: $path"
done

REMOTE_DIR="/tmp/forge-release-${DEPLOY_TAG}"
REMOTE_CREATED=0

cleanup() {
  local rc=$?
  trap - EXIT
  if [ "$REMOTE_CREATED" = "1" ]; then
    "${SSH_CMD[@]}" "rm -rf '$REMOTE_DIR'" >/dev/null 2>&1 || true
  fi
  exit "$rc"
}
trap cleanup EXIT

log "Uploading release $DEPLOY_TAG to $REMOTE_TARGET:$REMOTE_DIR"
REMOTE_CREATED=1
if ! tar -czf - -C "$ROOT" "${TAR_FILES[@]}" | "${SSH_CMD[@]}" \
  "rm -rf '$REMOTE_DIR' && mkdir -p '$REMOTE_DIR' && tar -xzf - -C '$REMOTE_DIR'"; then
  die "failed to upload release archive to $VPS_HOST"
fi

log "Running remote deployment for $DEPLOY_TAG (base image: $BASE_IMAGE)"
REMOTE_WORK_PREFIX=""
if [ -n "$WORK_VOLUME" ]; then
  REMOTE_WORK_PREFIX="WORK_VOLUME='$WORK_VOLUME' "
fi
if "${SSH_CMD[@]}" "cd '$REMOTE_DIR' && ${REMOTE_WORK_PREFIX}bash scripts/remote_deploy.sh '$DEPLOY_TAG' '$BASE_IMAGE'"; then
  :
else
  deploy_rc=$?
  echo "deploy_vps: ERROR: remote deployment failed (exit $deploy_rc)" >&2
  exit "$deploy_rc"
fi

if "${SSH_CMD[@]}" "rm -rf '$REMOTE_DIR'" >/dev/null 2>&1; then
  REMOTE_CREATED=0
else
  echo "deploy_vps: warning: could not remove remote temp dir $REMOTE_DIR" >&2
fi

if [ -n "$PUBLIC_URL" ]; then
  check_public_health || exit 1
fi

log "Deployment complete: forge-harness:$DEPLOY_TAG"

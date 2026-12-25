#!/usr/bin/env bash
# Rolls back to a previous offline package by loading its images and restarting
# services in reverse dependency order. Schema migrations are backward compatible;
# if data must be restored, use deploy/backup/restore.sh with a PITR target.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"
export COMPOSE_FILE
export COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$(dirname "${COMPOSE_FILE}")/.env}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sextans}"
PACKAGE=""
DRY_RUN=0
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"

ROLLBACK_ORDER=(
  operations-exporter
  web
  knowledge-ingest
  control-plane-celery-worker
  control-plane-celery-beat
  control-plane-outbox-relay
  control-plane-consumer
  agent-runtime
  collaboration
  control-plane
  memory
  experiment-templates
  formulation-rules
  knowledge
  molecule-properties
  compound-library
)

usage() {
  cat <<'EOF'
Usage: rollback.sh --package <previous offline package dir|tar.gz> [--dry-run]

Loads the previous images, restarts application services in reverse dependency
order, then runs health checks and smoke verification. No down migrations are
run because upgrades only make backward-compatible schema changes.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --package) PACKAGE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --timeout) HEALTH_TIMEOUT="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ -z "${PACKAGE}" ]; then
  echo "--package is required" >&2
  usage >&2
  exit 2
fi

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

WORK_DIR=""
PKG="${PACKAGE}"
if [ -d "${PACKAGE}" ]; then
  PKG="$(cd "${PACKAGE}" && pwd)"
elif [ -f "${PACKAGE}" ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] tar -xzf %s -C <tempdir>\n' "${PACKAGE}"
    PKG="${PACKAGE%.tar.gz}"
  else
    WORK_DIR="$(mktemp -d)"
    tar -xzf "${PACKAGE}" -C "${WORK_DIR}"
    PKG="${WORK_DIR}/$(basename "${PACKAGE%.tar.gz}")"
  fi
else
  echo "package not found: ${PACKAGE}" >&2
  exit 1
fi

cleanup() {
  if [ -n "${WORK_DIR}" ] && [ -d "${WORK_DIR}" ]; then
    rm -rf "${WORK_DIR}"
  fi
}
trap cleanup EXIT

TARGET_VERSION="$(tr -d '[:space:]' < "${PKG}/VERSION")"
run python3 "${PKG}/deploy/offline/manifest.py" verify --directory "${PKG}"
run docker load -i "${PKG}/images.tar"
export SEXTANS_VERSION="${TARGET_VERSION}"

for service in "${ROLLBACK_ORDER[@]}"; do
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" up -d --no-build --pull never --no-deps "${service}"
done

run python3 "${ROOT_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"
run "${ROOT_DIR}/deploy/upgrade/smoke.sh"

echo "rolled back to ${TARGET_VERSION}"
echo "if data must be restored, run deploy/backup/restore.sh --target-time <ISO8601>"

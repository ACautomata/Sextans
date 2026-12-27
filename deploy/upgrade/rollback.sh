#!/usr/bin/env bash
# Rolls back to a previous offline package by loading its images, synchronizing
# its deployment definitions (compose, deploy/ tree, version metadata), and
# restarting services in reverse dependency order. Schema migrations are
# backward compatible and production data volumes are left untouched; if data
# must be restored, use deploy/backup/restore.sh with a PITR target.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"
export COMPOSE_FILE
export COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$(dirname "${COMPOSE_FILE}")/.env}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sextans}"
PACKAGE=""
DRY_RUN=0
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"
ROLLBACK_SYNCED=0
PREVIOUS_DEPLOY_DIR="${ROOT_DIR}/.sextans-previous-deploy"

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

Verifies the package, loads the previous images, synchronizes the package's
docker-compose.yml, deploy/ tree and version metadata into this install
directory (.env keeps production values; only SEXTANS_VERSION is updated),
then restarts application services in reverse dependency order, runs health
checks and smoke verification. No down migrations are run because upgrades
only make backward-compatible schema changes, and data volumes are not modified.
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

CURRENT_VERSION="$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")"
TARGET_VERSION="$(tr -d '[:space:]' < "${PKG}/VERSION")"

finish() {
  status=$?
  if [ -n "${WORK_DIR}" ] && [ -d "${WORK_DIR}" ]; then
    rm -rf "${WORK_DIR}" || true
  fi
  if [ "${status}" -ne 0 ] && [ "${ROLLBACK_SYNCED}" -eq 1 ]; then
    cat >&2 <<EOF
rollback failed after deployment definitions were replaced with ${TARGET_VERSION}.
Installed docker-compose.yml and deploy/ now match ${TARGET_VERSION}; service restarts or health checks are incomplete or unhealthy.
Previous deployment definitions (${CURRENT_VERSION}) are saved in ${PREVIOUS_DEPLOY_DIR}.
Recovery:
  1. re-run the rollback: ${ROOT_DIR}/deploy/upgrade/rollback.sh --package ${PACKAGE}
  2. re-apply ${CURRENT_VERSION}: ${ROOT_DIR}/deploy/upgrade/upgrade.sh --package <sextans-offline-${CURRENT_VERSION}.tar.gz>
  3. restore data if needed: ${ROOT_DIR}/deploy/backup/restore.sh --target-time <ISO8601>
EOF
  fi
}
trap finish EXIT

if ! run python3 "${PKG}/deploy/offline/manifest.py" verify --directory "${PKG}"; then
  echo "package verification failed: ${PACKAGE}; installed deployment definitions, .env and services were not changed" >&2
  exit 1
fi
run docker load -i "${PKG}/images.tar"

if [ "$DRY_RUN" -eq 1 ]; then
  printf '[dry-run] sync verified deployment definitions from %s into %s (.env preserved; SEXTANS_VERSION=%s)\n' "${PKG}" "${ROOT_DIR}" "${TARGET_VERSION}"
else
  if ! PYTHONPATH="${ROOT_DIR}/deploy${PYTHONPATH:+:${PYTHONPATH}}" python3 -m upgrade.deployment_sync --package "${PKG}" --install-dir "${ROOT_DIR}"; then
    echo "rollback aborted before restarts: deployment definitions were not changed (${CURRENT_VERSION} remains installed)" >&2
    exit 1
  fi
  ROLLBACK_SYNCED=1
  # Every later step must use the deployment definitions of TARGET_VERSION.
  COMPOSE_FILE="${ROOT_DIR}/docker-compose.yml"
  export COMPOSE_FILE
  COMPOSE_ENV_FILES="${ROOT_DIR}/.env"
  export COMPOSE_ENV_FILES
fi

export SEXTANS_VERSION="${TARGET_VERSION}"

for service in "${ROLLBACK_ORDER[@]}"; do
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" up -d --no-build --pull never --no-deps "${service}"
done

run python3 "${ROOT_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"
run "${ROOT_DIR}/deploy/upgrade/smoke.sh"

echo "rolled back ${CURRENT_VERSION} -> ${TARGET_VERSION}"
echo "deployment definitions synchronized; SEXTANS_VERSION=${TARGET_VERSION} written to ${ROOT_DIR}/.env"
echo "production data volumes were not modified; if data must be restored, run deploy/backup/restore.sh --target-time <ISO8601>"
echo "previous deployment definitions saved in ${PREVIOUS_DEPLOY_DIR}"

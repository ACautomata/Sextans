#!/usr/bin/env bash
# Restores PostgreSQL to a point in time with pgBackRest and restores MinIO buckets.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${ROOT_DIR}/docker-compose.yml"
BACKUP_DIR="${BACKUP_DIR:-${ROOT_DIR}/backups}"
TARGET_TIME=""
DRY_RUN=0
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"
SEXTANS_VERSION="${SEXTANS_VERSION:-$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")}"
export SEXTANS_VERSION

APP_SERVICES=(
  web
  control-plane
  control-plane-consumer
  control-plane-outbox-relay
  agent-runtime
  knowledge
  knowledge-ingest
  compound-library
  molecule-properties
  formulation-rules
  experiment-templates
)

usage() {
  cat <<'EOF'
Usage: restore.sh [--target-time ISO8601] [--backup-dir DIR] [--dry-run]

Stops application services and PostgreSQL, runs pgBackRest restore
(--type=time with --target-time for PITR, or the latest backup otherwise),
restores MinIO buckets from BACKUP_DIR/minio, then restarts the stack and waits
for health checks. See deploy/backup/restore-drill.md for the drill procedure.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --target-time) TARGET_TIME="$2"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

run docker compose -f "${COMPOSE_FILE}" stop "${APP_SERVICES[@]}"
run docker compose -f "${COMPOSE_FILE}" stop postgres
if [ -n "${TARGET_TIME}" ]; then
  run docker compose -f "${COMPOSE_FILE}" run --rm --no-deps --entrypoint pgbackrest postgres \
    --stanza=sextans --type=time --target="${TARGET_TIME}" --target-action=promote \
    --log-level-console=info restore
else
  run docker compose -f "${COMPOSE_FILE}" run --rm --no-deps --entrypoint pgbackrest postgres \
    --stanza=sextans --type=default --target-action=promote \
    --log-level-console=info restore
fi
run docker compose -f "${COMPOSE_FILE}" start postgres
run bash -c "until docker compose -f '${COMPOSE_FILE}' exec -T postgres sh -c 'pg_isready -U \$POSTGRES_USER -d \$POSTGRES_DB' >/dev/null 2>&1; do sleep 2; done"
run env BACKUP_DIR="${BACKUP_DIR}" docker compose -f "${COMPOSE_FILE}" \
  --profile backup run --rm minio-restore
run docker compose -f "${COMPOSE_FILE}" up -d --no-build
run python3 "${ROOT_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"

echo "restore complete"

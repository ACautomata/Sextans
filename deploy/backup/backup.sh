#!/usr/bin/env bash
# Seals one crash-consistent PostgreSQL backup and one MinIO mirror. This is not XA.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"
export COMPOSE_FILE
export COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$(dirname "${COMPOSE_FILE}")/.env}"
BACKUP_TYPE="full"
BACKUP_PARENT="${BACKUP_PARENT:-${ROOT_DIR}/backups}"
BACKUP_DIR=""
DRY_RUN=0
SEXTANS_VERSION="${SEXTANS_VERSION:-$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")}"
export SEXTANS_VERSION
COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sextans}"
export COMPOSE_PROJECT_NAME
usage() { cat <<'EOF'
Usage: backup.sh [--type full|diff|incr] [--backup-dir DIR] [--backup-parent DIR] [--dry-run]
The default is an immutable timestamped child of --backup-parent. --backup-dir is
an explicit new run directory, never a mutable shared latest directory. A sealed
manifest records the DB/object boundary and every object's size and SHA256.
EOF
}
while [ $# -gt 0 ]; do
  case "$1" in
    --type) BACKUP_TYPE="$2"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --backup-parent) BACKUP_PARENT="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
case "${BACKUP_TYPE}" in full|diff|incr) ;; *) echo "invalid backup type" >&2; exit 2 ;; esac
BACKUP_ID="${BACKUP_ID:-$(date -u +%Y%m%dT%H%M%SZ)-${BACKUP_TYPE}}"
BACKUP_DIR="${BACKUP_DIR:-${BACKUP_PARENT}/${BACKUP_ID}}"
if [ "$DRY_RUN" -eq 0 ] && [ -e "${BACKUP_DIR}" ]; then
  echo "refusing to overwrite sealed backup ${BACKUP_DIR}" >&2; exit 1
fi
compose() { docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" "$@"; }
compose_with_backup_env() { BACKUP_DIR="${BACKUP_DIR}" COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" compose "$@"; }
run() { if [ "$DRY_RUN" -eq 1 ]; then printf '[dry-run] %s\n' "$*"; else "$@"; fi; }
run mkdir -p "${BACKUP_DIR}" "${BACKUP_PARENT}"
if [ "$DRY_RUN" -eq 0 ]; then
  compose ps --status running --services | grep -qx minio || { echo "minio service missing" >&2; exit 1; }
  compose ps --status running --services | grep -qx postgres || { echo "postgres service missing" >&2; exit 1; }
fi
run compose exec -T -u postgres postgres pgbackrest --stanza=sextans stanza-create
run compose exec -T -u postgres postgres pgbackrest \
  --stanza=sextans --type="${BACKUP_TYPE}" --log-level-console=info backup
if [ "$DRY_RUN" -eq 0 ]; then
  PG_BACKUP_INFO="$(compose exec -T -u postgres postgres pgbackrest     --stanza=sextans --output=json info)"
  PG_BACKUP_LABEL="$(printf '%s' "${PG_BACKUP_INFO}" | python3 -c     'import json,sys; backups=json.load(sys.stdin)[0]["backup"]; print(backups[-1]["label"])')"
  POSTGRES_STOP="$(compose exec -T -u postgres postgres psql -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-sextans}" -Atc "SELECT pg_current_wal_lsn() || ' ' || clock_timestamp()")"
fi
if [ "$DRY_RUN" -eq 1 ]; then
  POSTGRES_STOP='dry-run-wal-lsn-and-clock'
  PG_BACKUP_LABEL='dry-run-backup-label'
fi
# One mirror per run prevents mc --overwrite from deleting another run's objects.
run compose_with_backup_env --profile backup run --rm --name "${COMPOSE_PROJECT_NAME}-backup-${BACKUP_ID}" minio-mirror
run python3 "${ROOT_DIR}/deploy/backup/manifest.py" create --backup-dir "${BACKUP_DIR}" \
  --backup-id "${BACKUP_ID}" --postgres-stop "${POSTGRES_STOP}" \
  --postgres-backup-label "${PG_BACKUP_LABEL}"
run python3 "${ROOT_DIR}/deploy/backup/manifest.py" verify --backup-dir "${BACKUP_DIR}"
if [ "$DRY_RUN" -eq 0 ]; then
  printf '%s\n' "${BACKUP_DIR}" > "${BACKUP_PARENT}/last-backup.txt"
fi
echo "sealed backup complete (${BACKUP_TYPE}): ${BACKUP_DIR}"
echo "Consistency: PostgreSQL ACID physical backup; later MinIO mirror, not a distributed transaction."

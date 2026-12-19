#!/usr/bin/env bash
# Backs up PostgreSQL via pgBackRest (full/diff/incr with WAL archiving for PITR)
# and mirrors MinIO buckets (artifacts, corpus) to BACKUP_DIR.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${ROOT_DIR}/docker-compose.yml"
BACKUP_TYPE="full"
BACKUP_DIR="${BACKUP_DIR:-${ROOT_DIR}/backups}"
DRY_RUN=0
SEXTANS_VERSION="${SEXTANS_VERSION:-$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")}"
export SEXTANS_VERSION

usage() {
  cat <<'EOF'
Usage: backup.sh [--type full|diff|incr] [--backup-dir DIR] [--dry-run]

Requires the compose stack to be running. The pgBackRest stanza is created on
first use; WAL archiving is enabled by the postgres service command.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --type) BACKUP_TYPE="$2"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

case "${BACKUP_TYPE}" in
  full|diff|incr) ;;
  *) echo "invalid backup type: ${BACKUP_TYPE}" >&2; exit 2 ;;
esac

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

run bash -c "docker compose -f '${COMPOSE_FILE}' exec -T -u postgres postgres pgbackrest --stanza=sextans info >/dev/null 2>&1 || docker compose -f '${COMPOSE_FILE}' exec -T -u postgres postgres pgbackrest --stanza=sextans stanza-create"
run docker compose -f "${COMPOSE_FILE}" exec -T -u postgres postgres pgbackrest \
  --stanza=sextans --type="${BACKUP_TYPE}" --log-level-console=info backup
run env BACKUP_DIR="${BACKUP_DIR}" docker compose -f "${COMPOSE_FILE}" \
  --profile backup run --rm minio-mirror
run bash -c "mkdir -p '${BACKUP_DIR}' && date -u +%Y-%m-%dT%H:%M:%SZ > '${BACKUP_DIR}/last-backup.txt'"

echo "backup complete (${BACKUP_TYPE}); MinIO mirror in ${BACKUP_DIR}/minio"

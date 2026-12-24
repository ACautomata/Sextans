#!/usr/bin/env bash
# Restores PostgreSQL to a point in time with pgBackRest and restores MinIO buckets.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${ROOT_DIR}/docker-compose.yml"
BACKUP_DIR="${BACKUP_DIR:-${ROOT_DIR}/backups}"
SNAPSHOT_PARENT="${SNAPSHOT_PARENT:-${ROOT_DIR}/restore-snapshots}"
TARGET_TIME=""
DRY_RUN=0
VERIFY_REPORT=""
VERIFY_TASK_ID="${SMOKE_TASK_ID:-}"
VERIFY_EVIDENCE=""
VERIFY_CONTINUED="false"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"
PG_READY_TIMEOUT="${PG_READY_TIMEOUT:-300}"
PG_READY_INTERVAL="${PG_READY_INTERVAL:-2}"
REDIS_READY_TIMEOUT="${REDIS_READY_TIMEOUT:-60}"
REDIS_READY_INTERVAL="${REDIS_READY_INTERVAL:-2}"
SEXTANS_VERSION="${SEXTANS_VERSION:-$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")}"
export SEXTANS_VERSION
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sextans}"

APP_SERVICES=(
  web
  control-plane
  control-plane-consumer
  control-plane-outbox-relay
  control-plane-celery-worker
  collaboration
  agent-runtime
  knowledge
  knowledge-ingest
  compound-library
  molecule-properties
  formulation-rules
  experiment-templates
  memory
  operations-exporter
)

usage() {
  cat <<'EOF'
Usage: restore.sh [--target-time ISO8601] [--backup-dir DIR] [--dry-run]

Validates the pgBackRest backup and target time before stopping anything.
Then stops application services, PostgreSQL and Redis, snapshots pgdata and
Redis data, runs pgBackRest restore (--type=time with --target-time for PITR,
or the latest backup otherwise), clears stale Redis streams, restores MinIO
buckets from BACKUP_DIR/minio, restarts the stack and waits for health checks.
If the restore fails or PostgreSQL does not become ready before the timeout,
the pgdata and Redis snapshots are restored and the previous stack is started.
See deploy/backup/restore-drill.md for the drill procedure.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --target-time) TARGET_TIME="$2"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --verify-task-id) VERIFY_TASK_ID="$2"; shift 2 ;;
    --verify-evidence) VERIFY_EVIDENCE="$2"; shift 2 ;;
    --verify-report) VERIFY_REPORT="$2"; shift 2 ;;
    --verify-continued-work) VERIFY_CONTINUED="true"; shift ;;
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

SNAPSHOT_ID="$(date -u +%Y%m%dT%H%M%SZ)"
SNAPSHOT_DIR="${SNAPSHOT_DIR:-${SNAPSHOT_PARENT}/${SNAPSHOT_ID}}"

validate_restore() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] docker compose -f %s run --rm --no-deps --user postgres --entrypoint pgbackrest postgres --stanza=sextans --output=json info | python3 %s/deploy/backup/restore_validation.py --target-time %s\n' \
      "${COMPOSE_FILE}" "${ROOT_DIR}" "${TARGET_TIME}"
    return 0
  fi
  local info_json
  python3 "${ROOT_DIR}/deploy/backup/manifest.py" verify --backup-dir "${BACKUP_DIR}"
  info_json="$(docker compose -f "${COMPOSE_FILE}" run --rm --no-deps --user postgres \
    --entrypoint pgbackrest postgres --stanza=sextans --log-level-console=warn \
    --output=json info)"
  printf '%s' "${info_json}" | python3 "${ROOT_DIR}/deploy/backup/restore_validation.py" \
    --target-time "${TARGET_TIME}"
}

snapshot_pgdata() {
  run docker compose -f "${COMPOSE_FILE}" run --rm --no-deps --user postgres \
    -v "${SNAPSHOT_DIR}:/snapshot" --entrypoint tar postgres \
    -czf /snapshot/pgdata.tar.gz -C /var/lib/postgresql/data .
}

restore_pgdata_snapshot() {
  run docker compose -f "${COMPOSE_FILE}" run --rm --no-deps --user postgres \
    -v "${SNAPSHOT_DIR}:/snapshot:ro" --entrypoint sh postgres -c \
    "find /var/lib/postgresql/data -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -xzf /snapshot/pgdata.tar.gz -C /var/lib/postgresql/data"
}

snapshot_redis() {
  run docker compose -f "${COMPOSE_FILE}" cp redis:/data/. "${SNAPSHOT_DIR}/redis"
}

restore_redis_snapshot() {
  run docker compose -f "${COMPOSE_FILE}" cp "${SNAPSHOT_DIR}/redis/." redis:/data
}

wait_for_postgres() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] wait for postgres pg_isready (timeout %ss, interval %ss)\n' \
      "${PG_READY_TIMEOUT}" "${PG_READY_INTERVAL}"
    return 0
  fi
  local deadline=$((SECONDS + PG_READY_TIMEOUT))
  while ! docker compose -f "${COMPOSE_FILE}" exec -T postgres \
    sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "postgres did not become ready within ${PG_READY_TIMEOUT}s" >&2
      return 1
    fi
    sleep "${PG_READY_INTERVAL}"
  done
}

wait_for_redis() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] wait for redis redis-cli ping (timeout %ss, interval %ss)\n' \
      "${REDIS_READY_TIMEOUT}" "${REDIS_READY_INTERVAL}"
    return 0
  fi
  local deadline=$((SECONDS + REDIS_READY_TIMEOUT))
  while ! docker compose -f "${COMPOSE_FILE}" exec -T redis \
    redis-cli ping >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "redis did not become ready within ${REDIS_READY_TIMEOUT}s" >&2
      return 1
    fi
    sleep "${REDIS_READY_INTERVAL}"
  done
}

preserve_diagnostics() {
  local directory="${DIAGNOSTIC_DIR:-${BACKUP_DIR}/restore-diagnostics/${SNAPSHOT_ID}}"
  mkdir -p "${directory}"
  docker compose -f "${COMPOSE_FILE}" ps --all > "${directory}/compose-ps.txt" 2>&1 || true
  docker compose -f "${COMPOSE_FILE}" logs --no-color --tail=1000 > "${directory}/compose-logs.txt" 2>&1 || true
  printf 'snapshot=%s\nbackup=%s\ntarget=%s\n' "${SNAPSHOT_DIR}" "${BACKUP_DIR}" "${TARGET_TIME}" > "${directory}/context.txt"
  echo "diagnostics preserved in ${directory}" >&2
}

rollback_restore() {
  preserve_diagnostics
  echo "$1; rolling back to pre-restore snapshot ${SNAPSHOT_DIR}" >&2
  run docker compose -f "${COMPOSE_FILE}" stop "${APP_SERVICES[@]}" || true
  run docker compose -f "${COMPOSE_FILE}" stop postgres || true
  run docker compose -f "${COMPOSE_FILE}" stop redis || true
  restore_pgdata_snapshot
  restore_redis_snapshot
  run docker compose -f "${COMPOSE_FILE}" up -d --no-build
  exit 1
}

# Preflight: both the target time and the available backups are checked while
# the stack is still running so a bad request never stops services.
validate_restore

run docker compose -f "${COMPOSE_FILE}" stop "${APP_SERVICES[@]}"
run docker compose -f "${COMPOSE_FILE}" stop postgres
run docker compose -f "${COMPOSE_FILE}" stop redis

run mkdir -p "${SNAPSHOT_DIR}/redis"
if ! snapshot_pgdata; then
  echo "failed to snapshot pgdata; restarting the stopped stack" >&2
  run docker compose -f "${COMPOSE_FILE}" up -d --no-build
  exit 1
fi
if ! snapshot_redis; then
  echo "failed to snapshot redis; restarting the stopped stack" >&2
  run docker compose -f "${COMPOSE_FILE}" up -d --no-build
  exit 1
fi

if [ -n "${TARGET_TIME}" ]; then
  if ! run docker compose -f "${COMPOSE_FILE}" run --rm --no-deps --user postgres \
    --entrypoint pgbackrest postgres \
    --stanza=sextans --type=time --target="${TARGET_TIME}" --target-action=promote \
    --delta --log-level-console=info restore; then
    rollback_restore "pgbackrest restore failed"
  fi
else
  if ! run docker compose -f "${COMPOSE_FILE}" run --rm --no-deps --user postgres \
    --entrypoint pgbackrest postgres \
    --stanza=sextans --type=default --target-action=promote \
    --delta --log-level-console=info restore; then
    rollback_restore "pgbackrest restore failed"
  fi
fi

run docker compose -f "${COMPOSE_FILE}" start postgres
if ! wait_for_postgres; then
  rollback_restore "postgres readiness check failed"
fi

run docker compose -f "${COMPOSE_FILE}" start redis
if ! wait_for_redis; then
  rollback_restore "redis readiness check failed"
fi
# Redis holds transient streams/broker state; discard entries produced after
# the restored point so consumers do not replay them onto the rolled-back DB.
run docker compose -f "${COMPOSE_FILE}" exec -T redis redis-cli FLUSHALL

if ! run env BACKUP_DIR="${BACKUP_DIR}" docker compose -f "${COMPOSE_FILE}" \
  --profile backup run --rm minio-restore; then
  rollback_restore "minio restore failed"
fi
run docker compose -f "${COMPOSE_FILE}" up -d --no-build
if ! run python3 "${ROOT_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"; then
  rollback_restore "health check failed after restore"
fi

if [ -n "${VERIFY_TASK_ID}" ]; then
  if [ -z "${VERIFY_REPORT}" ]; then
    rollback_restore "--verify-report is required with --verify-task-id"
  fi
  if ! run env VERIFY_CONTINUED_WORK="${VERIFY_CONTINUED}" VERIFY_CONTINUED_EVIDENCE="${VERIFY_CONTINUED_EVIDENCE:-${VERIFY_REPORT%.json}-continued.json}" python3 "${ROOT_DIR}/deploy/backup/verify_recovery.py" \
    --task-id "${VERIFY_TASK_ID}" --compose-file "${COMPOSE_FILE}" \
    --project "${COMPOSE_PROJECT_NAME}" --verify-report "${VERIFY_REPORT}" \
    ${VERIFY_EVIDENCE:+--evidence "${VERIFY_EVIDENCE}"}; then
    rollback_restore "public recovery or consumer verification failed"
  fi
fi

echo "restore complete; container health is not a substitute for public recovery verification"

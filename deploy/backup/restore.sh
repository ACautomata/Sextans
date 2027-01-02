#!/usr/bin/env bash
# Restores PostgreSQL to a point in time with pgBackRest and restores MinIO buckets.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"
export COMPOSE_FILE
export COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$(dirname "${COMPOSE_FILE}")/.env}"
BACKUP_DIR="${BACKUP_DIR:-${ROOT_DIR}/backups}"
SNAPSHOT_PARENT="${SNAPSHOT_PARENT:-${ROOT_DIR}/restore-snapshots}"
SNAPSHOT_RETENTION_COUNT="${SNAPSHOT_RETENTION_COUNT:-3}"
SNAPSHOT_RETENTION_DAYS="${SNAPSHOT_RETENTION_DAYS:-30}"
SNAPSHOT_MIN_FREE_MB="${SNAPSHOT_MIN_FREE_MB:-1024}"
TARGET_TIME=""
DRY_RUN=0
VERIFY_REPORT=""
VERIFY_TASK_ID="${SMOKE_TASK_ID:-}"
VERIFY_EVIDENCE=""
VERIFY_CONTINUED="false"
PG_BACKUP_LABEL=""
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"
PG_READY_TIMEOUT="${PG_READY_TIMEOUT:-300}"
PG_READY_INTERVAL="${PG_READY_INTERVAL:-2}"
REDIS_READY_TIMEOUT="${REDIS_READY_TIMEOUT:-60}"
REDIS_READY_INTERVAL="${REDIS_READY_INTERVAL:-2}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sextans}"

MCP_MIGRATION_SERVICES=(compound-library molecule-properties knowledge formulation-rules experiment-templates numerics planning)

APP_SERVICES=(
  admin
  web
  control-plane
  control-plane-consumer
  control-plane-celery-beat
  control-plane-celery-worker
  collaboration
  agent-runtime
  knowledge
  knowledge-ingest
  compound-library
  molecule-properties
  formulation-rules
  experiment-templates
  numerics
  planning
  solver-worker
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
On success, snapshots beyond the retention policy are pruned inside
SNAPSHOT_PARENT: keep the newest SNAPSHOT_RETENTION_COUNT (default 3) and
snapshots younger than SNAPSHOT_RETENTION_DAYS (default 30) days. Failed or
rolled-back snapshots are kept and marked with .keep; snapshots being written,
incomplete or marked with .keep are never removed. Preflight requires at least
SNAPSHOT_MIN_FREE_MB (default 1024) MB free for the snapshot.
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

compose() { docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" "$@"; }
compose_with_backup_env() { BACKUP_DIR="${BACKUP_DIR}" compose "$@"; }

resolve_version() {
  if [ -n "${SEXTANS_VERSION:-}" ]; then
    printf '%s' "${SEXTANS_VERSION}"
  elif [ "${DRY_RUN}" -eq 0 ] && [ -f "${COMPOSE_ENV_FILES}" ]; then
    docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" config --images | python3 -c 'import sys; versions = {line.strip().rsplit(":", 1)[1] for line in sys.stdin if line.startswith("sextans-") and ":" in line}; assert len(versions) <= 1, f"inconsistent Sextans image versions: {sorted(versions)}"; print(next(iter(versions), ""))'
  fi
}

SEXTANS_VERSION="$(resolve_version)"
SEXTANS_VERSION="${SEXTANS_VERSION:-$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")}"
export SEXTANS_VERSION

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
    printf '[dry-run] docker compose -p %s -f %s run --rm --no-deps --user postgres --entrypoint pgbackrest postgres --stanza=sextans --output=json info | python3 %s/deploy/backup/restore_validation.py --target-time %s --backup-label %s\n' \
      "${COMPOSE_PROJECT_NAME}" "${COMPOSE_FILE}" "${ROOT_DIR}" "${TARGET_TIME}" "${BACKUP_DIR}/backup-manifest.json:postgres_backup_label"
    return 0
  fi
  local info_json
  manifest_json="$(python3 "${ROOT_DIR}/deploy/backup/manifest.py" show --backup-dir "${BACKUP_DIR}")"
  PG_BACKUP_LABEL="$(printf '%s' "${manifest_json}" | python3 -c     'import json,sys; print(json.load(sys.stdin)["postgres_backup_label"])')"
  info_json="$(compose run --pull never --rm --no-deps --user postgres \
    --entrypoint pgbackrest postgres --stanza=sextans --log-level-console=warn \
    --output=json info)"
  printf '%s' "${info_json}" | python3 "${ROOT_DIR}/deploy/backup/restore_validation.py" \
    --target-time "${TARGET_TIME}" --backup-label "${PG_BACKUP_LABEL}"
}

prepare_snapshot_dir() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] install -d -m 0700 %s\n' "${SNAPSHOT_DIR}"
    printf '[dry-run] mark %s/.in-progress\n' "${SNAPSHOT_DIR}"
    return 0
  fi
  if ! ( umask 077; mkdir -p "${SNAPSHOT_DIR}" ); then
    echo "failed to create snapshot directory ${SNAPSHOT_DIR}" >&2
    return 1
  fi
  if ! chmod 0700 "${SNAPSHOT_DIR}"; then
    echo "failed to restrict snapshot directory permissions ${SNAPSHOT_DIR}" >&2
    return 1
  fi
  if ! ( umask 077; : > "${SNAPSHOT_DIR}/.in-progress" ); then
    echo "failed to mark snapshot directory in progress ${SNAPSHOT_DIR}" >&2
    return 1
  fi
}

validate_snapshot_settings() {
  local name value
  for name in SNAPSHOT_RETENTION_COUNT SNAPSHOT_RETENTION_DAYS SNAPSHOT_MIN_FREE_MB; do
    value="${!name}"
    case "${value}" in
      ''|*[!0-9]*)
        echo "invalid ${name}: ${value} (expected a non-negative integer)" >&2
        return 1
        ;;
    esac
  done
  if [ -z "${SNAPSHOT_PARENT//[[:space:]]/}" ] || [ "${SNAPSHOT_PARENT}" = "/" ]; then
    echo "invalid SNAPSHOT_PARENT: ${SNAPSHOT_PARENT} (must not be empty or the filesystem root)" >&2
    return 1
  fi
  if [ "${SNAPSHOT_DIR}" = "/" ]; then
    echo "invalid SNAPSHOT_DIR: ${SNAPSHOT_DIR} (must not be the filesystem root)" >&2
    return 1
  fi
}

nearest_existing_snapshot_path() {
  local probe="${SNAPSHOT_DIR:-${SNAPSHOT_PARENT}}"
  while [ -n "${probe}" ] && [ "${probe}" != "/" ] && [ ! -e "${probe}" ]; do
    probe="$(dirname "${probe}")"
  done
  if [ -z "${probe}" ]; then
    probe="/"
  fi
  printf '%s' "${probe}"
}

check_snapshot_disk_space() {
  local probe available_kb required_kb
  probe="$(nearest_existing_snapshot_path)"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] check snapshot disk space at %s: require at least %s MB free\n' \
      "${probe}" "${SNAPSHOT_MIN_FREE_MB}"
    return 0
  fi
  if ! available_kb="$(df -Pk "${probe}" 2>/dev/null | awk 'NR==2 {print $4}')"; then
    echo "warning: could not determine free disk space for snapshots at ${probe}" >&2
    return 0
  fi
  case "${available_kb}" in
    ''|*[!0-9]*)
      echo "warning: could not determine free disk space for snapshots at ${probe}" >&2
      return 0
      ;;
  esac
  required_kb=$((SNAPSHOT_MIN_FREE_MB * 1024))
  if [ "${available_kb}" -lt "${required_kb}" ]; then
    echo "insufficient disk space for restore snapshot: $((available_kb / 1024)) MB available at ${probe}, need at least ${SNAPSHOT_MIN_FREE_MB} MB; free disk space or lower SNAPSHOT_MIN_FREE_MB" >&2
    return 1
  fi
  return 0
}

mark_snapshot_keep() {
  local reason="$1"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] write %s/.keep (%s)\n' "${SNAPSHOT_DIR}" "${reason}"
    return 0
  fi
  if [ -d "${SNAPSHOT_DIR}" ]; then
    if ! ( umask 077; printf '%s\n' "${reason}" > "${SNAPSHOT_DIR}/.keep" ); then
      echo "warning: failed to mark snapshot ${SNAPSHOT_DIR} as kept" >&2
    fi
  fi
}

clear_snapshot_write_marker() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] rm -f %s/.in-progress\n' "${SNAPSHOT_DIR}"
    return 0
  fi
  rm -f "${SNAPSHOT_DIR}/.in-progress"
}

prune_snapshots() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] python3 %s/deploy/backup/prune_snapshots.py prune --snapshot-parent %s --keep-dir %s --retention-count %s --retention-days %s --dry-run\n' \
      "${ROOT_DIR}" "${SNAPSHOT_PARENT}" "${SNAPSHOT_DIR}" "${SNAPSHOT_RETENTION_COUNT}" "${SNAPSHOT_RETENTION_DAYS}"
    return 0
  fi
  if ! python3 "${ROOT_DIR}/deploy/backup/prune_snapshots.py" prune \
    --snapshot-parent "${SNAPSHOT_PARENT}" \
    --keep-dir "${SNAPSHOT_DIR}" \
    --retention-count "${SNAPSHOT_RETENTION_COUNT}" \
    --retention-days "${SNAPSHOT_RETENTION_DAYS}"; then
    echo "warning: snapshot retention cleanup failed; restore itself succeeded" >&2
  fi
}

verify_pgdata_snapshot() {
  local archive="$1"
  [ -s "${archive}" ] || return 1
  compose run -T --pull never --rm --no-deps --user postgres \
    --entrypoint tar postgres -tzf - < "${archive}" > /dev/null
}

# The host caller owns the archive: the container only reads pgdata as postgres
# and streams the archive to stdout, so snapshotting does not depend on the
# container uid being able to write the host snapshot directory.
snapshot_pgdata() {
  local archive="${SNAPSHOT_DIR}/pgdata.tar.gz"
  local partial="${archive}.partial"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] docker compose -p %s -f %s run -T --pull never --rm --no-deps --user postgres --entrypoint tar postgres -czf - -C /var/lib/postgresql/data . > %s\n' \
      "${COMPOSE_PROJECT_NAME}" "${COMPOSE_FILE}" "${partial}"
    printf '[dry-run] docker compose -p %s -f %s run -T --pull never --rm --no-deps --user postgres --entrypoint tar postgres -tzf - < %s > /dev/null\n' \
      "${COMPOSE_PROJECT_NAME}" "${COMPOSE_FILE}" "${partial}"
    printf '[dry-run] mv -f %s %s\n' "${partial}" "${archive}"
    return 0
  fi
  rm -f "${partial}"
  if ! ( umask 077; compose run -T --pull never --rm --no-deps --user postgres \
    --entrypoint tar postgres -czf - -C /var/lib/postgresql/data . > "${partial}" ); then
    rm -f "${partial}"
    echo "pgdata snapshot failed: could not archive /var/lib/postgresql/data to ${archive}" >&2
    return 1
  fi
  if ! verify_pgdata_snapshot "${partial}"; then
    rm -f "${partial}"
    echo "pgdata snapshot failed: archive verification failed for ${archive}" >&2
    return 1
  fi
  mv -f "${partial}" "${archive}"
}

restore_pgdata_snapshot() {
  local archive="${SNAPSHOT_DIR}/pgdata.tar.gz"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] docker compose -p %s -f %s run -T --pull never --rm --no-deps --user postgres --entrypoint tar postgres -tzf - < %s > /dev/null\n' \
      "${COMPOSE_PROJECT_NAME}" "${COMPOSE_FILE}" "${archive}"
    printf '[dry-run] docker compose -p %s -f %s run -T --pull never --rm --no-deps --user postgres --entrypoint sh postgres -c "find /var/lib/postgresql/data -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -xzf - -C /var/lib/postgresql/data" < %s\n' \
      "${COMPOSE_PROJECT_NAME}" "${COMPOSE_FILE}" "${archive}"
    return 0
  fi
  if [ ! -r "${archive}" ]; then
    echo "cannot restore pgdata snapshot: missing or unreadable archive ${archive}" >&2
    return 1
  fi
  if ! verify_pgdata_snapshot "${archive}"; then
    echo "cannot restore pgdata snapshot: archive failed readability verification ${archive}" >&2
    return 1
  fi
  compose run -T --pull never --rm --no-deps --user postgres --entrypoint sh postgres -c \
    "find /var/lib/postgresql/data -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -xzf - -C /var/lib/postgresql/data" < "${archive}"
}

snapshot_redis() {
  # Use the project's named volume, not compose cp against an anonymous mount.
  run compose run --pull never --rm --no-deps     -v "${SNAPSHOT_DIR}:/snapshot" --entrypoint tar redis     -czf /snapshot/redis.tar.gz -C /data .
}

restore_redis_snapshot() {
  run compose run --pull never --rm --no-deps     -v "${SNAPSHOT_DIR}:/snapshot:ro" --entrypoint sh redis -c     "find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -xzf /snapshot/redis.tar.gz -C /data"
}

wait_for_postgres() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] wait for postgres pg_isready (timeout %ss, interval %ss)\n' \
      "${PG_READY_TIMEOUT}" "${PG_READY_INTERVAL}"
    return 0
  fi
  local deadline=$((SECONDS + PG_READY_TIMEOUT))
  while ! compose exec -T postgres \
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
  while ! compose exec -T redis \
    redis-cli ping >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "redis did not become ready within ${REDIS_READY_TIMEOUT}s" >&2
      return 1
    fi
    sleep "${REDIS_READY_INTERVAL}"
  done
}

preserve_diagnostics() {
  local directory="${DIAGNOSTIC_DIR:-${SNAPSHOT_PARENT}/restore-diagnostics/${SNAPSHOT_ID}}"
  mkdir -p "${directory}"
  compose ps --all > "${directory}/compose-ps.txt" 2>&1 || true
  compose logs --no-color --tail=1000 > "${directory}/compose-logs.txt" 2>&1 || true
  printf 'snapshot=%s\nbackup=%s\ntarget=%s\n' "${SNAPSHOT_DIR}" "${BACKUP_DIR}" "${TARGET_TIME}" > "${directory}/context.txt"
  echo "diagnostics preserved in ${directory}" >&2
}

rollback_restore() {
  mark_snapshot_keep "rollback: $1"
  clear_snapshot_write_marker
  preserve_diagnostics
  echo "$1; rolling back to pre-restore snapshot ${SNAPSHOT_DIR}" >&2
  run compose stop "${APP_SERVICES[@]}" || true
  run compose stop postgres || true
  run compose stop redis || true
  if ! restore_pgdata_snapshot; then
    echo "rollback aborted: pgdata snapshot ${SNAPSHOT_DIR}/pgdata.tar.gz could not be restored; see error above" >&2
    exit 1
  fi
  restore_redis_snapshot
  run compose up -d --no-build --pull never
  exit 1
}

# Preflight: retention settings, target time, available backups and snapshot disk
# space are checked while the stack is still running so a bad request never stops services.
if ! validate_snapshot_settings; then
  exit 2
fi
validate_restore
if ! check_snapshot_disk_space; then
  exit 1
fi

run compose stop "${APP_SERVICES[@]}"
run compose stop postgres
run compose stop redis

if ! prepare_snapshot_dir; then
  echo "failed to prepare snapshot directory ${SNAPSHOT_DIR}; restarting the stopped stack" >&2
  run compose up -d --no-build --pull never
  exit 1
fi
if ! snapshot_pgdata; then
  mark_snapshot_keep "pgdata snapshot failed"
  clear_snapshot_write_marker
  echo "failed to snapshot pgdata; restarting the stopped stack" >&2
  run compose up -d --no-build --pull never
  exit 1
fi
if ! snapshot_redis; then
  mark_snapshot_keep "redis snapshot failed"
  clear_snapshot_write_marker
  echo "failed to snapshot redis; restarting the stopped stack" >&2
  run compose up -d --no-build --pull never
  exit 1
fi
clear_snapshot_write_marker

if [ -n "${TARGET_TIME}" ]; then
  if ! run compose run --pull never --rm --no-deps --user postgres \
    --entrypoint pgbackrest postgres \
    --stanza=sextans --set="${PG_BACKUP_LABEL}" --type=time --target="${TARGET_TIME}" --target-action=promote \
    --delta --log-level-console=info restore; then
    rollback_restore "pgbackrest restore failed"
  fi
else
  if ! run compose run --pull never --rm --no-deps --user postgres \
    --entrypoint pgbackrest postgres \
    --stanza=sextans --set="${PG_BACKUP_LABEL}" --type=immediate --target-action=promote \
    --delta --log-level-console=info restore; then
    rollback_restore "pgbackrest restore failed"
  fi
fi

run compose start postgres
if ! wait_for_postgres; then
  rollback_restore "postgres readiness check failed"
fi

# Restore the schemas and provisioning expected by the sealed package before
# any writer starts. Existing role passwords are never changed.
if ! run compose exec -T postgres sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1' \
  < "${ROOT_DIR}/deploy/compose/initdb/03-existing-database-provisioning.sql"; then
  rollback_restore "database provisioning failed after restore"
fi
if ! run compose exec -T postgres sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1' \
  < "${ROOT_DIR}/deploy/compose/initdb/04-mcp-databases.sql"; then
  rollback_restore "MCP database provisioning failed after restore"
fi
if ! run compose run --pull never --rm --no-deps --entrypoint sh control-plane \
  -c "python manage.py migrate --database=default --noinput && python manage.py migrate --database=session --noinput"; then
  rollback_restore "control-plane migration failed after restore"
fi
for service in "${MCP_MIGRATION_SERVICES[@]}"; do
  if ! run compose run --pull never --rm --no-deps --entrypoint "" "${service}" \
    alembic upgrade head; then
    rollback_restore "${service} migration failed after restore"
  fi
done
run compose start redis
if ! wait_for_redis; then
  rollback_restore "redis readiness check failed"
fi
# Redis holds transient streams/broker state; discard entries produced after
# the restored point so consumers do not replay them onto the rolled-back DB.
run compose exec -T redis redis-cli FLUSHALL

if ! run compose_with_backup_env \
  --profile backup run --pull never --rm minio-restore; then
  rollback_restore "minio restore failed"
fi
if ! run compose_with_backup_env --profile operations run --pull never --rm --no-deps \
  -v "${BACKUP_DIR}/backup-manifest.json:/backup/backup-manifest.json:ro" \
  --entrypoint python operations /workspace/operations/verify_restore.py; then
  rollback_restore "restored MinIO object verification failed"
fi
if ! run compose up -d --no-build --pull never; then
  rollback_restore "application startup failed after restore"
fi
if ! run python3 "${ROOT_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"; then
  rollback_restore "health check failed after restore"
fi

if [ -n "${VERIFY_TASK_ID}" ]; then
  if [ -z "${VERIFY_REPORT}" ]; then
    rollback_restore "--verify-report is required with --verify-task-id"
  fi
  verify_args=(
    --task-id "${VERIFY_TASK_ID}" --compose-file "${COMPOSE_FILE}"
    --project "${COMPOSE_PROJECT_NAME}" --verify-report "${VERIFY_REPORT}"
  )
  if [ -n "${VERIFY_EVIDENCE}" ]; then
    verify_args+=(--evidence "${VERIFY_EVIDENCE}")
  fi
  if ! run env PYTHONPATH="${ROOT_DIR}/deploy${PYTHONPATH:+:${PYTHONPATH}}" \
    VERIFY_CONTINUED_WORK="${VERIFY_CONTINUED}" \
    VERIFY_CONTINUED_EVIDENCE="${VERIFY_CONTINUED_EVIDENCE:-${VERIFY_REPORT%.json}-continued.json}" \
    python3 "${ROOT_DIR}/deploy/backup/verify_recovery.py" "${verify_args[@]}"; then
    rollback_restore "public recovery or consumer verification failed"
  fi
fi

prune_snapshots
echo "restore complete; container health is not a substitute for public recovery verification"

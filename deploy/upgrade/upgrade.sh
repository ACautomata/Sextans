#!/usr/bin/env bash
# Upgrades a running Sextans deployment from an offline package:
# verify version/changelog -> backup -> load images -> migrate in dependency order
# -> rolling restart -> health checks -> smoke verification.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-${ROOT_DIR}/docker-compose.yml}"
export COMPOSE_FILE
export COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$(dirname "${COMPOSE_FILE}")/.env}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sextans}"
PACKAGE=""
DRY_RUN=0
SKIP_BACKUP=0
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"

MCP_MIGRATION_SERVICES=(compound-library molecule-properties knowledge formulation-rules experiment-templates memory)
ROLLING_ORDER=(
  compound-library
  molecule-properties
  knowledge
  formulation-rules
  experiment-templates
  memory
  control-plane
  collaboration
  agent-runtime
  control-plane-consumer
  control-plane-outbox-relay
  control-plane-celery-beat
  control-plane-celery-worker
  knowledge-ingest
  web
  operations-exporter
)

usage() {
  cat <<'EOF'
Usage: upgrade.sh --package <dir|sextans-offline-x.y.z.tar.gz> [--dry-run] [--skip-backup]

Migrations are expected to be backward compatible (add column / dual write /
switch / drop later), so rollback only needs the previous image package unless
data must be restored from a backup (see deploy/backup/restore.sh).
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --package) PACKAGE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --skip-backup) SKIP_BACKUP=1; shift ;;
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

CURRENT_VERSION="$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")"
TARGET_VERSION="$(tr -d '[:space:]' < "${PKG}/VERSION")"

run python3 "${ROOT_DIR}/deploy/offline/versioning.py" compare "${CURRENT_VERSION}" "${TARGET_VERSION}"
run python3 "${ROOT_DIR}/deploy/offline/versioning.py" check-changelog "${TARGET_VERSION}" "${PKG}/CHANGELOG.md"
run python3 "${PKG}/deploy/offline/manifest.py" verify --directory "${PKG}"

if [ "$SKIP_BACKUP" -eq 0 ]; then
  run "${ROOT_DIR}/deploy/backup/backup.sh" --type full
fi

run docker load -i "${PKG}/images.tar"
export SEXTANS_VERSION="${TARGET_VERSION}"
# DB migrations run before application code switches over.
if [ "$DRY_RUN" -eq 1 ]; then
  printf '[dry-run] apply 03-existing-database-provisioning.sql before migrations\n'
else
  docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" exec -T postgres sh -c \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1' \
    < "${PKG}/deploy/compose/initdb/03-existing-database-provisioning.sql"
fi
run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" run --pull never --rm --no-deps --entrypoint sh control-plane \
  -c "python manage.py migrate --database=default --noinput && python manage.py migrate --database=session --noinput"
for service in "${MCP_MIGRATION_SERVICES[@]}"; do
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" run --pull never --rm --no-deps --entrypoint "" "${service}" \
    alembic upgrade head
done

# Owner grants depend on both raw archive and memory tables; legacy databases
# do not have these objects until every migration above has completed.
if [ "$DRY_RUN" -eq 1 ]; then
  printf '[dry-run] apply 02-runtime-least-privilege.sql after all migrations\n'
else
  docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" exec -T postgres sh -c \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1' \
    < "${PKG}/deploy/compose/initdb/02-runtime-least-privilege.sql"
fi

# Rolling restart in dependency order (infrastructure stays up).
for service in "${ROLLING_ORDER[@]}"; do
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" up -d --no-build --pull never --no-deps "${service}"
done

run python3 "${ROOT_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"
run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" --profile operations run --pull never --rm --no-deps operations
run "${ROOT_DIR}/deploy/upgrade/smoke.sh"

echo "upgraded ${CURRENT_VERSION} -> ${TARGET_VERSION}"
echo "persist SEXTANS_VERSION=${TARGET_VERSION} in .env for future compose commands"

#!/usr/bin/env bash
# Installs the offline delivery package on an air-gapped host:
# verify checksums -> docker load -> compose up -d -> health checks.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PACKAGE=""
INSTALL_DIR="${SEXTANS_INSTALL_DIR:-}"
OVERRIDE_ENV=""
DRY_RUN=0
SKIP_HEALTH=0
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"

usage() {
  cat <<'EOF'
Usage: install.sh --package <dir|sextans-offline-x.y.z.tar.gz> [--install-dir DIR] [--env-file FILE] [--dry-run] [--skip-health]

Installs into a persistent directory (default: /opt/sextans/<version>) so the
compose file, bind-mounted config files and .env survive restarts and rebuilds.

Steps:
  1. verify SHA256SUMS and manifest.json checksums
  2. install the package into --install-dir (or SEXTANS_INSTALL_DIR)
  3. docker load -i images.tar
  4. create the Compose edge network with the declared COMPOSE_IP_RANGE that
     excludes the static WEB_EDGE_IP (validating any reused network), start
     infrastructure, wait for health, start minio-init, then run migrations
  5. compose up -d --no-build --pull never, then recreate web
  6. wait for all services to become healthy (deploy/offline/healthcheck.py)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --package) PACKAGE="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --env-file) OVERRIDE_ENV="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --skip-health) SKIP_HEALTH=1; shift ;;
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

STAGE_DIR=""
PKG="${PACKAGE}"
VERSION=""
if [ -d "${PACKAGE}" ]; then
  PKG="$(cd "${PACKAGE}" && pwd)"
  if [ -f "${PKG}/VERSION" ]; then
    VERSION="$(tr -d '[:space:]' < "${PKG}/VERSION")"
  fi
  VERSION="${VERSION:-${SEXTANS_VERSION:-0.1.0}}"
elif [ -f "${PACKAGE}" ]; then
  VERSION="$(basename "${PACKAGE%.tar.gz}" | sed -n 's/^sextans-offline-//p')"
  VERSION="${VERSION:-${SEXTANS_VERSION:-0.1.0}}"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] tar -xzf %s -C <staging-dir>\n' "${PACKAGE}"
    PKG="${PACKAGE%.tar.gz}"
  else
    STAGE_DIR="$(mktemp -d)"
    tar -xzf "${PACKAGE}" -C "${STAGE_DIR}"
    PKG="${STAGE_DIR}/$(basename "${PACKAGE%.tar.gz}")"
    VERSION="$(tr -d '[:space:]' < "${PKG}/VERSION")"
  fi
else
  echo "package not found: ${PACKAGE}" >&2
  exit 1
fi

export SEXTANS_VERSION="${VERSION}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sextans}"
if [ -z "${INSTALL_DIR}" ]; then
  INSTALL_DIR="/opt/sextans/${VERSION}"
fi
if [ -n "${OVERRIDE_ENV}" ] && [ ! -f "${OVERRIDE_ENV}" ]; then
  echo "environment override file not found: ${OVERRIDE_ENV}" >&2
  exit 1
fi
# Read-only preflight before anything is installed or started: validates
# COMPOSE_SUBNET / COMPOSE_IP_RANGE / WEB_EDGE_IP and reports Docker network, address-pool
# and host route conflicts with instructions for fixing .env.
PREFLIGHT_ARGS=(--package "${PKG}" --install-dir "${INSTALL_DIR}")
if [ -n "${OVERRIDE_ENV}" ]; then
  PREFLIGHT_ARGS+=(--env-file "${OVERRIDE_ENV}")
fi
python3 "${SCRIPT_DIR}/subnet_preflight.py" "${PREFLIGHT_ARGS[@]}"
printf 'Install directory: %s\n' "${INSTALL_DIR}"

cleanup() {
  if [ -n "${STAGE_DIR}" ] && [ -d "${STAGE_DIR}" ]; then
    rm -rf "${STAGE_DIR}"
  fi
}
trap cleanup EXIT

run bash -c "cd '${PKG}' && (command -v sha256sum >/dev/null 2>&1 && sha256sum -c SHA256SUMS || shasum -a 256 -c SHA256SUMS)"
run python3 "${PKG}/deploy/offline/manifest.py" verify --directory "${PKG}"

# The installed copy is persistent: compose bind mounts are resolved relative to
# docker-compose.yml, so it and deploy/ must remain after this script exits.
DEPLOY_DIR="${INSTALL_DIR}"
if [ "$DRY_RUN" -eq 1 ]; then
  printf '[dry-run] mkdir -p %s\n' "${INSTALL_DIR}"
  printf '[dry-run] cp -a %s/. %s/\n' "${PKG}" "${INSTALL_DIR}"
  printf '[dry-run] ensure %s/.env exists (preserve values; update SEXTANS_VERSION)\n' "${INSTALL_DIR}"
else
  mkdir -p "${INSTALL_DIR}"
  INSTALL_DIR="$(cd "${INSTALL_DIR}" && pwd)"
  DEPLOY_DIR="${INSTALL_DIR}"
  PKG_ABS="$(cd "${PKG}" && pwd)"
  if [ "${PKG_ABS}" != "${INSTALL_DIR}" ]; then
    cp -a "${PKG_ABS}/." "${INSTALL_DIR}/"
  fi
  ENV_FILE="${INSTALL_DIR}/.env"
  if [ ! -f "${ENV_FILE}" ] && [ -f "${INSTALL_DIR}/.env.example" ]; then
    cp "${INSTALL_DIR}/.env.example" "${ENV_FILE}"
  fi
  if [ -f "${ENV_FILE}" ]; then
    ENV_TMP="$(mktemp "${INSTALL_DIR}/.env.XXXXXX")"
    sed "s/^SEXTANS_VERSION=.*/SEXTANS_VERSION=${VERSION}/" "${ENV_FILE}" > "${ENV_TMP}"
    if ! grep -q '^SEXTANS_VERSION=' "${ENV_TMP}"; then
      printf '\nSEXTANS_VERSION=%s\n' "${VERSION}" >> "${ENV_TMP}"
    fi
    mv "${ENV_TMP}" "${ENV_FILE}"
    if [ -n "${OVERRIDE_ENV}" ]; then
      # Explicit deployment overrides are applied before any container starts.
      # Subsequent reinstalls keep the installed file unless overrides are supplied again.
      grep -v '^SEXTANS_VERSION=' "${OVERRIDE_ENV}" >> "${ENV_FILE}"
    fi
  fi
fi

run docker load -i "${DEPLOY_DIR}/images.tar"
SANDBOX_MAT_SCRIPT="${SCRIPT_DIR}/sandbox_materials.py"
if [ ! -f "${SANDBOX_MAT_SCRIPT}" ]; then
  SANDBOX_MAT_SCRIPT="${DEPLOY_DIR}/deploy/offline/sandbox_materials.py"
fi
if [ "$DRY_RUN" -eq 1 ]; then
  python3 "${SANDBOX_MAT_SCRIPT}" install \
    --package-dir "${PKG}" \
    --install-dir "${DEPLOY_DIR}" \
    --dry-run
else
  python3 "${SANDBOX_MAT_SCRIPT}" install \
    --package-dir "${DEPLOY_DIR}" \
    --install-dir "${DEPLOY_DIR}"
fi
export SEXTANS_VERSION="${VERSION}"
MCP_MIGRATION_SERVICES=(compound-library molecule-properties knowledge formulation-rules experiment-templates numerics planning)
# Docker assigns dynamic container addresses from the lowest free address in the
# edge subnet. Pre-create the Compose-owned edge network with an ip-range that
# excludes the static WEB_EDGE_IP so every infrastructure and application
# container gets an address outside it; web keeps the static address when the
# full stack starts below. Existing networks (reinstall) are reused unchanged.
RESERVATION_DEPLOY_DIR="${DEPLOY_DIR}/deploy"
if [ ! -f "${RESERVATION_DEPLOY_DIR}/upgrade/network_topology.py" ]; then
  RESERVATION_DEPLOY_DIR="${SCRIPT_DIR}/.."
fi
RESERVATION_COMPOSE="${DEPLOY_DIR}/docker-compose.yml"
if [ "$DRY_RUN" -eq 1 ] && [ ! -f "${RESERVATION_COMPOSE}" ]; then
  if [ -f "${PKG}/docker-compose.yml" ]; then
    RESERVATION_COMPOSE="${PKG}/docker-compose.yml"
  else
    RESERVATION_COMPOSE="${SCRIPT_DIR}/../../docker-compose.yml"
  fi
fi
reserve_edge_network() {
  local status=0 reservation="" network="" subnet="" ip_range="" address=""
  local reservation_env_file=""
  if [ "$DRY_RUN" -eq 1 ]; then
    reservation_env_file="${OVERRIDE_ENV}"
  elif [ -f "${DEPLOY_DIR}/.env" ]; then
    reservation_env_file="${DEPLOY_DIR}/.env"
  fi
  local -a reservation_args=(--compose "${RESERVATION_COMPOSE}")
  if [ -n "${reservation_env_file}" ]; then
    reservation_args+=(--env-file "${reservation_env_file}")
  fi
  reservation="$(PYTHONPATH="${RESERVATION_DEPLOY_DIR}${PYTHONPATH:+:${PYTHONPATH}}" \
    python3 -m upgrade.network_topology web-address "${reservation_args[@]}")" || status=$?
  case "${status}" in
    0) ;;
    4) return 0 ;;
    *)
      echo "install aborted: cannot resolve the static web address reservation; no container was started" >&2
      exit 1
      ;;
  esac
  read -r network subnet ip_range address <<< "${reservation}"
  if [ -z "${network}" ] || [ -z "${subnet}" ] || [ -z "${ip_range}" ] || [ -z "${address}" ]; then
    echo "install aborted: malformed web address reservation: ${reservation}" >&2
    exit 1
  fi
  # Keep Compose interpolation identical to the network/subnet/ip_range used
  # below, including when an older .env predates COMPOSE_IP_RANGE.
  export COMPOSE_SUBNET="${subnet}"
  export COMPOSE_IP_RANGE="${ip_range}"
  export WEB_EDGE_IP="${address}"
  # The admin portal nginx takes the next host address inside the same pinned
  # subnet, outside the dynamic range that excludes the workbench address.
  export ADMIN_EDGE_IP="${address%.*}.$(( ${address##*.} + 1 ))"
  local network_name="${COMPOSE_PROJECT_NAME}_${network}"
  if [ "$DRY_RUN" -eq 0 ] && docker network inspect "${network_name}" >/dev/null 2>&1; then
    local existing_ipam=""
    existing_ipam="$(docker network inspect "${network_name}" --format '{{json .IPAM.Config}}')"
    if ! PYTHONPATH="${RESERVATION_DEPLOY_DIR}${PYTHONPATH:+:${PYTHONPATH}}" \
      python3 -m upgrade.network_topology check-network-ipam \
        --network "${network_name}" \
        --ipam "${existing_ipam}" \
        --subnet "${subnet}" \
        --ip-range "${ip_range}"; then
      echo "install aborted: existing compose network ${network_name} does not match COMPOSE_SUBNET=${subnet} and COMPOSE_IP_RANGE=${ip_range}; remove it with 'docker network rm ${network_name}' (after stopping containers using it) or align ${DEPLOY_DIR}/.env, then rerun install" >&2
      exit 1
    fi
    echo "reusing existing compose network ${network_name} (${subnet}, dynamic range ${ip_range})"
    return 0
  fi
  run docker network create --driver bridge --subnet "${subnet}" --ip-range "${ip_range}" \
    --label "com.docker.compose.project=${COMPOSE_PROJECT_NAME}" \
    --label "com.docker.compose.network=${network}" \
    "${network_name}"
}
reserve_edge_network
# Raw archive tables must exist before derived search indexes. Owner grants are applied
# only after every schema exists, on both empty and already-provisioned hosts.
# minio-init needs a healthy minio, so it starts after the infrastructure health
# check below.
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c \
  "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" up -d --no-build --pull never --no-deps postgres redis minio-permissions minio"
if [ "$SKIP_HEALTH" -eq 0 ]; then
  run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && python3 deploy/offline/healthcheck.py --timeout '${HEALTH_TIMEOUT}' --services postgres,redis,minio"
fi
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c \
  "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" up -d --no-build --pull never --no-deps minio-init"
# A running PostgreSQL is not proof that its role/schema initialization ran.
# Empty bind mounts must stop installation before migrations conceal that failure.
for mounted_file in   /docker-entrypoint-initdb.d/01-schemas.sql   /docker-entrypoint-initdb.d/03-existing-database-provisioning.sql   /docker-entrypoint-initdb.d/04-mcp-databases.sql   /etc/pgbackrest/pgbackrest.conf; do
  run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c \
    "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" exec -T postgres test -f '${mounted_file}'"
done
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" exec -T postgres sh -c 'psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -v ON_ERROR_STOP=1' < '${DEPLOY_DIR}/deploy/compose/initdb/03-existing-database-provisioning.sql'"
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" exec -T postgres sh -c 'psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -v ON_ERROR_STOP=1' < '${DEPLOY_DIR}/deploy/compose/initdb/04-mcp-databases.sql'"
# PostgreSQL enables WAL archiving from first start. Create the pgBackRest
# stanza during installation so WAL does not accumulate on a fresh host while
# waiting for the first backup. stanza-create is idempotent.
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c \
  "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" exec -T -u postgres postgres pgbackrest --stanza=sextans stanza-create"
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c \
  "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" run --pull never --rm --no-deps --entrypoint sh control-plane -c 'python manage.py migrate --database=default --noinput && python manage.py migrate --database=session --noinput'"
for service in "${MCP_MIGRATION_SERVICES[@]}"; do
  run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c \
    "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" run --pull never --rm --no-deps --entrypoint '' '${service}' alembic upgrade head"
done
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" exec -T postgres sh -c 'psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -v ON_ERROR_STOP=1' < '${DEPLOY_DIR}/deploy/compose/initdb/02-runtime-least-privilege.sql'"
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" up -d --no-build --pull never"
# nginx resolves its control-plane upstream at startup; recreate web and admin
# after the full stack is up so they always resolve the current control-plane container.
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" up -d --no-build --pull never --no-deps --force-recreate web"
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" up -d --no-build --pull never --no-deps --force-recreate admin"
if [ "$SKIP_HEALTH" -eq 0 ]; then
  run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && python3 deploy/offline/healthcheck.py --timeout '${HEALTH_TIMEOUT}'"
fi
run env COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME}" SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && docker compose -p \"${COMPOSE_PROJECT_NAME}\" --profile operations run --pull never --rm --no-deps operations"

echo "Sextans installed into ${INSTALL_DIR}."
echo "Configuration: ${INSTALL_DIR}/.env"
echo "Web UI: http://localhost:8080"
echo "Admin:  http://localhost:${ADMIN_HOST_PORT:-8081}"
echo "API:    http://localhost:8000"

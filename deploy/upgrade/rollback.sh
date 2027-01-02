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
NETWORK_TOPOLOGY_REBUILT=0
TOPOLOGY_CHANGED=0
TOPOLOGY_REASON=""
EDGE_NETWORK=""
EDGE_SUBNET=""
EDGE_IP_RANGE=""
EDGE_ADDRESS=""
PREVIOUS_DEPLOY_DIR="${ROOT_DIR}/.sextans-previous-deploy"

ROLLBACK_ORDER=(
  operations-exporter
  admin
  web
  knowledge-ingest
  control-plane-celery-worker
  control-plane-celery-beat
  control-plane-consumer
  agent-runtime
  collaboration
  control-plane
  solver-worker
  planning
  numerics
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
    if [ "${NETWORK_TOPOLOGY_REBUILT}" -eq 1 ]; then
      cat >&2 <<EOF
The compose network topology changed: existing containers were stopped and removed with 'down --remove-orphans' using the previous deployment definitions before the target stack was started.
Named data volumes were preserved (no -v / --volumes). Services may be stopped or partially started until the rollback is re-run or ${CURRENT_VERSION} is re-applied; existing data stays in the named volumes.
EOF
    fi
  fi
}

compare_network_topology() {
  local module_deploy="${PKG}/deploy"
  if [ ! -f "${module_deploy}/upgrade/network_topology.py" ]; then
    module_deploy="${ROOT_DIR}/deploy"
  fi
  if [ ! -f "${module_deploy}/upgrade/network_topology.py" ]; then
    return 3
  fi
  PYTHONPATH="${module_deploy}${PYTHONPATH:+:${PYTHONPATH}}" \
    python3 -m upgrade.network_topology compare \
      --installed "${ROOT_DIR}/docker-compose.yml" \
      --target "${PKG}/docker-compose.yml" \
      --env-file "${ROOT_DIR}/.env"
}

resolve_edge_reservation() {
  local status=0 reservation="" network="" subnet="" ip_range="" address=""
  local module_deploy="${PKG}/deploy"
  if [ ! -f "${module_deploy}/upgrade/network_topology.py" ]; then
    module_deploy="${ROOT_DIR}/deploy"
  fi
  if [ ! -f "${module_deploy}/upgrade/network_topology.py" ]; then
    echo "refused: network_topology.py is unavailable in package and install; nothing was changed" >&2
    exit 1
  fi
  reservation="$(PYTHONPATH="${module_deploy}${PYTHONPATH:+:${PYTHONPATH}}" \
    python3 -m upgrade.network_topology web-address \
      --compose "${PKG}/docker-compose.yml" \
      --env-file "${ROOT_DIR}/.env")" || status=$?
  case "${status}" in
    0) ;;
    4) return 0 ;;
    *)
      echo "refused: cannot resolve the static web address reservation; nothing was changed" >&2
      exit 1
      ;;
  esac
  read -r network subnet ip_range address <<< "${reservation}"
  if [ -z "${network}" ] || [ -z "${subnet}" ] || [ -z "${ip_range}" ] || [ -z "${address}" ]; then
    echo "refused: malformed web address reservation: ${reservation}; nothing was changed" >&2
    exit 1
  fi
  EDGE_NETWORK="${network}"
  EDGE_SUBNET="${subnet}"
  EDGE_IP_RANGE="${ip_range}"
  EDGE_ADDRESS="${address}"
  # Compose interpolation must resolve to the same declared/effective range as
  # the pre-created network, including when an existing .env predates the key.
  export COMPOSE_SUBNET="${subnet}"
  export COMPOSE_IP_RANGE="${ip_range}"
  export WEB_EDGE_IP="${address}"
  export ADMIN_EDGE_IP="${address%.*}.$(( ${address##*.} + 1 ))"
}
create_edge_network() {
  if [ -z "${EDGE_NETWORK}" ]; then
    return 0
  fi
  local network_name="${COMPOSE_PROJECT_NAME}_${EDGE_NETWORK}"
  run docker network create --driver bridge --subnet "${EDGE_SUBNET}" --ip-range "${EDGE_IP_RANGE}" \
    --label "com.docker.compose.project=${COMPOSE_PROJECT_NAME}" \
    --label "com.docker.compose.network=${EDGE_NETWORK}" \
    "${network_name}"
}
trap finish EXIT

if ! run python3 "${PKG}/deploy/offline/manifest.py" verify --directory "${PKG}"; then
  echo "package verification failed: ${PACKAGE}; installed deployment definitions, .env and services were not changed" >&2
  exit 1
fi

# Compose cannot rewire changed network topology (IPAM subnet, network membership,
# static addresses) while containers are attached. Detect it before image load,
# then recreate the stack from the previous definitions after sync.
if [ -f "${ROOT_DIR}/.env" ] && [ -f "${PKG}/docker-compose.yml" ]; then
  topology_status=0
  topology_output="$(compare_network_topology 2>&1)" || topology_status=$?
  case "${topology_status}" in
    0) ;;
    10)
      TOPOLOGY_CHANGED=1
      TOPOLOGY_REASON="${topology_output}"
      echo "compose network topology changed: ${TOPOLOGY_REASON#network topology changed: }"
      ;;
    3)
      echo "rollback refused: network_topology.py is unavailable in package and install; nothing was changed" >&2
      exit 1
      ;;
    *)
      echo "rollback refused: cannot compare compose network topology; nothing was changed: ${topology_output}" >&2
      exit 1
      ;;
  esac
fi

if [ "${TOPOLOGY_CHANGED}" -eq 1 ]; then
  PREFLIGHT_SCRIPT=""
  if [ -f "${PKG}/deploy/offline/subnet_preflight.py" ]; then
    PREFLIGHT_SCRIPT="${PKG}/deploy/offline/subnet_preflight.py"
  elif [ -f "${ROOT_DIR}/deploy/offline/subnet_preflight.py" ]; then
    PREFLIGHT_SCRIPT="${ROOT_DIR}/deploy/offline/subnet_preflight.py"
  fi
  if [ -z "${PREFLIGHT_SCRIPT}" ]; then
    echo "rollback refused: subnet_preflight.py is unavailable in package and install; nothing was changed" >&2
    exit 1
  fi
  # Read-only check of target COMPOSE_SUBNET/COMPOSE_IP_RANGE/WEB_EDGE_IP; networks owned by
  # this COMPOSE_PROJECT_NAME will be recreated, so they are ignored here.
  if ! run python3 "${PREFLIGHT_SCRIPT}" --install-dir "${ROOT_DIR}" --ignore-project-networks; then
    echo "rollback refused: COMPOSE_SUBNET/COMPOSE_IP_RANGE/WEB_EDGE_IP preflight failed before changing any service; installed deployment definitions, .env and services were not changed" >&2
    exit 1
  fi
  resolve_edge_reservation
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

if [ "${TOPOLOGY_CHANGED}" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 0 ]; then
    NETWORK_TOPOLOGY_REBUILT=1
  fi
  echo "recreating compose networks for the changed topology: stopping existing containers with 'down --remove-orphans' (previous deployment definitions); named volumes are preserved"
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${PREVIOUS_DEPLOY_DIR}/docker-compose.yml" down --remove-orphans
  # Docker assigns dynamic container addresses from the lowest free address in
  # the edge subnet. Pre-create the Compose-owned edge network with an ip-range
  # that excludes the static WEB_EDGE_IP so every dynamically addressed
  # container starts outside it and web keeps its static address. minio-init
  # needs a healthy minio, so it starts after the infrastructure health check.
  create_edge_network
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" up -d --no-build --pull never --no-deps postgres redis minio-permissions minio
  run python3 "${ROOT_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}" --services postgres,redis,minio
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" up -d --no-build --pull never --no-deps minio-init
fi


# After a topology rebuild, web starts only after control-plane is recreated
# below so nginx resolves the current control-plane container at startup.
for service in "${ROLLBACK_ORDER[@]}"; do
  if [ "${TOPOLOGY_CHANGED}" -eq 1 ] && { [ "${service}" = "web" ] || [ "${service}" = "admin" ]; }; then
    continue
  fi
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" up -d --no-build --pull never --no-deps "${service}"
done

if [ "${TOPOLOGY_CHANGED}" -eq 1 ]; then
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" up -d --no-build --pull never --no-deps --force-recreate web
  run docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" up -d --no-build --pull never --no-deps --force-recreate admin
fi

run python3 "${ROOT_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"
run "${ROOT_DIR}/deploy/upgrade/smoke.sh"

echo "rolled back ${CURRENT_VERSION} -> ${TARGET_VERSION}"
echo "deployment definitions synchronized; SEXTANS_VERSION=${TARGET_VERSION} written to ${ROOT_DIR}/.env"
echo "production data volumes were not modified; if data must be restored, run deploy/backup/restore.sh --target-time <ISO8601>"
echo "previous deployment definitions saved in ${PREVIOUS_DEPLOY_DIR}"

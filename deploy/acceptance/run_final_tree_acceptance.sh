#!/usr/bin/env bash
# Privileged-environment acceptance for the final tree:
# build the offline package, install an isolated Compose project, create a
# deterministic delivery fixture through the public API, run a full backup,
# restore it with public/durable/continued-work verification, then run real E2E.
#
# This script never addresses the shared `sextans` project or other agents'
# projects/volumes. It requires a working Docker daemon, the Docker Compose
# plugin, and network access for the image build (or preloaded build cache).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STAMP="$(date -u +%Y%m%dt%H%M%Sz)"
PROJECT=""
WORK_DIR=""
VERSION=""
SMOKE_TIMEOUT="${SMOKE_TIMEOUT:-300}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-600}"
SKIP_E2E=0
INCLUDE_VLLM=0
DRY_RUN=0

usage() {
  cat <<'USAGE'
Usage: run_final_tree_acceptance.sh [OPTIONS]

Options:
  --project NAME         Isolated Compose project name. Default:
                         sextans-final-<UTC timestamp>-<pid>.
                         Shared projects (sextans, sextans124fresh11,
                         sextans126-acceptance) are refused.
  --work-dir DIR         Empty work/evidence directory. Default:
                         dist/final-acceptance/<UTC timestamp>-<pid>.
  --version VERSION      Offline package/image tag version (default: VERSION
                         file). Use a unique value to avoid replacing existing
                         local image tags during isolated acceptance.
  --smoke-timeout SEC    Delivery smoke timeout in seconds (default: 300).
  --health-timeout SEC   Install/restore health timeout (default: 600).
  --include-vllm         Also package the vLLM image.
  --skip-e2e             Skip the real Playwright E2E against the restored stack.
  --dry-run              Print the isolated project, ports, and planned steps
                         without contacting Docker or creating files.
  -h, --help             Show this help.

The script stops after printing the isolated project and evidence paths. It
never deletes the stack or volumes; inspect the evidence, then remove only
that isolated project with the printed `docker compose -p <project> down -v`
command. It never runs against the shared `sextans` project.
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --work-dir) WORK_DIR="$2"; shift 2 ;;
    --version) VERSION="$2"; shift 2 ;;
    --smoke-timeout) SMOKE_TIMEOUT="$2"; shift 2 ;;
    --health-timeout) HEALTH_TIMEOUT="$2"; shift 2 ;;
    --include-vllm) INCLUDE_VLLM=1; shift ;;
    --skip-e2e) SKIP_E2E=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ -z "${PROJECT}" ]; then
  PROJECT="sextans-final-${STAMP}-$$"
fi
case "${PROJECT}" in
  sextans|sextans124fresh11|sextans126-acceptance)
    echo "refusing shared or reserved Compose project: ${PROJECT}" >&2
    exit 2
    ;;
esac
if [[ ! "${PROJECT}" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
  echo "project must be a lowercase Compose project name: ${PROJECT}" >&2
  exit 2
fi

if [ -z "${WORK_DIR}" ]; then
  WORK_DIR="${ROOT_DIR}/dist/final-acceptance/${STAMP}-$$"
fi
if [ -e "${WORK_DIR}" ] && [ -n "$(ls -A "${WORK_DIR}" 2>/dev/null || true)" ]; then
  echo "work directory must be empty to preserve sealed evidence: ${WORK_DIR}" >&2
  exit 2
fi
INSTALL_DIR="${WORK_DIR}/install"
INSTALL_FILE="${INSTALL_DIR}/docker-compose.yml"
OVERRIDE_ENV="${WORK_DIR}/acceptance.env"
EVIDENCE_DIR="${WORK_DIR}/evidence"
EVIDENCE_FILE="${EVIDENCE_DIR}/delivery-evidence.json"
CONTINUED_EVIDENCE="${EVIDENCE_DIR}/continued-evidence.json"
REPORT_FILE="${WORK_DIR}/recovery-report.json"
BACKUP_PARENT="${WORK_DIR}/backups"
SNAPSHOT_PARENT="${WORK_DIR}/restore-snapshots"
DIAGNOSTIC_DIR="${WORK_DIR}/restore-diagnostics"
if [ -z "${VERSION}" ]; then
  VERSION="$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")"
fi
SEXTANS_VERSION="${VERSION}"

# Never inherit a shared stack's compose/backup/project environment.
unset COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PROJECT_NAME BACKUP_DIR BACKUP_PARENT
unset SNAPSHOT_DIR SNAPSHOT_PARENT DIAGNOSTIC_DIR
unset POSTGRES_HOST_PORT REDIS_HOST_PORT MINIO_HOST_PORT MINIO_CONSOLE_HOST_PORT
unset CONTROL_PLANE_HOST_PORT WEB_HOST_PORT ADMIN_HOST_PORT VLLM_HOST_PORT VLLM_EMBEDDING_HOST_PORT
unset PROMETHEUS_HOST_PORT GRAFANA_HOST_PORT COMPOSE_SUBNET COMPOSE_IP_RANGE WEB_EDGE_IP ADMIN_EDGE_IP TRUSTED_PROXY_CIDRS

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required for the final-tree acceptance script" >&2
  exit 127
fi

# Reserve distinct loopback ports in one process so the OS cannot hand the same
# ephemeral port to two services.
PORTS="$(python3 - <<'PY'
import socket

sockets = []
try:
    for _ in range(12):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sockets.append(sock)
    print(" ".join(str(sock.getsockname()[1]) for sock in sockets))
finally:
    for sock in sockets:
        sock.close()
PY
)"
read -r POSTGRES_HOST_PORT REDIS_HOST_PORT MINIO_HOST_PORT MINIO_CONSOLE_HOST_PORT \
  CONTROL_PLANE_HOST_PORT WEB_HOST_PORT ADMIN_HOST_PORT VLLM_HOST_PORT VLLM_EMBEDDING_HOST_PORT \
  PROMETHEUS_HOST_PORT GRAFANA_HOST_PORT E2E_WEB_PORT <<< "${PORTS}"

SUBNET_SECOND=$(( 200 + (( $$ + RANDOM ) % 40) ))
SUBNET_THIRD=$(( ($$ * 7 + RANDOM) % 250 ))
COMPOSE_SUBNET="10.${SUBNET_SECOND}.${SUBNET_THIRD}.0/24"
COMPOSE_IP_RANGE="10.${SUBNET_SECOND}.${SUBNET_THIRD}.128/25"
WEB_EDGE_IP="10.${SUBNET_SECOND}.${SUBNET_THIRD}.2"
ADMIN_EDGE_IP="10.${SUBNET_SECOND}.${SUBNET_THIRD}.3"
API_URL="http://127.0.0.1:${CONTROL_PLANE_HOST_PORT}"

export COMPOSE_PROJECT_NAME="${PROJECT}"
export SEXTANS_VERSION
export POSTGRES_HOST_PORT REDIS_HOST_PORT MINIO_HOST_PORT MINIO_CONSOLE_HOST_PORT
export CONTROL_PLANE_HOST_PORT WEB_HOST_PORT ADMIN_HOST_PORT VLLM_HOST_PORT VLLM_EMBEDDING_HOST_PORT
export PROMETHEUS_HOST_PORT GRAFANA_HOST_PORT
export COMPOSE_SUBNET
export COMPOSE_IP_RANGE
export WEB_EDGE_IP
export ADMIN_EDGE_IP
export TRUSTED_PROXY_CIDRS="${WEB_EDGE_IP}/32,${ADMIN_EDGE_IP}/32"
# Deterministic acceptance fixture; this is NOT a real LLM evaluation.
export FAKE_LLM_SCRIPT="delivery_demo"
export FAKE_LLM_DELAY_SECONDS="0.02"
export SEED_DEMO="true"
export ALLOW_DEV_DEFAULTS="true"
export DJANGO_DEBUG="true"
export API_URL
export SMOKE_USERNAME="demo"
export SMOKE_PASSWORD="demo1234"
# The Vite dev proxy changes Host while the browser keeps its own Origin, and
# the manual-confirmation smoke + evidence verification read every raw record
# through the public API. Keep those deterministic acceptance flows out of
# production rate-limit starvation without touching any shared stack.
export CSRF_TRUSTED_ORIGINS="http://localhost:8080,http://localhost:${WEB_HOST_PORT},http://127.0.0.1:${WEB_HOST_PORT},http://localhost:${E2E_WEB_PORT},http://127.0.0.1:${E2E_WEB_PORT}"
export RATE_LIMIT_READ="10000,60"
export RATE_LIMIT_WRITE="1000,60"

if [ "${DRY_RUN}" -eq 1 ]; then
  cat <<EOF
dry-run: isolated final-tree acceptance plan
  project: ${PROJECT}
  version: ${SEXTANS_VERSION}
  work_dir: ${WORK_DIR}
  install_dir: ${INSTALL_DIR}
  compose_subnet: ${COMPOSE_SUBNET}
  compose_ip_range: ${COMPOSE_IP_RANGE}
  ports: postgres=${POSTGRES_HOST_PORT} redis=${REDIS_HOST_PORT} minio=${MINIO_HOST_PORT} control-plane=${CONTROL_PLANE_HOST_PORT} web=${WEB_HOST_PORT} admin=${ADMIN_HOST_PORT} e2e-web=${E2E_WEB_PORT}
  steps: build offline package -> install isolated stack with delivery_demo -> delivery smoke with confirmation -> full backup -> restore with public/durable/continued verification -> real Playwright E2E (skip=${SKIP_E2E})
EOF
  exit 0
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "docker CLI is required; privileged final-tree acceptance was not run" >&2
  exit 3
fi
if ! docker info >/dev/null 2>&1; then
  echo "Docker daemon is unavailable; privileged final-tree acceptance was not run" >&2
  exit 3
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "Docker Compose plugin is required; privileged final-tree acceptance was not run" >&2
  exit 3
fi
if docker ps -a --filter "label=com.docker.compose.project=${PROJECT}" --format '{{.ID}}' | grep -q .; then
  echo "Compose project already exists; refusing to reuse it: ${PROJECT}" >&2
  exit 2
fi
if [ "${SKIP_E2E}" -eq 0 ] && ! command -v pnpm >/dev/null 2>&1; then
  echo "pnpm is required for real Playwright E2E; pass --skip-e2e to omit it" >&2
  exit 4
fi

mkdir -p "${WORK_DIR}"
WORK_DIR="$(cd "${WORK_DIR}" && pwd)"
INSTALL_DIR="${WORK_DIR}/install"
INSTALL_FILE="${INSTALL_DIR}/docker-compose.yml"
OVERRIDE_ENV="${WORK_DIR}/acceptance.env"
EVIDENCE_DIR="${WORK_DIR}/evidence"
EVIDENCE_FILE="${EVIDENCE_DIR}/delivery-evidence.json"
CONTINUED_EVIDENCE="${EVIDENCE_DIR}/continued-evidence.json"
REPORT_FILE="${WORK_DIR}/recovery-report.json"
BACKUP_PARENT="${WORK_DIR}/backups"
SNAPSHOT_PARENT="${WORK_DIR}/restore-snapshots"
DIAGNOSTIC_DIR="${WORK_DIR}/restore-diagnostics"

cat > "${OVERRIDE_ENV}" <<EOF
COMPOSE_PROJECT_NAME=${PROJECT}
POSTGRES_HOST_PORT=${POSTGRES_HOST_PORT}
REDIS_HOST_PORT=${REDIS_HOST_PORT}
MINIO_HOST_PORT=${MINIO_HOST_PORT}
MINIO_CONSOLE_HOST_PORT=${MINIO_CONSOLE_HOST_PORT}
CONTROL_PLANE_HOST_PORT=${CONTROL_PLANE_HOST_PORT}
WEB_HOST_PORT=${WEB_HOST_PORT}
ADMIN_HOST_PORT=${ADMIN_HOST_PORT}
VLLM_HOST_PORT=${VLLM_HOST_PORT}
VLLM_EMBEDDING_HOST_PORT=${VLLM_EMBEDDING_HOST_PORT}
PROMETHEUS_HOST_PORT=${PROMETHEUS_HOST_PORT}
GRAFANA_HOST_PORT=${GRAFANA_HOST_PORT}
COMPOSE_SUBNET=${COMPOSE_SUBNET}
COMPOSE_IP_RANGE=${COMPOSE_IP_RANGE}
WEB_EDGE_IP=${WEB_EDGE_IP}
ADMIN_EDGE_IP=${ADMIN_EDGE_IP}
TRUSTED_PROXY_CIDRS=${TRUSTED_PROXY_CIDRS}
SEED_DEMO=true
ALLOW_DEV_DEFAULTS=true
DJANGO_DEBUG=true
FAKE_LLM_SCRIPT=delivery_demo
FAKE_LLM_DELAY_SECONDS=0.02
CSRF_TRUSTED_ORIGINS=${CSRF_TRUSTED_ORIGINS}
RATE_LIMIT_READ=${RATE_LIMIT_READ}
RATE_LIMIT_WRITE=${RATE_LIMIT_WRITE}
EOF
printf '%s\n' "${PROJECT}" > "${WORK_DIR}/project.txt"
printf '%s\n' "${API_URL}" > "${WORK_DIR}/api-url.txt"

echo "[final-acceptance] building offline package ${SEXTANS_VERSION}"
BUILD_ARGS=(--version "${SEXTANS_VERSION}" --output "${WORK_DIR}/package")
if [ "${INCLUDE_VLLM}" -eq 1 ]; then
  BUILD_ARGS+=(--include-vllm)
fi
"${ROOT_DIR}/deploy/offline/build_package.sh" "${BUILD_ARGS[@]}"
TARBALL="${WORK_DIR}/package/sextans-offline-${SEXTANS_VERSION}.tar.gz"

echo "[final-acceptance] installing isolated project ${PROJECT} into ${INSTALL_DIR}"
env -u COMPOSE_FILE -u COMPOSE_ENV_FILES \
  "${ROOT_DIR}/deploy/offline/install.sh" \
  --package "${TARBALL}" \
  --install-dir "${INSTALL_DIR}" \
  --env-file "${OVERRIDE_ENV}" \
  --timeout "${HEALTH_TIMEOUT}"

if [ ! -f "${INSTALL_FILE}" ]; then
  echo "installed compose file is missing: ${INSTALL_FILE}" >&2
  exit 1
fi
if ! grep -qx "COMPOSE_PROJECT_NAME=${PROJECT}" "${INSTALL_DIR}/.env"; then
  echo "installed .env does not bind the isolated project name" >&2
  exit 1
fi
if ! docker compose -p "${PROJECT}" -f "${INSTALL_FILE}" exec -T agent-runtime \
  sh -c 'test "${FAKE_LLM_SCRIPT}" = delivery_demo'; then
  echo "agent-runtime is not running the deterministic delivery_demo fixture" >&2
  exit 1
fi

export COMPOSE_FILE="${INSTALL_FILE}"
export COMPOSE_ENV_FILES="${INSTALL_DIR}/.env"
mkdir -p "${EVIDENCE_DIR}"

echo "[final-acceptance] creating sealed delivery evidence through the public API"
env PYTHONPATH="${INSTALL_DIR}/deploy${PYTHONPATH:+:${PYTHONPATH}}" \
  python3 "${INSTALL_DIR}/deploy/backup/verify_recovery.py" --create-smoke \
  --api-url "${API_URL}" --username "${SMOKE_USERNAME}" --password "${SMOKE_PASSWORD}" \
  --timeout "${SMOKE_TIMEOUT}" --with-confirmation \
  --compose-file "${INSTALL_FILE}" --project "${PROJECT}" \
  --evidence "${EVIDENCE_FILE}"
TASK_ID="$(python3 - "${EVIDENCE_FILE}" <<'PY'
import json
import sys

print(json.load(open(sys.argv[1], encoding="utf-8"))["task_id"])
PY
)"

echo "[final-acceptance] running full PostgreSQL + MinIO backup"
"${INSTALL_DIR}/deploy/backup/backup.sh" \
  --type full --backup-parent "${BACKUP_PARENT}"
if [ ! -f "${BACKUP_PARENT}/last-backup.txt" ]; then
  echo "backup did not record its sealed directory" >&2
  exit 1
fi
BACKUP_DIR="$(tr -d '[:space:]' < "${BACKUP_PARENT}/last-backup.txt")"
if [ ! -d "${BACKUP_DIR}" ]; then
  echo "sealed backup directory is missing: ${BACKUP_DIR}" >&2
  exit 1
fi

echo "[final-acceptance] restoring sealed backup and verifying continued work"
env SNAPSHOT_PARENT="${SNAPSHOT_PARENT}" DIAGNOSTIC_DIR="${DIAGNOSTIC_DIR}" \
  SMOKE_TIMEOUT="${SMOKE_TIMEOUT}" \
  VERIFY_CONTINUED_EVIDENCE="${CONTINUED_EVIDENCE}" \
  "${INSTALL_DIR}/deploy/backup/restore.sh" \
  --backup-dir "${BACKUP_DIR}" \
  --verify-task-id "${TASK_ID}" \
  --verify-evidence "${EVIDENCE_FILE}" \
  --verify-report "${REPORT_FILE}" \
  --verify-continued-work

python3 - "${REPORT_FILE}" "${CONTINUED_EVIDENCE}" <<'PY'
import json
import sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if report.get("status") != "passed":
    raise SystemExit(f"recovery report did not pass: {report}")
continued_path = Path(sys.argv[2])
if not continued_path.is_file():
    raise SystemExit(f"continued-work evidence is missing: {continued_path}")
continued = json.loads(continued_path.read_text(encoding="utf-8"))
if not continued.get("task_id"):
    raise SystemExit("continued-work evidence has no task_id")
print(json.dumps({
    "recovery_status": report["status"],
    "durable_identity": report.get("durable_identity"),
    "continued_task_id": continued["task_id"],
}, ensure_ascii=False))
PY

if [ "${SKIP_E2E}" -eq 0 ]; then
  echo "[final-acceptance] running real Playwright E2E against the restored stack"
  (
    cd "${ROOT_DIR}"
    env REAL_API_URL="${API_URL}" REAL_WEB_PORT="${E2E_WEB_PORT}" \
      pnpm --filter @sextans/web e2e:real
  )
else
  echo "[final-acceptance] skipping real Playwright E2E (--skip-e2e)"
fi

echo
echo "Final-tree privileged acceptance passed."
echo "  project:      ${PROJECT}"
echo "  api:          ${API_URL}"
echo "  evidence:     ${WORK_DIR}"
echo "  backup:       ${BACKUP_DIR}"
echo "  report:       ${REPORT_FILE}"
echo "The isolated stack and its volumes are still running for inspection."
echo "This script did not touch shared projects or volumes. To remove only this isolated stack:"
echo "  docker compose -p ${PROJECT} -f ${INSTALL_FILE} down -v --remove-orphans"

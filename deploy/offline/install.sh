#!/usr/bin/env bash
# Installs the offline delivery package on an air-gapped host:
# verify checksums -> docker load -> docker compose up -d -> health checks.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PACKAGE=""
INSTALL_DIR="${SEXTANS_INSTALL_DIR:-}"
DRY_RUN=0
SKIP_HEALTH=0
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"

usage() {
  cat <<'EOF'
Usage: install.sh --package <dir|sextans-offline-x.y.z.tar.gz> [--install-dir DIR] [--dry-run] [--skip-health]

Installs into a persistent directory (default: /opt/sextans/<version>) so the
compose file, bind-mounted config files and .env survive restarts and rebuilds.

Steps:
  1. verify SHA256SUMS and manifest.json checksums
  2. install the package into --install-dir (or SEXTANS_INSTALL_DIR)
  3. docker load -i images.tar
  4. docker compose up -d --no-build
  5. wait for all services to become healthy (deploy/offline/healthcheck.py)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --package) PACKAGE="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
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
if [ -z "${INSTALL_DIR}" ]; then
  INSTALL_DIR="/opt/sextans/${VERSION}"
fi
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
  fi
fi

run docker load -i "${DEPLOY_DIR}/images.tar"
export SEXTANS_VERSION="${VERSION}"
run env SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${DEPLOY_DIR}' && docker compose up -d --no-build"
if [ "$SKIP_HEALTH" -eq 0 ]; then
  run python3 "${DEPLOY_DIR}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"
fi

echo "Sextans installed into ${INSTALL_DIR}."
echo "Configuration: ${INSTALL_DIR}/.env"
echo "Web UI: http://localhost:8080"
echo "API:    http://localhost:8000"

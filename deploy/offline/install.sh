#!/usr/bin/env bash
# Installs the offline delivery package on an air-gapped host:
# verify checksums -> docker load -> docker compose up -d -> health checks.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PACKAGE=""
DRY_RUN=0
SKIP_HEALTH=0
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-300}"

usage() {
  cat <<'EOF'
Usage: install.sh --package <dir|sextans-offline-x.y.z.tar.gz> [--dry-run] [--skip-health]

Steps:
  1. verify SHA256SUMS and manifest.json checksums
  2. docker load -i images.tar
  3. docker compose up -d --no-build
  4. wait for all services to become healthy (deploy/offline/healthcheck.py)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --package) PACKAGE="$2"; shift 2 ;;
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

run bash -c "cd '${PKG}' && (command -v sha256sum >/dev/null 2>&1 && sha256sum -c SHA256SUMS || shasum -a 256 -c SHA256SUMS)"
run python3 "${PKG}/deploy/offline/manifest.py" verify --directory "${PKG}"
run docker load -i "${PKG}/images.tar"
if [ -f "${PKG}/VERSION" ]; then
  SEXTANS_VERSION="$(tr -d '[:space:]' < "${PKG}/VERSION")"
else
  SEXTANS_VERSION="${SEXTANS_VERSION:-0.1.0}"
fi
export SEXTANS_VERSION
run env SEXTANS_VERSION="${SEXTANS_VERSION}" bash -c "cd '${PKG}' && docker compose up -d --no-build"
if [ "$SKIP_HEALTH" -eq 0 ]; then
  run python3 "${PKG}/deploy/offline/healthcheck.py" --timeout "${HEALTH_TIMEOUT}"
fi

echo "Sextans installed from ${PKG}."
echo "Web UI: http://localhost:8080"
echo "API:    http://localhost:8000"

#!/usr/bin/env bash
# Builds the offline delivery package: docker save all images + manifest with SHA256.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VERSION="$(tr -d '[:space:]' < "${ROOT_DIR}/VERSION")"
OUTPUT_DIR="${ROOT_DIR}/dist"
export COPYFILE_DISABLE=1
DRY_RUN=0
SKIP_BUILD=0
INCLUDE_VLLM=0

usage() {
  cat <<'EOF'
Usage: build_package.sh [--version X.Y.Z] [--output DIR] [--dry-run] [--skip-build] [--include-vllm]

Builds all Sextans images and packages them into an offline tarball:
  <output>/sextans-offline-<version>.tar.gz (+ .sha256)
The package contains images.tar, docker-compose.yml, deploy/, VERSION, CHANGELOG.md,
manifest.json and SHA256SUMS.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --version) VERSION="$2"; shift 2 ;;
    --output) OUTPUT_DIR="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --skip-build) SKIP_BUILD=1; shift ;;
    --include-vllm) INCLUDE_VLLM=1; shift ;;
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

BUILT_IMAGES=(
  "sextans-postgres:${VERSION}"
  "sextans-control-plane:${VERSION}"
  "sextans-agent-runtime:${VERSION}"
  "sextans-compound-library:${VERSION}"
  "sextans-molecule-properties:${VERSION}"
  "sextans-knowledge:${VERSION}"
  "sextans-formulation-rules:${VERSION}"
  "sextans-experiment-templates:${VERSION}"
  "sextans-memory:${VERSION}"
  "sextans-collaboration:${VERSION}"
  "sextans-numerics:${VERSION}"
  "sextans-planning:${VERSION}"
  "sextans-web:${VERSION}"
  "sextans-operations:${VERSION}"
)
THIRD_PARTY_IMAGES=(
  "redis:7-alpine"
  "bitnamilegacy/minio:latest"
  "alpine:3.20"
  "prom/prometheus:v2.55.1"
  "grafana/grafana:11.3.0"
)
if [ "$INCLUDE_VLLM" -eq 1 ]; then
  THIRD_PARTY_IMAGES+=("vllm/vllm-openai:latest")
fi
IMAGES=("${BUILT_IMAGES[@]}" "${THIRD_PARTY_IMAGES[@]}")
IMAGES_CSV="$(IFS=,; echo "${IMAGES[*]}")"

STAGE_DIR=""
TARBALL="${OUTPUT_DIR}/sextans-offline-${VERSION}.tar.gz"

if [ "$SKIP_BUILD" -eq 0 ]; then
  run env SEXTANS_VERSION="${VERSION}" docker compose -f "${ROOT_DIR}/docker-compose.yml" build
fi

if [ "$DRY_RUN" -eq 0 ]; then
  mkdir -p "${OUTPUT_DIR}"
  STAGE_DIR="$(mktemp -d "${OUTPUT_DIR}/.sextans-offline-${VERSION}.XXXXXX")/sextans-offline-${VERSION}"
else
  STAGE_DIR="${OUTPUT_DIR}/sextans-offline-${VERSION}"
fi
cleanup() {
  if [ "$DRY_RUN" -eq 0 ] && [ -n "${STAGE_DIR}" ]; then
    rm -rf "$(dirname "${STAGE_DIR}")"
  fi
}
trap cleanup EXIT

run mkdir -p "${STAGE_DIR}"
run docker save -o "${STAGE_DIR}/images.tar" "${IMAGES[@]}"
run cp "${ROOT_DIR}/docker-compose.yml" "${STAGE_DIR}/docker-compose.yml"
run bash -c "sed 's/^SEXTANS_VERSION=.*/SEXTANS_VERSION=${VERSION}/' '${ROOT_DIR}/.env.example' > '${STAGE_DIR}/.env.example'"
run cp "${ROOT_DIR}/CHANGELOG.md" "${STAGE_DIR}/CHANGELOG.md"
run bash -c "printf '%s\\n' '${VERSION}' > '${STAGE_DIR}/VERSION'"
run cp "${ROOT_DIR}/README.md" "${STAGE_DIR}/README.md"
if [ "$DRY_RUN" -eq 1 ]; then
  printf '[dry-run] copy deploy sources (excluding caches) to %s/deploy\n' "${STAGE_DIR}"
else
  tar -C "${ROOT_DIR}" --exclude=__pycache__ --exclude='*.pyc' --exclude='._*' \
    --exclude='deploy/backups' --exclude='deploy/restore-snapshots' --exclude='deploy/dist' \
    -cf - deploy | tar -C "${STAGE_DIR}" -xf -
fi
if [ "$DRY_RUN" -eq 1 ]; then
  python3 "${ROOT_DIR}/deploy/offline/sandbox_materials.py" stage \
    --package-dir "${STAGE_DIR}" \
    --image-ref "sextans-numerics:${VERSION}" \
    --dry-run
else
  python3 "${STAGE_DIR}/deploy/offline/sandbox_materials.py" stage \
    --package-dir "${STAGE_DIR}" \
    --image-ref "sextans-numerics:${VERSION}"
fi
run python3 "${ROOT_DIR}/deploy/offline/manifest.py" generate \
  --version "${VERSION}" \
  --images "${IMAGES_CSV}" \
  --directory "${STAGE_DIR}"
run tar -czf "${TARBALL}" -C "$(dirname "${STAGE_DIR}")" "$(basename "${STAGE_DIR}")"
run bash -c "cd '${OUTPUT_DIR}' && sha256sum 'sextans-offline-${VERSION}.tar.gz' > 'sextans-offline-${VERSION}.tar.gz.sha256'"

echo "offline package ready: ${TARBALL}"

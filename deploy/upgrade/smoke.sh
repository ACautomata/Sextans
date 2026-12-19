#!/usr/bin/env bash
# Post-upgrade smoke verification: web entry, API health/readiness, and metrics.
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
API_URL="${API_URL:-http://127.0.0.1:8000}"
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) echo "Usage: smoke.sh [--dry-run]"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

run bash -c "curl -fsS '${BASE_URL}/healthz' >/dev/null"
run bash -c "curl -fsS '${BASE_URL}/readyz' >/dev/null"
run bash -c "curl -fsS '${BASE_URL}/' >/dev/null"
run bash -c "curl -fsS '${API_URL}/metrics' | grep -q 'sextans_build_info'"
run bash -c "curl -fsS '${BASE_URL}/api/auth/me' >/dev/null || true"

echo "smoke verification passed"

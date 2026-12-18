#!/bin/sh
set -e
alembic upgrade head
if [ "${SEED_TEMPLATES:-false}" = "true" ]; then
  templates-seed --tenant-id "${SEED_TENANT_ID:-0190f000-0000-7000-8000-000000000001}"
fi
exec "$@"

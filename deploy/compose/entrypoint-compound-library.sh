#!/bin/sh
set -e
alembic upgrade head
if [ "${SEED_COMPOUNDS:-false}" = "true" ]; then
  compound-seed --tenant-id "${SEED_TENANT_ID:-0190f000-0000-7000-8000-000000000001}"
fi
exec "$@"

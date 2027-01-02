#!/bin/sh
set -e
python manage.py migrate --database=default --noinput
python manage.py migrate --database=session --noinput
if [ "${SEED_DEMO:-false}" = "true" ]; then
  python manage.py seed_demo
fi
python manage.py admin_setup_token
exec "$@"

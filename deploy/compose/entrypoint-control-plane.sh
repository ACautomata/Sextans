#!/bin/sh
set -e
python manage.py migrate --database=default --noinput
python manage.py migrate --database=session --noinput
python manage.py seed_demo
exec "$@"

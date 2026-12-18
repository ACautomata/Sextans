set shell := ["bash", "-euo", "pipefail", "-c"]

default: help

help:
    @echo "up       - build and start the full stack (docker compose up)"
    @echo "down     - stop the stack"
    @echo "logs     - follow logs"
    @echo "lint     - ruff + eslint"
    @echo "test     - pytest + vitest"
    @echo "migrate  - make Django migrations"
    @echo "schemas  - export contracts JSON Schema snapshots"

up:
    docker compose up --build

down:
    docker compose down

logs:
    docker compose logs -f

lint:
    uv run ruff check .
    pnpm lint

test:
    uv run pytest
    pnpm test

migrate:
    cd services/control-plane && uv run python manage.py makemigrations identity_db session_db

schemas:
    uv run python scripts/export_schemas.py

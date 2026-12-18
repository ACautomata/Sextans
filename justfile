set shell := ["bash", "-euo", "pipefail", "-c"]

provider := "env"

default: help

help:
    @echo "up            - build and start the full stack (docker compose up)"
    @echo "down          - stop the stack"
    @echo "logs          - follow logs"
    @echo "lint          - ruff + eslint"
    @echo "test          - pytest + vitest"
    @echo "coverage      - pytest with core-module coverage gate (>= 70%)"
    @echo "migrate       - make Django migrations"
    @echo "schemas       - export contracts JSON Schema snapshots"
    @echo "api-client    - regenerate packages/api-client from control-plane OpenAPI"
    @echo "evals         - validate datasets and run offline evaluation (provider={{provider}})"
    @echo "evals-validate - validate eval datasets schema and counts"
    @echo "evals-publish - upload eval reports to GitHub Release (tag required)"
    @echo "e2e           - full Playwright E2E suite (mock control-plane API)"
    @echo "e2e-smoke     - Playwright smoke E2E subset"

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

coverage:
    uv run pytest -q --cov --cov-fail-under=70

migrate:
    cd services/control-plane && uv run python manage.py makemigrations identity_db session_db

schemas:
    uv run python scripts/export_schemas.py

api-client:
    uv run python scripts/generate_api_client.py

api-client-check:
    uv run python scripts/generate_api_client.py --check

evals-validate:
    uv run sextans-evals validate

evals:
    uv run sextans-evals validate
    uv run sextans-evals run --provider {{provider}} --tools replay --output-dir evals/reports

evals-publish tag:
    uv run sextans-evals publish --report-dir evals/reports --tag {{tag}}

e2e:
    pnpm e2e

e2e-smoke:
    pnpm e2e:smoke

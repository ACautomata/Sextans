# Sextans task runner. Every task runs through `make`.
# Git Flow lint, Python OOP lint, repo bootstrap, branch lifecycle and AI review
# are provided by the Sagittarius plugin, not repo-local scripts.

PYTHON ?= python3
PROVIDER ?= env
TAG ?=

.PHONY: help lint lint-app \
	test test-app check \
	up down logs coverage migrate migrate-projections backfill-projections schemas \
	backfill-archive-search \
	openui openui-check openui-build-check openui-build-verify \
	api-client api-client-check \
	e2e e2e-smoke

help:
	@echo "help                   - list available tasks"
	@echo "lint                   - run product linters (ruff + eslint)"
	@echo "lint-app               - ruff + eslint"
	@echo "test                   - run the product test suites"
	@echo "test-app               - run pytest + vitest"
	@echo "check                  - lint + test (the same checks CI runs)"
	@echo "up                     - build and start the full stack (docker compose up)"
	@echo "down                   - stop the stack"
	@echo "logs                   - follow logs"
	@echo "coverage               - pytest with core-module coverage gate (>= 70%)"
	@echo "migrate                - make Django migrations"
	@echo "migrate-projections      - apply/rollback versioned projection migrations (env: TARGET_VERSION, ROLLBACK_TARGET)"
	@echo "backfill-projections     - controlled projection backfill from raw archive (env: SESSION_ID, RANGES, DRY_RUN)"
	@echo "backfill-archive-search - backfill canonical raw archive bigram search projection"
	@echo "schemas                - export contracts JSON Schema snapshots"
	@echo "openui                 - regenerate OpenUI spec, runtime whitelist and Chinese prompt"
	@echo "openui-check           - verify generated OpenUI artifacts are up to date"
	@echo "openui-build-check     - build the web app and verify production excludes devtools"
	@echo "openui-build-verify    - verify an existing web build excludes devtools"
	@echo "api-client             - regenerate packages/api-client and packages/admin-api-client from control-plane OpenAPI"
	@echo "api-client-check       - verify generated api clients are up to date"
	@echo "e2e                    - full Playwright E2E suite (mock control-plane API)"
	@echo "e2e-smoke              - Playwright smoke E2E subset"

lint: lint-app

lint-app:
	uv run ruff check .
	pnpm lint

test: test-app

test-app:
	uv run pytest
	pnpm test

check: lint test

up:
	docker compose up --build

down:
	docker compose down

logs:
	docker compose logs -f

coverage:
	uv run pytest -q --cov --cov-fail-under=70

migrate:
	cd services/control-plane && uv run python manage.py makemigrations identity_db session_db

migrate-projections:
	cd services/agent-runtime && uv run python -m runtime.app.projection_tasks migrate

backfill-projections:
	cd services/agent-runtime && uv run python -m runtime.app.projection_tasks backfill

backfill-archive-search:
	cd services/control-plane && uv run python manage.py backfill_raw_archive_search

schemas:
	uv run python -m sextans.contracts.schema_snapshots

openui:
	OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm --filter @sextans/web generate:openui

openui-check:
	OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm --filter @sextans/web generate:openui:check

openui-build-check:
	OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm --filter @sextans/web build
	OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm --filter @sextans/web verify:openui-build

openui-build-verify:
	OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm --filter @sextans/web verify:openui-build

api-client:
	uv run python packages/api-client/generator.py

api-client-check:
	uv run python packages/api-client/generator.py --check

e2e:
	pnpm e2e

e2e-smoke:
	pnpm e2e:smoke

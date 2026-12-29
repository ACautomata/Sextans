# Sextans task runner. Every task runs through `make`.
# Ordo governance targets invoke code in `.github/` and `.githooks/lib/`;
# product targets invoke the uv / pnpm workspace toolchain.

PYTHON ?= python3
PROVIDER ?= env
TAG ?=
LINT_GIT = $(PYTHON) .githooks/lib/lint_git.py
LINT_PYTHON = $(PYTHON) .githooks/lib/lint_python.py
BOOTSTRAP = $(PYTHON) .github/bootstrap_repo.py
LIFECYCLE = $(PYTHON) .github/branch_lifecycle.py
REVIEW = $(PYTHON) .github/ai_review.py
AUTOFIX = $(PYTHON) .github/review_autofix.py
HARD_BOUNDARIES = $(PYTHON) .github/hard_boundaries.py

.PHONY: help hooks lint lint-git lint-python lint-python-staged lint-app \
	test test-agent test-app check \
	hook-pre-commit hook-commit-msg hook-pre-push lint-pull-request \
	bootstrap bootstrap-dry-run bootstrap-auto auto-mode template-manifest \
	lifecycle-pr lifecycle-issue lifecycle-deleted-ref lifecycle-sweep \
	review-prepare review-gate review-record review-publish \
	review-autofix-tool review-autofix-session review-autofix-watch review-autofix-stop hard-boundaries \
	review-watch review-unwatch review-wait review-threads \
	review-resolve review-dismiss review-restart \
	up down logs coverage migrate migrate-projections backfill-projections schemas \
	backfill-archive-search \
	openui openui-check openui-build-check openui-build-verify \
	api-client api-client-check \
	evals-validate evals evals-native evals-legacy evals-compare e2e e2e-smoke

help:
	@echo "help                   - list available tasks"
	@echo "hooks                  - enable local git hooks (core.hooksPath = .githooks)"
	@echo "lint                   - run git-flow, Python rules and product linters"
	@echo "lint-git               - check current branch, base and commit messages"
	@echo "lint-python            - check all repo Python files for OOP/composition rules"
	@echo "lint-python-staged     - check staged Python files only"
	@echo "lint-app               - ruff + eslint"
	@echo "lint-pull-request      - check PR branch, target, issue link and commits (env: HEAD_BRANCH, BASE_BRANCH, PR_BODY)"
	@echo "test                   - run governance and product test suites"
	@echo "test-agent             - run Ordo governance unit tests"
	@echo "test-app               - run pytest + vitest"
	@echo "check                  - lint + test (the same checks CI runs)"
	@echo "hook-pre-commit        - run branch and staged Python checks for the pre-commit hook"
	@echo "hook-commit-msg        - check one commit message file (env: MSG)"
	@echo "hook-pre-push          - check pushed refs from stdin for the pre-push hook"
	@echo "bootstrap              - reconcile GitHub settings, labels, rulesets, secrets and local hooks"
	@echo "bootstrap-dry-run      - preview bootstrap actions"
	@echo "bootstrap-auto         - non-interactive bootstrap (SessionStart)"
	@echo "auto-mode              - sync auto mode soft-deny and hard-deny rules into ~/.claude/settings.json"
	@echo "hard-boundaries        - run PreToolUse hard-boundary hook (PreToolUse JSON on stdin)"
	@echo "template-manifest      - regenerate .github/template_manifest.json from template-only files"
	@echo "lifecycle-pr           - close issues and clean branches for merged PR (env: PR)"
	@echo "lifecycle-issue        - clean branches bound to closed issue (env: ISSUE)"
	@echo "lifecycle-deleted-ref  - restore a manually deleted short-lived branch if needed (env: REF)"
	@echo "lifecycle-sweep        - recover branches, close leftover issues and clean up"
	@echo "review-prepare         - AI review: select scope and handle maintainer commands"
	@echo "review-gate            - AI review: validate the quick review verdict"
	@echo "review-record          - AI review: record the deep review result"
	@echo "review-publish         - AI review: publish the single review summary"
	@echo "review-autofix-tool    - review autofix: PostToolUse hook (activate watch and listen)"
	@echo "review-autofix-session - review autofix: SessionStart hook (report active watch)"
	@echo "review-autofix-watch   - review autofix: SessionStart hook (resume listening after restart)"
	@echo "review-autofix-stop    - review autofix: Stop hook (remind about unhandled review items)"
	@echo "review-watch           - review autofix: start watching the current branch PR"
	@echo "review-unwatch         - review autofix: stop watching the current branch PR"
	@echo "review-wait            - review autofix: wait for the AI review result and print it"
	@echo "review-threads         - review autofix: list unresolved review threads"
	@echo "review-resolve         - review autofix: reply and resolve a review thread (env: THREAD, REPLY)"
	@echo "review-dismiss         - review autofix: dismiss an Ordo finding with a reason (env: FINDING, REASON)"
	@echo "review-restart         - review autofix: restart a paused AI review cycle"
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
	@echo "api-client             - regenerate packages/api-client from control-plane OpenAPI"
	@echo "api-client-check       - verify packages/api-client generated client is up to date"
	@echo "evals-validate         - validate eval datasets schema and counts"
	@echo "evals                  - validate datasets and run legacy JSON + native tool-calling evaluation (PROVIDER=$(PROVIDER))"
	@echo "evals-native           - validate datasets and run native tool-calling evaluation (PROVIDER=$(PROVIDER))"
	@echo "evals-legacy           - validate datasets and run legacy JSON protocol into evals/reports/legacy_json"
	@echo "evals-compare          - run legacy JSON and native tool-calling reports into separate directories"
	@echo "e2e                    - full Playwright E2E suite (mock control-plane API)"
	@echo "e2e-smoke              - Playwright smoke E2E subset"

hooks:
	$(BOOTSTRAP) --hooks-only

lint: lint-git lint-python lint-app

lint-git:
	$(LINT_GIT) check

lint-python:
	$(LINT_PYTHON)

lint-python-staged:
	$(LINT_PYTHON) --staged

lint-app:
	uv run ruff check .
	pnpm lint

test: test-agent test-app

test-agent:
	@if [ -d tests ]; then \
		$(PYTHON) -m unittest discover -s tests; \
	else \
		echo "no tests/ directory; skipping"; \
	fi

test-app:
	uv run pytest
	pnpm test

check: lint test

hook-pre-commit:
	$(LINT_GIT) branch
	$(LINT_PYTHON) --staged

hook-commit-msg:
	$(LINT_GIT) message "$$MSG"

hook-pre-push:
	$(LINT_GIT) pre-push

# Inputs come from the environment so multi-line PR descriptions are not spliced into the shell.
lint-pull-request:
	$(LINT_GIT) pull-request "$$HEAD_BRANCH" "$$BASE_BRANCH" --body "$$PR_BODY"

bootstrap:
	$(BOOTSTRAP)

bootstrap-dry-run:
	$(BOOTSTRAP) --dry-run

bootstrap-auto:
	$(BOOTSTRAP) --auto

auto-mode:
	$(BOOTSTRAP) --auto-mode-only

hard-boundaries:
	$(HARD_BOUNDARIES)

template-manifest:
	$(BOOTSTRAP) --write-template-manifest

lifecycle-pr:
	$(LIFECYCLE) --pr "$$PR"

lifecycle-issue:
	$(LIFECYCLE) --issue "$$ISSUE"

lifecycle-deleted-ref:
	$(LIFECYCLE) --deleted-ref "$$REF"

lifecycle-sweep:
	$(LIFECYCLE) --sweep

review-prepare:
	$(REVIEW) prepare

review-gate:
	$(REVIEW) gate

review-record:
	$(REVIEW) record

review-publish:
	$(REVIEW) publish

review-autofix-tool:
	$(AUTOFIX) hook-tool

review-autofix-session:
	$(AUTOFIX) hook-session

review-autofix-watch:
	$(AUTOFIX) hook-watch

review-watch:
	$(AUTOFIX) watch

review-unwatch:
	$(AUTOFIX) unwatch

review-wait:
	$(AUTOFIX) wait

review-threads:
	$(AUTOFIX) threads

review-resolve:
	$(AUTOFIX) resolve "$$THREAD" "$$REPLY"

review-dismiss:
	$(AUTOFIX) dismiss "$$FINDING" "$$REASON"

review-restart:
	$(AUTOFIX) restart

review-autofix-stop:
	$(AUTOFIX) hook-stop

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

evals-validate:
	uv run sextans-evals validate

evals: evals-validate
	uv run sextans-evals run --provider $(PROVIDER) --protocol legacy_json --tools replay --output-dir evals/reports
	uv run sextans-evals run --provider $(PROVIDER) --protocol native --tools replay --output-dir evals/reports/native

evals-native: evals-validate
	uv run sextans-evals run --provider $(PROVIDER) --protocol native --tools replay --output-dir evals/reports/native

evals-legacy: evals-validate
	uv run sextans-evals run --provider $(PROVIDER) --protocol legacy_json --tools replay --output-dir evals/reports/legacy_json

evals-compare: evals-legacy evals-native

e2e:
	pnpm e2e

e2e-smoke:
	pnpm e2e:smoke

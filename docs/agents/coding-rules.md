# Coding Rules

Language-specific coding rules for this repo and the exemptions that apply across languages.

## Python

- Follow the Python rules: no module-level free functions except `main` (and minimal `if __name__ == "__main__":` entry-point glue). Encapsulate business and domain logic in object methods.
- The Python rules are checked deterministically by `.githooks/lib/lint_python.py` using `python-rules.toml` (`make lint-python`). There are no file-level exceptions: every Python file in the repository must pass. `allowed_bases` only lists third-party framework base classes required by Django, DRF, LangChain, Starlette and the standard library.

## TypeScript

- **Exemption from the standalone-function rule** (maintainer decision, 2026-12-19, issue #50): the Python rule "no module-level free functions / rewrite standalone functions as classes" does **not** apply to TypeScript. TypeScript modules may define and export standalone functions (for example `applyStreamEvent` and `messageText` in `apps/web/src/stream.ts`, and `readCookie` in `packages/api-client/src/index.ts`); they do not need to be rewritten as classes or methods.

# Coding Rules

Language-specific coding rules for this repo and the exemptions that apply across languages.

## Python

- Follow the Python rules: no module-level free functions except `main` (and minimal `if __name__ == "__main__":` entry-point glue). Encapsulate business and domain logic in object methods.
- The Python rules are provided by the **Sagittarius** plugin (`sagittarius@sagittarius`): its bundled configuration and hooks enforce them locally, and `/sagittarius:lint` checks the whole repo on demand. The plugin only reads its own bundled config, never a repository `python-rules.toml`; this repo no longer ships `python-rules.toml` or `.githooks/lib/lint_python.py`. There are no file-level exceptions: every Python file in the repository must pass.

## TypeScript

- **Exemption from the standalone-function rule** (maintainer decision, 2026-12-19, issue #50): the Python rule "no module-level free functions / rewrite standalone functions as classes" does **not** apply to TypeScript. TypeScript modules may define and export standalone functions (for example `applyStreamEvent` and `messageText` in `apps/web/src/stream.ts`, and `readCookie` in `packages/api-client/src/index.ts`); they do not need to be rewritten as classes or methods.

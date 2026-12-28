#!/usr/bin/env bash
# PreToolUse hard-boundary hook: delegates to `make hard-boundaries` so task logic
# lives in typed repo code (.github/hard_boundaries.py).
# Fails closed (exit 2) on any hook execution failure; stdout carries only the
# policy's JSON decision (empty output = no decision, normal permission flow).
set -u

repo_root="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
hook_input=$(cat) || exit 2

if [ ! -f "$repo_root/Makefile" ] || ! command -v make >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
  printf '%s\n' "hard-boundaries: make, python3, or project Makefile unavailable; blocking tool call" >&2
  exit 2
fi

if ! result=$(printf '%s' "$hook_input" | make -s --no-print-directory -C "$repo_root" hard-boundaries 2>/dev/null); then
  printf '%s\n' "hard-boundaries hook failed; blocking tool call (fail-closed)" >&2
  exit 2
fi

if [ -n "$result" ]; then
  printf '%s\n' "$result"
fi
exit 0

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class InterfaceSpec:
    """Pinned whitelist and Chinese system prompt loaded from the generated artifacts."""

    library: str
    library_version: str
    interface_schema_version: str
    interface_kind: str
    root: str
    components: frozenset[str]
    functions: frozenset[str]
    builtin_functions: frozenset[str]
    allowed_actions: frozenset[str]
    denied_actions: frozenset[str]
    non_deterministic_functions: frozenset[str]
    banned_terms: tuple[str, ...]
    program_max_chars: int
    program_downgrade_chars: int
    spec_sha256: str
    prompt_sha256: str
    prompt_version: str
    system_prompt: str

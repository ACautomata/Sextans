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
    free_view_component: str
    free_view_pinned_urls: frozenset[str]
    free_view_namespace_urls: frozenset[str]
    free_view_csp: str
    free_view_policy_name: str
    free_view_data_ref_kinds: frozenset[str]
    free_view_data_ref_max_items: int
    free_view_data_ref_max_chars: int
    free_view_data_ref_max_id_chars: int
    program_max_chars: int
    program_downgrade_chars: int
    spec_sha256: str
    prompt_sha256: str
    prompt_version: str
    system_prompt: str

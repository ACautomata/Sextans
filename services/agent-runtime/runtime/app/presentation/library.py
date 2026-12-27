from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from sextans.contracts import (
    INTERFACE_KIND,
    INTERFACE_LIBRARY,
    INTERFACE_LIBRARY_VERSION,
    INTERFACE_PROGRAM_DOWNGRADE_CHARS,
    INTERFACE_PROGRAM_MAX_CHARS,
    INTERFACE_SCHEMA_VERSION,
)

from runtime.app.presentation.data_ref_format import (
    DATA_REFERENCE_KINDS,
    DATA_REFERENCE_MAX_CHARS,
    DATA_REFERENCE_MAX_ID_CHARS,
    DATA_REFERENCE_MAX_ITEMS,
)

WHITELIST_SCHEMA_VERSION = "sextans.openui-whitelist.v1"


@dataclass(frozen=True)
class InterfaceSpec:
    """Pinned whitelist and Chinese system prompt generated from the adapter library."""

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


class InterfaceLibrary:
    """Loads the build-time generated whitelist and prompt committed beside this package."""

    _default: ClassVar[InterfaceSpec | None] = None
    GENERATED_DIRNAME = "generated"
    WHITELIST_FILENAME = "openui-library.json"
    PROMPT_FILENAME = "system-prompt.zh.txt"

    def __init__(self, generated_dir: Path | None = None) -> None:
        self._generated_dir = generated_dir or (
            Path(__file__).resolve().parent / self.GENERATED_DIRNAME
        )

    @classmethod
    def default(cls) -> InterfaceSpec:
        if cls._default is None:
            cls._default = InterfaceLibrary().load()
        return cls._default

    def load(self) -> InterfaceSpec:
        metadata = json.loads((self._generated_dir / self.WHITELIST_FILENAME).read_text("utf-8"))
        prompt = (self._generated_dir / self.PROMPT_FILENAME).read_text("utf-8")
        self._verify(metadata, prompt)
        free_view = metadata["free_view"]
        if not isinstance(free_view, dict):
            raise RuntimeError("interface whitelist artifact is missing the free view policy")
        return InterfaceSpec(
            library=str(metadata["library"]),
            library_version=str(metadata["library_version"]),
            interface_schema_version=str(metadata["interface"]["schema_version"]),
            interface_kind=str(metadata["interface"]["kind"]),
            root=str(metadata["root"]),
            components=frozenset(str(item) for item in metadata["components"]),
            functions=frozenset(str(item) for item in metadata["functions"]),
            builtin_functions=frozenset(str(item) for item in metadata["builtin_functions"]),
            allowed_actions=frozenset(str(item) for item in metadata["allowed_actions"]),
            denied_actions=frozenset(str(item) for item in metadata["denied_actions"]),
            non_deterministic_functions=frozenset(
                str(item) for item in metadata["non_deterministic_functions"]
            ),
            banned_terms=tuple(str(item) for item in metadata["banned_terms"]),
            free_view_component=str(free_view["component"]),
            free_view_pinned_urls=frozenset(
                str(item["url"]) for item in free_view["pinned_urls"]
            ),
            free_view_namespace_urls=frozenset(
                str(item) for item in free_view["namespace_urls"]
            ),
            free_view_csp=str(free_view["csp"]),
            free_view_policy_name=str(free_view["policy_name"]),
            free_view_data_ref_kinds=frozenset(
                str(item) for item in free_view["data_ref_kinds"]
            ),
            free_view_data_ref_max_items=int(free_view["data_ref_max_items"]),
            free_view_data_ref_max_chars=int(free_view["data_ref_max_chars"]),
            free_view_data_ref_max_id_chars=int(free_view["data_ref_max_id_chars"]),
            program_max_chars=int(metadata["interface"]["program_max_chars"]),
            program_downgrade_chars=int(metadata["interface"]["program_downgrade_chars"]),
            spec_sha256=str(metadata["spec_sha256"]),
            prompt_sha256=str(metadata["prompt_sha256"]),
            prompt_version=str(metadata["prompt_version"]),
            system_prompt=prompt,
        )

    def _verify(self, metadata: dict[str, object], prompt: str) -> None:
        if metadata.get("schema_version") != WHITELIST_SCHEMA_VERSION:
            raise RuntimeError("interface whitelist artifact has an unsupported schema version")
        if metadata.get("library") != INTERFACE_LIBRARY:
            raise RuntimeError("interface whitelist library does not match the contract")
        if metadata.get("library_version") != INTERFACE_LIBRARY_VERSION:
            raise RuntimeError("interface whitelist library version does not match the contract")
        interface = metadata.get("interface")
        if not isinstance(interface, dict):
            raise RuntimeError("interface whitelist artifact is missing the interface envelope")
        if interface.get("schema_version") != INTERFACE_SCHEMA_VERSION:
            raise RuntimeError("interface whitelist envelope version does not match the contract")
        if interface.get("kind") != INTERFACE_KIND:
            raise RuntimeError("interface whitelist kind does not match the contract")
        if interface.get("program_max_chars") != INTERFACE_PROGRAM_MAX_CHARS:
            raise RuntimeError("interface whitelist program limit does not match the contract")
        if interface.get("program_downgrade_chars") != INTERFACE_PROGRAM_DOWNGRADE_CHARS:
            raise RuntimeError(
                "interface whitelist downgrade limit does not match the contract"
            )
        self._verify_free_view(metadata)
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        if digest != metadata.get("prompt_sha256"):
            raise RuntimeError("interface system prompt does not match its recorded digest")

    def _verify_free_view(self, metadata: dict[str, object]) -> None:
        free_view = metadata.get("free_view")
        components = metadata.get("components")
        if not isinstance(free_view, dict):
            raise RuntimeError("interface whitelist artifact is missing the free view policy")
        component = free_view.get("component")
        if not isinstance(component, str) or not isinstance(components, list):
            raise RuntimeError("interface whitelist free view component is invalid")
        if component not in components:
            raise RuntimeError("free view component is not in the component whitelist")
        pinned = free_view.get("pinned_urls")
        if not isinstance(pinned, list) or not pinned:
            raise RuntimeError("free view policy has no pinned library URLs")
        for item in pinned:
            url = item.get("url") if isinstance(item, dict) else None
            if not isinstance(url, str) or not url.startswith("https://"):
                raise RuntimeError("free view pinned library URL is invalid")
        csp = free_view.get("csp")
        if not isinstance(csp, str) or "connect-src 'none'" not in csp:
            raise RuntimeError("free view policy CSP is invalid")
        kinds = free_view.get("data_ref_kinds")
        if not isinstance(kinds, list) or set(kinds) != set(DATA_REFERENCE_KINDS):
            raise RuntimeError("free view data reference kinds do not match the runtime")
        if free_view.get("data_ref_max_items") != DATA_REFERENCE_MAX_ITEMS:
            raise RuntimeError("free view data reference limit does not match the runtime")
        if free_view.get("data_ref_max_chars") != DATA_REFERENCE_MAX_CHARS:
            raise RuntimeError("free view data reference length does not match the runtime")
        if free_view.get("data_ref_max_id_chars") != DATA_REFERENCE_MAX_ID_CHARS:
            raise RuntimeError("free view data reference id limit does not match the runtime")

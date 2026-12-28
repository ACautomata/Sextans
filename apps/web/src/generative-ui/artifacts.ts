// Build-time artifacts derived from the adapter library and Chinese prompt.
// The generator script writes them; tests compare committed files with these
// fresh values so spec, whitelist and prompt cannot drift from the library.
import { createHash } from "node:crypto";
import {
  ALLOWED_ACTIONS,
  BANNED_TERMS,
  BUILTIN_FUNCTIONS,
  DEFAULT_PROP_OVERRIDES,
  DENIED_ACTIONS,
  INTERFACE_KIND,
  INTERFACE_SCHEMA_VERSION,
  LANG_CORE_VERSION,
  LIBRARY_NAME,
  LIBRARY_VERSION,
  NON_DETERMINISTIC_FUNCTIONS,
  OPENUI_SPEC_SCHEMA_VERSION,
  OPENUI_WHITELIST_SCHEMA_VERSION,
  PROGRAM_DOWNGRADE_CHARS,
  PROGRAM_MAX_CHARS,
  REACT_LANG_VERSION,
  REMOVED_COMPONENTS,
  generativeLibrary,
} from "./library";
import {
  FREE_VIEW_COMPONENT,
  FREE_VIEW_CONTINUE_MAX_CHARS,
  FREE_VIEW_CONTINUE_MESSAGE,
  FREE_VIEW_CSP,
  FREE_VIEW_DEFAULT_HEIGHT,
  FREE_VIEW_MAX_HEIGHT,
  FREE_VIEW_MIN_HEIGHT,
  FREE_VIEW_NAMESPACE_URLS,
  FREE_VIEW_POLICY_NAME,
  PINNED_LIBRARY_URLS,
} from "./free-view/policy";
import {
  FREE_VIEW_DATA_REF_KINDS,
  FREE_VIEW_DATA_REF_MAX,
  FREE_VIEW_DATA_REF_MAX_CHARS,
  FREE_VIEW_DATA_REF_MAX_ID_CHARS,
} from "./free-view/data";
import { PROMPT_VERSION, buildLibrarySystemPrompt } from "./prompt";

export const GENERATOR_PATH = "apps/web/src/generative-ui/generate-openui.node.ts";

function canonical(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    return Object.fromEntries(
      Object.keys(record)
        .sort()
        .map((key) => [key, canonical(record[key])]),
    );
  }
  return value;
}

export function sha256(text: string): string {
  return createHash("sha256").update(text).digest("hex");
}

export interface OpenUiArtifacts {
  specJson: string;
  promptText: string;
  runtimeLibraryJson: string;
  promptSha256: string;
  specSha256: string;
}

function sorted(values: readonly string[]): string[] {
  return [...values].sort();
}

export function buildOpenUiArtifacts(): OpenUiArtifacts {
  const spec = generativeLibrary.toSpec();
  const specSha256 = sha256(JSON.stringify(canonical(spec)));
  const promptText = `${buildLibrarySystemPrompt().trimEnd()}\n`;
  const promptSha256 = sha256(promptText);
  const components = Object.keys(generativeLibrary.components).sort();
  const groups = (generativeLibrary.componentGroups ?? []).map((group) => ({
    name: group.name,
    components: [...group.components],
  }));
  const shared = {
    library: LIBRARY_NAME,
    library_version: LIBRARY_VERSION,
    react_lang_version: REACT_LANG_VERSION,
    lang_core_version: LANG_CORE_VERSION,
    interface: {
      schema_version: INTERFACE_SCHEMA_VERSION,
      kind: INTERFACE_KIND,
      program_max_chars: PROGRAM_MAX_CHARS,
      program_downgrade_chars: PROGRAM_DOWNGRADE_CHARS,
      source_annotation_field: "source_tool_call_ids",
    },
    root: generativeLibrary.root,
    components,
    component_groups: groups,
    functions: sorted(Object.keys(generativeLibrary.functions ?? {})),
    builtin_functions: sorted(BUILTIN_FUNCTIONS),
    allowed_actions: sorted(ALLOWED_ACTIONS),
    denied_actions: sorted(DENIED_ACTIONS),
    non_deterministic_functions: sorted(NON_DETERMINISTIC_FUNCTIONS),
    removed_components: [...REMOVED_COMPONENTS],
    banned_terms: [...BANNED_TERMS],
    localized_defaults: Object.fromEntries(
      Object.entries(DEFAULT_PROP_OVERRIDES).map(([name, props]) => [
        name,
        Object.fromEntries(Object.entries(props).map(([key, value]) => [key, String(value)])),
      ]),
    ),
    free_view: {
      component: FREE_VIEW_COMPONENT,
      min_height: FREE_VIEW_MIN_HEIGHT,
      max_height: FREE_VIEW_MAX_HEIGHT,
      default_height: FREE_VIEW_DEFAULT_HEIGHT,
      policy_name: FREE_VIEW_POLICY_NAME,
      csp: FREE_VIEW_CSP,
      pinned_urls: PINNED_LIBRARY_URLS.map(({ host, url, integrity }) => ({
        host,
        url,
        integrity,
      })),
      namespace_urls: [...FREE_VIEW_NAMESPACE_URLS],
      continue_asking_message: FREE_VIEW_CONTINUE_MESSAGE,
      continue_asking_max_chars: FREE_VIEW_CONTINUE_MAX_CHARS,
      data_ref_kinds: [...FREE_VIEW_DATA_REF_KINDS],
      data_ref_max_items: FREE_VIEW_DATA_REF_MAX,
      data_ref_max_chars: FREE_VIEW_DATA_REF_MAX_CHARS,
      data_ref_max_id_chars: FREE_VIEW_DATA_REF_MAX_ID_CHARS,
    },
    prompt_version: PROMPT_VERSION,
    spec_sha256: specSha256,
    prompt_sha256: promptSha256,
  };
  const specDocument = {
    schema_version: OPENUI_SPEC_SCHEMA_VERSION,
    generator: GENERATOR_PATH,
    ...shared,
    spec,
  };
  const runtimeLibraryDocument = {
    schema_version: OPENUI_WHITELIST_SCHEMA_VERSION,
    generator: GENERATOR_PATH,
    ...shared,
  };
  return {
    specJson: `${JSON.stringify(specDocument, null, 2)}\n`,
    promptText,
    runtimeLibraryJson: `${JSON.stringify(runtimeLibraryDocument, null, 2)}\n`,
    promptSha256,
    specSha256,
  };
}

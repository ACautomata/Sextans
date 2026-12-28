// Adapter over the pinned official OpenUI packages. The official library is
// never forked; this module only registers a hardened view of it: removed
// non-deterministic functions, removed (not yet exposed) components, and
// localized visible defaults.
import "./devtools-guard";
import { createElement } from "react";
import {
  createLibrary,
  type ComponentRenderer,
} from "@openuidev/react-lang";
import {
  componentGroups,
  intelligentComponents,
  library as upstreamLibrary,
} from "@openuidev/intelligent-ui-library";
import { HtmlViewComponent } from "./free-view/HtmlView";
import { FREE_VIEW_COMPONENT } from "./free-view/policy";
import {
  COMPONENT_DESCRIPTIONS,
  COMPONENT_GROUP_NAMES,
  COMPONENT_GROUP_NOTES,
  FUNCTION_DESCRIPTIONS,
} from "./localization";
import { LocalizedCarousel, LocalizedCode } from "./localized-components";
import {
  LocalizedDatePicker,
  LocalizedInput,
  LocalizedPopover,
  LocalizedTimer,
} from "./localized-controls";
import { LOCALIZED_FUNCTION_IMPLEMENTATIONS } from "./localized-functions";
import { MOLECULE3D_COMPONENT, Molecule3DComponent } from "./Molecule3D";

export const LIBRARY_NAME = "@openuidev/intelligent-ui-library";
export const LIBRARY_VERSION = "0.0.7";
export const REACT_LANG_VERSION = "1.4.2";
export const LANG_CORE_VERSION = "1.4.2";
export const INTERFACE_SCHEMA_VERSION = "sextans.interface.v1";
export const INTERFACE_KIND = "openui_lang";
export const PROGRAM_MAX_CHARS = 12000;
/** Programs longer than this soft limit are downgraded to plain text by the presentation gate. */
export const PROGRAM_DOWNGRADE_CHARS = 8000;
export const OPENUI_SPEC_SCHEMA_VERSION = "sextans.openui-spec.v1";
export const OPENUI_WHITELIST_SCHEMA_VERSION = "sextans.openui-whitelist.v1";

/** Functions that would make a controlled program non-deterministic on replay. */
export const NON_DETERMINISTIC_FUNCTIONS = [
  "Random",
  "Pick",
  "Shuffle",
  "Now",
  "Today",
] as const;

/** Components removed from the adapter library (none; HtmlView is overridden). */
export const REMOVED_COMPONENTS: readonly string[] = [];

/** Built-in expression functions provided by @openuidev/lang-core. */
export const BUILTIN_FUNCTIONS = [
  "Count",
  "First",
  "Last",
  "Sum",
  "Avg",
  "Min",
  "Max",
  "Sort",
  "Filter",
  "Round",
  "Abs",
  "Floor",
  "Ceil",
  "Each",
] as const;

/**
 * Built-in action steps the adapter accepts. ToAssistant is the only one the
 * host forwards (as continue-asking after confirmation); OpenUrl, Set and
 * Reset are accepted by validation but never navigate or mutate anything.
 */
export const ALLOWED_ACTIONS = ["ToAssistant", "Set", "Reset", "OpenUrl"] as const;
export const DENIED_ACTIONS = ["Run"] as const;

/** Visible-language terms forbidden in generated interface programs. */
export const BANNED_TERMS = [
  "A2UI",
  "Open Generative UI",
  "CopilotKit",
  "HtmlView",
  "Agent",
  "Skill",
  "LLM",
  "MCP",
  "Loop",
  "HITL",
  "Copilot",
] as const;

/** Visible English defaults overridden through the adapter (never upstream source). */
export const DEFAULT_PROP_OVERRIDES: Record<string, Record<string, unknown>> = {
  Select: { placeholder: "请选择…" },
  Input: { placeholder: "请输入" },
  TextArea: { placeholder: "请输入" },
  Flashcard: { hint: "点击翻转" },
  Timer: { label: "计时器" },
  YouTube: { title: "视频" },
};

type LibraryComponent = (typeof intelligentComponents)[number];

function withDefaultProps(
  component: LibraryComponent,
  defaults: Record<string, unknown>,
): LibraryComponent {
  const Original = component.component as unknown as ComponentRenderer<Record<string, unknown>>;
  const Wrapped: ComponentRenderer<Record<string, unknown>> = (renderProps) => {
    const props = { ...defaults, ...renderProps.props };
    return createElement(Original, { ...renderProps, props });
  };
  return { ...component, component: Wrapped } as unknown as LibraryComponent;
}

const LOCALIZED_RENDERERS: Record<
  string,
  ComponentRenderer<Record<string, unknown>>
> = {
  Code: LocalizedCode as unknown as ComponentRenderer<Record<string, unknown>>,
  Carousel: LocalizedCarousel as unknown as ComponentRenderer<Record<string, unknown>>,
  Input: LocalizedInput as unknown as ComponentRenderer<Record<string, unknown>>,
  DatePicker: LocalizedDatePicker as unknown as ComponentRenderer<Record<string, unknown>>,
  Timer: LocalizedTimer as unknown as ComponentRenderer<Record<string, unknown>>,
  Popover: LocalizedPopover as unknown as ComponentRenderer<Record<string, unknown>>,
};

function localizedDescription(name: string): string {
  const description = COMPONENT_DESCRIPTIONS[name];
  if (!description) {
    throw new Error(`Missing Chinese localization for component ${name}`);
  }
  return description;
}

function localizeGroup(group: (typeof componentGroups)[number]) {
  const name = COMPONENT_GROUP_NAMES[group.name];
  if (!name) {
    throw new Error(`Missing Chinese localization for component group ${group.name}`);
  }
  const upstreamNotes = group.notes ?? [];
  const translated = COMPONENT_GROUP_NOTES[group.name];
  if (translated === undefined) {
    throw new Error(`Missing Chinese localization for notes of group ${group.name}`);
  }
  if (translated.length !== upstreamNotes.length) {
    throw new Error(
      `Chinese localization for notes of group ${group.name} does not match upstream (${translated.length} != ${upstreamNotes.length})`,
    );
  }
  return {
    ...group,
    name,
    ...(group.notes ? { notes: [...translated] } : {}),
  };
}

const removedComponents = new Set<string>(REMOVED_COMPONENTS);
const nonDeterministic = new Set<string>(NON_DETERMINISTIC_FUNCTIONS);

const hardenedComponents = intelligentComponents
  .filter((component) => !removedComponents.has(component.name))
  .map((component) => {
    const description = localizedDescription(component.name);
    if (component.name === FREE_VIEW_COMPONENT) {
      return {
        ...(HtmlViewComponent as unknown as LibraryComponent),
        description,
      } as LibraryComponent;
    }
    const renderer = LOCALIZED_RENDERERS[component.name];
    const localized = {
      ...component,
      description,
      ...(renderer ? { component: renderer } : {}),
    } as LibraryComponent;
    const defaults = DEFAULT_PROP_OVERRIDES[component.name];
    return defaults ? withDefaultProps(localized, defaults) : localized;
  });

const localizedComponentGroups = componentGroups.map((group) => {
  const localized = localizeGroup(group);
  if (group.name === "Media and data" && !localized.components.includes(MOLECULE3D_COMPONENT)) {
    return { ...localized, components: [...localized.components, MOLECULE3D_COMPONENT] };
  }
  return localized;
});

const deterministicFunctions = Object.values(upstreamLibrary.functions ?? {})
  .filter((fn) => !nonDeterministic.has(fn.name))
  .map((fn) => {
    const description = FUNCTION_DESCRIPTIONS[fn.name];
    if (!description) {
      throw new Error(`Missing Chinese localization for function ${fn.name}`);
    }
    const implementation = LOCALIZED_FUNCTION_IMPLEMENTATIONS[fn.name];
    return implementation ? { ...fn, description, fn: implementation } : { ...fn, description };
  });

/** The adapter library rendered by the web app and used to generate artifacts. */
export const generativeLibrary = createLibrary({
  root: "Col",
  components: [
    ...hardenedComponents,
    Molecule3DComponent as unknown as LibraryComponent,
  ],
  componentGroups: localizedComponentGroups,
  functions: deterministicFunctions,
});

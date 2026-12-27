import { Component, useCallback, useMemo, useState, type ReactNode } from "react";
import { Renderer, type OpenUIError } from "@openuidev/react-lang";
import { ThemeProvider } from "@openuidev/intelligent-ui-library";
import { BANNED_TERMS, generativeLibrary } from "./library";
import type { GeneratedInterfaceRecord } from "./types";
import { validateInterface } from "./validate";

export const GENERATED_INTERFACE_FALLBACK_TEXT = "此界面暂不可用，已降级为文字说明。";

const INTERNAL_REASON_TERMS = [
  "classifier",
  "分类器",
  "presentation_classifier",
  "presentation_rules",
  "classifier_unavailable",
  "classifier_timeout",
  "classifier_unparseable",
  "openui",
  "dataref",
  "htmlview",
];

function escapedTermPattern(term: string): RegExp {
  const body = term
    .split(/\s+/)
    .map((part) => part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    .join("\\s+");
  return new RegExp(`(?<![A-Za-z0-9_])${body}(?![A-Za-z0-9_])`, "i");
}

/** Keeps downgrade copy in business language: no banned or internal wording. */
export function businessReason(reason: string): string {
  const cleaned = reason.replace(/\s+/g, " ").trim();
  if (!cleaned) return GENERATED_INTERFACE_FALLBACK_TEXT;
  if (BANNED_TERMS.some((term) => escapedTermPattern(term).test(cleaned))) {
    return GENERATED_INTERFACE_FALLBACK_TEXT;
  }
  const lowered = cleaned.toLowerCase();
  if (INTERNAL_REASON_TERMS.some((term) => lowered.includes(term))) {
    return GENERATED_INTERFACE_FALLBACK_TEXT;
  }
  return cleaned;
}

class GeneratedInterfaceBoundary extends Component<
  { fallback: ReactNode; children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

/**
 * Renders one generated interface with strict validation and plain-text fallback.
 * Only controlled components render here; Query/Mutation and tool providers are
 * never wired. Actions are ignored in this tracer bullet (the only forwarded
 * action will be 继续提问).
 */
export function GeneratedInterface({ record }: { record: GeneratedInterfaceRecord }) {
  const validation = useMemo(() => validateInterface(record.descriptor), [record.descriptor]);
  const [renderFailed, setRenderFailed] = useState(false);
  const handleErrors = useCallback((errors: OpenUIError[]) => {
    if (errors.some((error) => error.severity !== "warning")) setRenderFailed(true);
  }, []);

  if (record.decision === "deny") return null;
  const fallbackText =
    record.decision === "downgrade" ? businessReason(record.reason) : GENERATED_INTERFACE_FALLBACK_TEXT;
  const fallback = (
    <div className="generated-interface-fallback" data-generated-interface="fallback">
      <p>{fallbackText}</p>
    </div>
  );
  if (record.decision !== "allow" || !validation.ok || renderFailed) {
    return (
      <section
        className="generated-interface"
        data-generated-interface="fallback"
        data-interface-id={record.interfaceId}
        data-interface-decision={record.decision}
        aria-label="生成界面"
      >
        {fallback}
      </section>
    );
  }
  return (
    <section
      className="generated-interface"
      data-generated-interface="openui"
      data-interface-id={record.interfaceId}
      data-interface-decision="allow"
      aria-label="生成界面"
    >
      <GeneratedInterfaceBoundary fallback={fallback}>
        <ThemeProvider mode="light">
          <Renderer
            response={validation.program}
            library={generativeLibrary}
            isStreaming={false}
            onError={handleErrors}
            publishObservability={false}
          />
        </ThemeProvider>
      </GeneratedInterfaceBoundary>
    </section>
  );
}

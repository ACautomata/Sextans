import { Component, useCallback, useMemo, useState, type ReactNode } from "react";
import { Renderer, type OpenUIError } from "@openuidev/react-lang";
import { ThemeProvider } from "@openuidev/intelligent-ui-library";
import { continueAskingFromAction } from "./free-view/action";
import { FreeViewContext, type FreeViewBridge } from "./free-view/context";
import { unavailableFreeViewDataResolver, type FreeViewDataResolver } from "./free-view/data";
import { FREE_VIEW_CONTINUE_MAX_CHARS } from "./free-view/policy";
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
  { fallback: ReactNode; onError?: () => void; children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch() {
    this.props.onError?.();
  }

  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

export interface GeneratedInterfaceProps {
  record: GeneratedInterfaceRecord;
  /** Sends the user-edited continue-asking text as a new user message (Workspace path). */
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  /** Resolves authoritative records for free views (issue #153 plugs this in). */
  resolveFreeViewData?: FreeViewDataResolver;
  /**
   * Content rendered instead of the plain-text fallback when the interface is
   * unavailable (downgraded, denied, invalid or failed). Artifact cards pass the
   * native fixed card body here so a failed display degrades to the existing
   * component rather than blank or an extra message.
   */
  fallback?: ReactNode;
  /** Drops the outer card chrome when embedded in a native artifact card body. */
  embedded?: boolean;
  /** Reports a runtime render failure so a host can fall back to its own display. */
  onRenderError?: () => void;
}

/**
 * Renders one generated interface with strict validation and plain-text fallback.
 * Only controlled components and adapter-hardened free views render here;
 * Query/Mutation, browser tool providers and arbitrary frontend tools are never
 * wired. The single forwarded action is 继续提问, and only after an explicit user
 * click, through a visible editable native confirmation input the user sends.
 */
export function GeneratedInterface({
  record,
  onContinueAsking,
  resolveFreeViewData = unavailableFreeViewDataResolver,
  fallback,
  embedded = false,
  onRenderError,
}: GeneratedInterfaceProps) {
  const validation = useMemo(() => validateInterface(record.descriptor), [record.descriptor]);
  const [renderFailed, setRenderFailed] = useState(false);
  const [proposal, setProposal] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const handleErrors = useCallback((errors: OpenUIError[]) => {
    if (errors.some((error) => error.severity !== "warning")) {
      setRenderFailed(true);
      onRenderError?.();
    }
  }, [onRenderError]);
  const requestContinueAsking = useCallback((text: string) => {
    if (!text.trim()) return;
    setProposal(text.trim().slice(0, FREE_VIEW_CONTINUE_MAX_CHARS));
  }, []);
  const hasSourceAnnotation = (record.descriptor.source_tool_call_ids?.length ?? 0) > 0;
  const bridge = useMemo<FreeViewBridge>(
    () => ({
      resolveDataRef: hasSourceAnnotation
        ? unavailableFreeViewDataResolver
        : resolveFreeViewData,
      requestContinueAsking,
    }),
    [hasSourceAnnotation, resolveFreeViewData, requestContinueAsking],
  );
  const handleAction = useCallback((event: unknown) => {
    const text = continueAskingFromAction(event);
    if (text) requestContinueAsking(text);
  }, [requestContinueAsking]);
  const sendProposal = useCallback(async () => {
    if (!proposal || !onContinueAsking) return;
    const text = proposal.trim();
    if (!text) return;
    setSending(true);
    try {
      const result = await onContinueAsking(text);
      if (result !== false) setProposal(null);
    } finally {
      setSending(false);
    }
  }, [onContinueAsking, proposal]);

  if (record.decision === "deny") {
    return fallback !== undefined ? <>{fallback}</> : null;
  }
  const fallbackText =
    record.decision === "downgrade" ? businessReason(record.reason) : GENERATED_INTERFACE_FALLBACK_TEXT;
  const fallbackNode =
    fallback ?? (
      <div className="generated-interface-fallback" data-generated-interface="fallback">
        <p>{fallbackText}</p>
      </div>
    );
  const embeddedClass = embedded ? " generated-interface-embedded" : "";
  if (record.decision !== "allow" || !validation.ok || renderFailed) {
    if (fallback !== undefined) return <>{fallbackNode}</>;
    return (
      <section
        className={`generated-interface${embeddedClass}`}
        data-generated-interface="fallback"
        data-interface-id={record.interfaceId}
        data-interface-decision={record.decision}
        aria-label="生成界面"
      >
        {fallbackNode}
      </section>
    );
  }
  return (
    <section
      className={`generated-interface${embeddedClass}`}
      data-generated-interface="openui"
      data-interface-id={record.interfaceId}
      data-interface-decision="allow"
      aria-label="生成界面"
    >
      <GeneratedInterfaceBoundary
        fallback={fallbackNode}
        onError={() => {
          setRenderFailed(true);
          onRenderError?.();
        }}
      >
        <FreeViewContext.Provider value={bridge}>
          <ThemeProvider mode="light">
            <Renderer
              response={validation.program}
              library={generativeLibrary}
              isStreaming={false}
              onAction={handleAction}
              onError={handleErrors}
              publishObservability={false}
            />
          </ThemeProvider>
        </FreeViewContext.Provider>
      </GeneratedInterfaceBoundary>
      {proposal !== null && (
        <div className="generated-interface-continue" data-continue-asking="prompt">
          <label htmlFor={`continue-asking-${record.interfaceId}`}>继续提问内容</label>
          <textarea
            id={`continue-asking-${record.interfaceId}`}
            rows={3}
            maxLength={FREE_VIEW_CONTINUE_MAX_CHARS}
            value={proposal}
            onChange={(event) => setProposal(event.target.value)}
          />
          <div className="generated-interface-continue-actions">
            <button
              type="button"
              onClick={() => void sendProposal()}
              disabled={!onContinueAsking || sending || !proposal.trim()}
            >
              发送
            </button>
            <button type="button" onClick={() => setProposal(null)} disabled={sending}>
              取消
            </button>
          </div>
        </div>
      )}
    </section>
  );
}

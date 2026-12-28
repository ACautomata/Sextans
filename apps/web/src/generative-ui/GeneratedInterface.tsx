import { Component, useCallback, useMemo, useState, type ReactNode } from "react";
import { Renderer, type OpenUIError } from "@openuidev/react-lang";
import { ThemeProvider } from "@openuidev/intelligent-ui-library";
import {
  CONTINUE_ASKING_MAX_CHARS,
  continueAskingFromAction,
} from "./continue-asking";
import { FreeViewContext, type FreeViewBridge } from "./legacy/context";
import {
  unavailableFreeViewDataResolver,
  type FreeViewDataResolver,
} from "./legacy/data";
import { legacyLibrary } from "./legacy/library";
import {
  isLegacyFreeViewProgram,
  validateLegacyInterface,
} from "./legacy/validate";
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

/** Keeps fallback copy in business language: no banned or internal wording. */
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
  /** Legacy archive replay only: resolves dataRef records for archived free views. */
  resolveFreeViewData?: FreeViewDataResolver;
  /**
   * Native read-only body rendered alongside the Chinese fallback reason when
   * the interface is denied, downgraded, invalid or fails to render. Callers pass
   * native query-record or artifact bodies here so fallback never blanks content.
   */
  fallback?: ReactNode;
  /** Drops the outer card chrome when embedded in a native artifact card body. */
  embedded?: boolean;
  /** Reports a runtime render failure so a host can fall back to its own display. */
  onRenderError?: () => void;
}

/**
 * Renders one generated interface with strict validation and native read-only
 * fallback plus a Chinese business reason (never blank, never role="alert").
 * New paths validate and render against generativeLibrary only and never mount
 * a free-view sandbox, inject host records or touch window.__SEXTANS_DATA__.
 * Only archived records (`record.archived === true`) whose program calls the
 * retired free view take the isolated legacy replay bridge.
 */
export function GeneratedInterface({
  record,
  onContinueAsking,
  resolveFreeViewData = unavailableFreeViewDataResolver,
  fallback,
  embedded = false,
  onRenderError,
}: GeneratedInterfaceProps) {
  const legacy = record.archived === true && isLegacyFreeViewProgram(record.descriptor.program);
  const validation = useMemo(
    () =>
      legacy
        ? validateLegacyInterface(record.descriptor)
        : validateInterface(record.descriptor),
    [legacy, record.descriptor],
  );
  const [renderFailed, setRenderFailed] = useState(false);
  const [proposal, setProposal] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const handleErrors = useCallback(
    (errors: OpenUIError[]) => {
      if (errors.some((error) => error.severity !== "warning")) {
        setRenderFailed(true);
        onRenderError?.();
      }
    },
    [onRenderError],
  );
  const requestContinueAsking = useCallback((text: string) => {
    if (!text.trim()) return;
    setProposal(text.trim().slice(0, CONTINUE_ASKING_MAX_CHARS));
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
  const handleAction = useCallback(
    (event: unknown) => {
      const text = continueAskingFromAction(event);
      if (text) requestContinueAsking(text);
    },
    [requestContinueAsking],
  );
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

  const unavailable =
    record.decision !== "allow" || !validation.ok || renderFailed;
  const fallbackReason =
    record.decision !== "allow"
      ? businessReason(record.reason)
      : GENERATED_INTERFACE_FALLBACK_TEXT;
  const embeddedClass = embedded ? " generated-interface-embedded" : "";

  const continuePrompt = proposal !== null && (
    <div className="generated-interface-continue" data-continue-asking="prompt">
      <label htmlFor={`continue-asking-${record.interfaceId}`}>继续提问内容</label>
      <textarea
        id={`continue-asking-${record.interfaceId}`}
        rows={3}
        maxLength={CONTINUE_ASKING_MAX_CHARS}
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
  );

  if (unavailable) {
    const reasonNode = (
      <p className="generated-interface-fallback-reason">{fallbackReason}</p>
    );
    if (fallback !== undefined) {
      return (
        <div
          className={`generated-interface-fallback${embeddedClass}`}
          data-generated-interface="fallback"
          data-interface-id={record.interfaceId}
          data-interface-decision={record.decision}
        >
          {fallback}
          {reasonNode}
        </div>
      );
    }
    return (
      <section
        className={`generated-interface${embeddedClass}`}
        data-generated-interface="fallback"
        data-interface-id={record.interfaceId}
        data-interface-decision={record.decision}
        aria-label="生成界面"
      >
        <div className="generated-interface-fallback">{reasonNode}</div>
      </section>
    );
  }

  const renderer = (
    <ThemeProvider mode="light">
      <Renderer
        response={validation.program}
        library={legacy ? legacyLibrary : generativeLibrary}
        isStreaming={false}
        onAction={handleAction}
        onError={handleErrors}
        publishObservability={false}
      />
    </ThemeProvider>
  );

  return (
    <section
      className={`generated-interface${embeddedClass}`}
      data-generated-interface="openui"
      data-interface-id={record.interfaceId}
      data-interface-decision="allow"
      aria-label="生成界面"
    >
      <GeneratedInterfaceBoundary
        fallback={
          fallback !== undefined ? (
            <>
              {fallback}
              <p className="generated-interface-fallback-reason">
                {GENERATED_INTERFACE_FALLBACK_TEXT}
              </p>
            </>
          ) : (
            <section
              className={`generated-interface${embeddedClass}`}
              data-generated-interface="fallback"
              data-interface-id={record.interfaceId}
              data-interface-decision={record.decision}
              aria-label="生成界面"
            >
              <div className="generated-interface-fallback">
                <p className="generated-interface-fallback-reason">
                  {GENERATED_INTERFACE_FALLBACK_TEXT}
                </p>
              </div>
            </section>
          )
        }
        onError={() => {
          setRenderFailed(true);
          onRenderError?.();
        }}
      >
        {legacy ? (
          <FreeViewContext.Provider value={bridge}>{renderer}</FreeViewContext.Provider>
        ) : (
          renderer
        )}
      </GeneratedInterfaceBoundary>
      {continuePrompt}
    </section>
  );
}

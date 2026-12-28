// Adapter override of the official HtmlView: keeps the upstream sandbox
// semantics (sandbox="allow-scripts", srcDoc, no same-origin, no eval, height
// 80–2400 px, lazy loading, no referrer) while applying the adapter's stricter
// CSP, pinned URL allowlist, Trusted Types policy, Chinese copy and required
// dataRef prop. The official package is never modified.
import { createElement, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { defineComponent, useIsStreaming } from "@openuidev/react-lang";
import { z } from "zod/v4";
import { FreeViewContext } from "./context";
import { normalizeDataRef, unavailableFreeViewDataResolver } from "./data";
import {
  FREE_VIEW_BORDER,
  FREE_VIEW_CONTINUE_MAX_CHARS,
  FREE_VIEW_CONTINUE_MESSAGE,
  FREE_VIEW_DEFAULT_HEIGHT,
  FREE_VIEW_MAX_HEIGHT,
  FREE_VIEW_MIN_HEIGHT,
  FREE_VIEW_PLACEHOLDER,
  FREE_VIEW_SCHEME_MESSAGE,
  FREE_VIEW_HEIGHT_MESSAGE,
  FREE_VIEW_MEASURE_MESSAGE,
  FREE_VIEW_TITLE_DEFAULT,
  buildFreeViewSrcDoc,
  clampFreeViewHeight,
  serializeInjectedData,
} from "./policy";

export const FREE_VIEW_UNAVAILABLE_TEXT = "数据引用暂不可用，无法显示自由视图。";

export const HtmlViewSchema = z.object({
  html: z.string(),
  dataRef: z.union([z.string().min(1), z.array(z.string().min(1)).min(1)]),
  height: z.number().optional(),
  title: z.string().optional(),
});

export const HTML_VIEW_DESCRIPTION =
  "仅用于历史归档只读回放：在沙箱 iframe 中展示按引用注入的权威记录，不参与新界面生成。";

export interface HardenedHtmlViewProps {
  html: string;
  height?: number;
  title?: string;
  pending: boolean;
  data: unknown;
  onContinueAsking?: (text: string) => void;
}

function createFreeViewToken(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `free-view-${Math.random().toString(36).slice(2)}-${Date.now().toString(36)}`;
}

interface FreeViewMessage {
  type?: unknown;
  height?: unknown;
  text?: unknown;
  token?: unknown;
  scheme?: unknown;
}

/** Renders the sandboxed iframe; every host-side message is source-checked. */
export function HardenedHtmlView({
  html,
  height,
  title,
  pending,
  data,
  onContinueAsking,
}: HardenedHtmlViewProps) {
  const frameRef = useRef<HTMLIFrameElement>(null);
  const tokenRef = useRef<string | null>(null);
  if (tokenRef.current === null) tokenRef.current = createFreeViewToken();
  const token = tokenRef.current;
  const [measured, setMeasured] = useState<number | null>(null);
  const fixed = clampFreeViewHeight(height);
  const dataKey = useMemo(() => serializeInjectedData(data), [data]);
  const srcDoc = useMemo(
    () => buildFreeViewSrcDoc({ html, data, scheme: "light", token }),
    // dataKey captures the serialized payload identity for the srcDoc.
    [html, dataKey, token],
  );

  const sendHostMessages = useCallback(() => {
    const target = frameRef.current?.contentWindow;
    if (!target) return;
    target.postMessage({ type: FREE_VIEW_SCHEME_MESSAGE, scheme: "light" }, "*");
    if (fixed === null) target.postMessage(FREE_VIEW_MEASURE_MESSAGE, "*");
  }, [fixed]);

  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      const target = frameRef.current?.contentWindow;
      if (!target || event.source !== target) return;
      const payload = event.data as FreeViewMessage | null;
      if (!payload || typeof payload !== "object") return;
      if (payload.type === FREE_VIEW_HEIGHT_MESSAGE) {
        if (fixed !== null) return;
        if (typeof payload.height !== "number" || !Number.isFinite(payload.height)) return;
        setMeasured(
          Math.min(
            FREE_VIEW_MAX_HEIGHT,
            Math.max(FREE_VIEW_MIN_HEIGHT, payload.height + FREE_VIEW_BORDER),
          ),
        );
        return;
      }
      if (payload.type === FREE_VIEW_CONTINUE_MESSAGE) {
        if (payload.token !== token) return;
        if (typeof payload.text !== "string") return;
        const text = payload.text.trim();
        if (!text || text.length > FREE_VIEW_CONTINUE_MAX_CHARS) return;
        onContinueAsking?.(text);
      }
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [fixed, token, onContinueAsking]);

  const boxHeight = fixed ?? measured ?? FREE_VIEW_DEFAULT_HEIGHT;
  return createElement(
    "div",
    {
      className: "free-view",
      "data-free-view": "root",
      style: { height: `${boxHeight}px` },
    },
    pending
      ? createElement(
          "div",
          { className: "free-view-wait", "data-free-view": "pending" },
          FREE_VIEW_PLACEHOLDER,
        )
      : createElement("iframe", {
          ref: frameRef,
          key: token,
          className: "free-view-frame",
          "data-free-view": "frame",
          title: title || FREE_VIEW_TITLE_DEFAULT,
          sandbox: "allow-scripts",
          srcDoc,
          onLoad: sendHostMessages,
          referrerPolicy: "no-referrer",
          loading: "lazy",
        }),
  );
}

export const HtmlViewComponent = defineComponent({
  name: "HtmlView",
  props: HtmlViewSchema,
  description: HTML_VIEW_DESCRIPTION,
  component: function HtmlViewRenderer({ props }) {
    const streaming = useIsStreaming();
    const bridge = useContext(FreeViewContext);
    const refs = normalizeDataRef(props.dataRef);
    if (!refs) {
      return createElement(
        "div",
        { className: "generated-interface-fallback", "data-free-view": "unavailable" },
        createElement("p", null, FREE_VIEW_UNAVAILABLE_TEXT),
      );
    }
    const resolver = bridge?.resolveDataRef ?? unavailableFreeViewDataResolver;
    const resolution = resolver(refs);
    if (!resolution.ok) {
      return createElement(
        "div",
        { className: "generated-interface-fallback", "data-free-view": "unavailable" },
        createElement("p", null, FREE_VIEW_UNAVAILABLE_TEXT),
      );
    }
    return createElement(HardenedHtmlView, {
      html: typeof props.html === "string" ? props.html : "",
      height: props.height,
      title: props.title,
      pending: streaming,
      data: resolution.data,
      onContinueAsking: bridge?.requestContinueAsking,
    });
  },
});


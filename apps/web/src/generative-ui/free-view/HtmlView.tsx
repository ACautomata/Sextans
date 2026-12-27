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
  "自由视图：在沙箱 iframe 中运行 HTML/CSS/JS 展示权威数据。必须通过 dataRef 引用当前研发任务中已有的权威记录，格式为 kind:record-id，kind 只能是 query_record、artifact、hot_note、team_board、memory_index、activity_timeline、review_record、validation_report，可传字符串或字符串数组（最多 8 个）；数据由宿主注入 window.__SEXTANS_DATA__ = { refs, records: [{ ref, kind, id, data }] }，不得在 html 中内联任务数据、科学数值、SMILES 或坐标。html 中只能出现白名单固定库 URL（见提示词），不得出现其他外部 URL、query 或 fragment；运行时用 window.__SEXTANS_TRUST__.createScriptURL(固定URL) 加载库，禁止 eval、fetch、XHR、WebSocket、iframe、form。唯一动作是继续提问：只能在用户点击处理中调用 window.__SEXTANS_CONTINUE_ASKING__(提议文本)，不要直接 postMessage。height 为 80 到 2400 像素，省略则自适应。展示 3D 分子时必须通过 dataRef 引用包含权威构象的分子查询记录（来自设置了 include_conformer=true 的物性计算），渲染脚本只从 window.__SEXTANS_DATA__ 的 data.output.results[*].conformer 读取 atoms/bonds 坐标；不得内联坐标数字、原子坐标表、Float32Array 几何缓冲或 SMILES 字面量，不得在页面内由结构文本生成几何或使用示意性近似几何；构象缺失或带 conformer_error 时显示中文文字或表格说明。";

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


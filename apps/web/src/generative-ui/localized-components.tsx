// Adapter renderers for official components whose visible default copy is
// hard-coded inside the upstream package. Only the small localizable surface is
// replaced; the component schemas and prop contracts stay those of the pinned
// library.
import { useEffect, useRef, useState, type CSSProperties } from "react";
import type { ComponentRenderer } from "@openuidev/react-lang";

type AdapterProps = Parameters<ComponentRenderer<Record<string, unknown>>>[0];

type CopyState = "idle" | "copied" | "failed";

const COPY_STATES: Record<CopyState, { text: string; label: string }> = {
  idle: { text: "复制", label: "复制代码" },
  copied: { text: "已复制", label: "已复制" },
  failed: { text: "复制失败", label: "复制失败" },
};

const CODE_ROOT_STYLE: CSSProperties = {
  boxSizing: "border-box",
  minWidth: 0,
  overflow: "hidden",
  border: "1px solid var(--openui-intelligent-border, color-mix(in srgb, currentColor 10%, transparent))",
  borderRadius: "var(--openui-intelligent-radius-lg, 12px)",
  background: "var(--openui-intelligent-surface, color-mix(in srgb, currentColor 4%, transparent))",
};

const CODE_HEAD_STYLE: CSSProperties = {
  display: "flex",
  alignItems: "center",
  justifyContent: "space-between",
  padding: "6px 8px 6px 14px",
  borderBottom: "1px solid var(--openui-intelligent-border, color-mix(in srgb, currentColor 10%, transparent))",
  color: "var(--openui-intelligent-muted, color-mix(in srgb, currentColor 60%, transparent))",
  fontSize: 12,
};

const CODE_COPY_STYLE: CSSProperties = {
  padding: "4px 8px",
  border: "none",
  borderRadius: 6,
  background: "none",
  color: "inherit",
  font: "inherit",
  cursor: "pointer",
};

const CODE_PRE_STYLE: CSSProperties = {
  boxSizing: "border-box",
  margin: 0,
  padding: "14px 16px",
  overflowX: "auto",
  font: "13px/1.6 var(--openui-intelligent-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace)",
};

export function LocalizedCode({ props }: AdapterProps) {
  const code = String(props.code ?? "");
  const language =
    typeof props.language === "string" && props.language.trim()
      ? props.language
      : "代码";
  const [state, setState] = useState<CopyState>("idle");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  const show = (next: CopyState) => {
    setState(next);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setState("idle"), 1500);
  };
  const copy = async () => {
    try {
      if (typeof navigator === "undefined" || !navigator.clipboard?.writeText) {
        throw new Error("clipboard unavailable");
      }
      await navigator.clipboard.writeText(code);
      show("copied");
    } catch {
      show("failed");
    }
  };
  const labels = COPY_STATES[state];
  return (
    <div className="openui-intelligent-code" style={CODE_ROOT_STYLE}>
      <div className="openui-intelligent-code-head" style={CODE_HEAD_STYLE}>
        <span>{language}</span>
        <button
          type="button"
          className="openui-intelligent-code-copy"
          aria-label={labels.label}
          onClick={() => void copy()}
          style={CODE_COPY_STYLE}
        >
          {labels.text}
        </button>
      </div>
      <pre className="openui-intelligent-code-pre" style={CODE_PRE_STYLE}>
        <code>{code}</code>
      </pre>
    </div>
  );
}

const CAROUSEL_TRACK_STYLE: CSSProperties = {
  display: "flex",
  overflowX: "auto",
  scrollSnapType: "x mandatory",
  padding: "4px 0",
  overscrollBehaviorX: "contain",
};

const CAROUSEL_ITEM_STYLE: CSSProperties = {
  flex: "none",
  minWidth: 0,
  display: "flex",
  flexDirection: "column",
  scrollSnapAlign: "start",
};

const CAROUSEL_BUTTON_STYLE: CSSProperties = {
  position: "absolute",
  top: "50%",
  transform: "translateY(-50%)",
  width: 34,
  height: 34,
  borderRadius: 999,
  border: "1px solid var(--openui-intelligent-border, color-mix(in srgb, currentColor 10%, transparent))",
  background: "var(--openui-intelligent-glass, color-mix(in srgb, Canvas 70%, transparent))",
  color: "inherit",
  cursor: "pointer",
  zIndex: 1,
};

export function LocalizedCarousel({ props, renderNode }: AdapterProps) {
  const trackRef = useRef<HTMLDivElement>(null);
  const raw = props.children;
  const items = (Array.isArray(raw) ? raw.flat(Infinity) : []).filter(
    (item) => item != null,
  );
  const width = Math.min(640, Math.max(80, Number(props.itemWidth ?? 240)));
  const gap = props.gap == null ? 8 : Math.max(0, Number(props.gap)) * 4;
  const scroll = (direction: -1 | 1) => {
    const track = trackRef.current;
    if (track && typeof track.scrollBy === "function") {
      track.scrollBy({ left: direction * width, behavior: "smooth" });
    }
  };
  return (
    <div
      className="openui-intelligent-carousel"
      data-localized-carousel=""
      style={{ position: "relative", minWidth: 0 }}
    >
      <div
        ref={trackRef}
        role="region"
        aria-label="可横向滚动内容"
        tabIndex={0}
        style={{ ...CAROUSEL_TRACK_STYLE, gap }}
      >
        {items.map((item, index) => (
          <div
            key={index}
            className="openui-intelligent-carousel-item"
            style={{ ...CAROUSEL_ITEM_STYLE, width }}
          >
            {renderNode(item)}
          </div>
        ))}
      </div>
      <button
        type="button"
        aria-label="上一项"
        onClick={() => scroll(-1)}
        style={{ ...CAROUSEL_BUTTON_STYLE, left: 8 }}
      >
        <span aria-hidden="true">‹</span>
      </button>
      <button
        type="button"
        aria-label="下一项"
        onClick={() => scroll(1)}
        style={{ ...CAROUSEL_BUTTON_STYLE, right: 8 }}
      >
        <span aria-hidden="true">›</span>
      </button>
    </div>
  );
}

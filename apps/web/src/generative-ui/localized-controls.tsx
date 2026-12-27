// Adapter-localized replacements for upstream components whose visible copy is
// hard-coded in English (Input numeric validation, DatePicker/Calendar,
// Timer buttons, Popover accessible name). The component schemas and prop
// contracts stay those of the pinned upstream library; only the renderer is
// replaced in the adapter, using the public @openuidev/react-lang hooks.
import {
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import {
  parseStructuredRules,
  useStateField,
  useFormValidation,
  useIsStreaming,
  type ComponentRenderer,
  type ParsedRule,
} from "@openuidev/react-lang";
import { FREE_VIEW_COMPONENT } from "./free-view/policy";

type AdapterProps = Parameters<ComponentRenderer<Record<string, unknown>>>[0];

const BORDER = "1px solid var(--openui-intelligent-border, color-mix(in srgb, currentColor 12%, transparent))";
const SURFACE = "var(--openui-intelligent-surface, color-mix(in srgb, currentColor 3%, transparent))";
const MUTED = "var(--openui-intelligent-muted, color-mix(in srgb, currentColor 60%, transparent))";
const DANGER = "var(--openui-danger, #c0362c)";
const RADIUS = "var(--openui-intelligent-radius-lg, 10px)";

const FIELD_ROOT_STYLE: CSSProperties = {
  display: "flex",
  flexDirection: "column",
  gap: 8,
  minWidth: 0,
};

const FIELD_LABEL_STYLE: CSSProperties = {
  fontWeight: 560,
  fontSize: 14,
  lineHeight: 1.4,
  overflowWrap: "anywhere",
};

const FIELD_CONTROL_STYLE: CSSProperties = {
  boxSizing: "border-box",
  width: "100%",
  padding: "8px 12px",
  border: BORDER,
  borderRadius: RADIUS,
  background: SURFACE,
  color: "inherit",
  font: "inherit",
};

const FIELD_ERROR_STYLE: CSSProperties = {
  display: "flex",
  alignItems: "center",
  gap: 6,
  color: DANGER,
  fontSize: 13,
  lineHeight: "18px",
};

/** Upstream lang-core validation messages translated for visible field errors. */
function localizeRuleError(message: string | undefined): string | undefined {
  if (!message) return undefined;
  const exact: Record<string, string> = {
    "This field is required": "此项为必填项",
    "At least one option is required": "请至少选择一项",
    "Please enter a valid email": "请输入有效的邮箱地址",
    "Please enter a valid URL": "请输入有效的网址",
    "Must be a number": "必须为数字",
    "Invalid format": "格式不正确",
  };
  if (exact[message]) return exact[message];
  let match = /^Must be at least (.+) characters$/.exec(message);
  if (match) return `至少需要 ${match[1]} 个字符`;
  match = /^Must be no more than (.+) characters$/.exec(message);
  if (match) return `最多允许 ${match[1]} 个字符`;
  match = /^Must be at least (.+)$/.exec(message);
  if (match) return `不能小于 ${match[1]}`;
  match = /^Must be no more than (.+)$/.exec(message);
  if (match) return `不能大于 ${match[1]}`;
  return message;
}

interface LocalizedFieldRules {
  required: boolean;
  error: string | undefined;
  check: () => void;
  clear: () => void;
}

function patternSource(rule: ParsedRule): ParsedRule {
  if (rule.type !== "pattern" || typeof rule.arg !== "string") return rule;
  const [, source, flags] = /^\/(.+)\/([dgimsuvy]*)$/s.exec(rule.arg) ?? [];
  if (!source) return rule;
  const kept = flags?.replace(/[^ims]/g, "");
  const arg = kept ? `(?${kept}:${source})` : source;
  try {
    new RegExp(arg);
    return { ...rule, arg };
  } catch {
    return { ...rule, arg: "(?!)" };
  }
}

/** Public-hook equivalent of the upstream private field rules integration. */
function useLocalizedFieldRules(
  name: string,
  rules: unknown,
  value: unknown,
): LocalizedFieldRules {
  const form = useFormValidation();
  const slot = `${name}\u0000${useId()}`;
  const parsed = useMemo(
    () => parseStructuredRules(rules).map(patternSource),
    [JSON.stringify(rules ?? null)],
  );
  const latest = useRef(value);
  latest.current = value;
  const active = !!form && parsed.length > 0;
  const register = form?.registerField;
  const unregister = form?.unregisterField;
  useEffect(() => {
    if (!register || !unregister || parsed.length === 0) return;
    register(slot, parsed, () => latest.current);
    return () => unregister(slot);
  }, [register, unregister, slot, parsed]);
  return {
    required: active && parsed.some((rule) => rule.type === "required"),
    error: active ? localizeRuleError(form.errors[slot]) : undefined,
    check: () => {
      if (active) form.validateField(slot, latest.current, parsed);
    },
    clear: () => {
      if (active) form.clearFieldError(slot);
    },
  };
}

function LocalizedField({
  label,
  required,
  error,
  children,
}: {
  label?: string;
  required: boolean;
  error?: string;
  children: ReactNode;
}) {
  if (!label && !error) return <>{children}</>;
  return (
    <div className="openui-intelligent-field" style={FIELD_ROOT_STYLE}>
      {label ? (
        <span className="openui-intelligent-field-label" style={FIELD_LABEL_STYLE}>
          {label}
          {required ? (
            <span aria-hidden="true" style={{ marginLeft: 2 }}>
              *
            </span>
          ) : null}
        </span>
      ) : null}
      {children}
      {error ? (
        <span
          role="alert"
          className="openui-intelligent-field-error"
          style={FIELD_ERROR_STYLE}
        >
          {error}
        </span>
      ) : null}
    </div>
  );
}

const GROUPED = /^[+-]?(\d{1,3}(,\d{3})+|\d{1,2}(,\d{2})+,\d{3})(\.\d*)?$/;

/** A typed number: plain decimals and exponents, with thousands commas. */
function readNumber(text: string): number {
  if (text.includes(",") && !GROUPED.test(text.trim())) return Number.NaN;
  const plain = text.replace(/,/g, "").trim();
  return /^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i.test(plain) ? Number(plain) : Number.NaN;
}

export function LocalizedInput({ props, statementId }: AdapterProps) {
  const name =
    statementId ||
    (typeof props.label === "string" && props.label) ||
    (typeof props.placeholder === "string" && props.placeholder) ||
    "输入框";
  const field = useStateField<string | number | null>(
    name,
    (props.value ?? "") as string | number | null,
  );
  const numeric = props.type === "number";
  const [draft, setDraft] = useState<string | null>(null);
  const [typed, setTyped] = useState("");
  const checked =
    numeric && typeof field.value === "number"
      ? readNumber(typed) === field.value
        ? typed
        : String(field.value)
      : field.value;
  const rules = useLocalizedFieldRules(name, props.rules, checked);
  const unreadable =
    numeric && !!draft?.trim() && !Number.isFinite(readNumber(draft));
  const [showUnreadable, setShowUnreadable] = useState(false);
  const stored = field.value;
  useEffect(() => {
    const matches = (text: string) =>
      text.trim() === "" ? stored == null : Object.is(readNumber(text), stored);
    setDraft((text) => (text === null || matches(text) ? text : null));
  }, [stored]);
  const error = rules.error ?? (unreadable && showUnreadable ? "请输入数字" : undefined);
  const label = typeof props.label === "string" ? props.label : undefined;
  const placeholder = typeof props.placeholder === "string" ? props.placeholder : undefined;
  return (
    <LocalizedField label={label} required={rules.required} error={error}>
      <input
        type="text"
        inputMode={numeric ? "decimal" : undefined}
        value={draft ?? String(field.value ?? "")}
        placeholder={placeholder}
        aria-label={label ? label : placeholder}
        aria-required={rules.required || undefined}
        aria-invalid={error ? true : undefined}
        onChange={(event) => {
          rules.clear();
          setShowUnreadable(false);
          const text = event.target.value;
          if (!numeric) {
            field.setValue(text);
            return;
          }
          setDraft(text);
          setTyped(text.replace(/,/g, "").trim());
          const parsed = readNumber(text);
          if (text.trim() === "") field.setValue(null);
          else if (Number.isFinite(parsed)) field.setValue(parsed);
        }}
        onBlur={() => {
          if (unreadable) {
            setShowUnreadable(true);
            return;
          }
          setDraft(null);
          rules.check();
        }}
        style={{
          ...FIELD_CONTROL_STYLE,
          borderColor: error ? DANGER : undefined,
        }}
      />
    </LocalizedField>
  );
}

const DATE = /^\d{4}-\d{2}-\d{2}$/;
const pad = (value: number) => String(value).padStart(2, "0");

function toDate(text: unknown): Date | undefined {
  if (typeof text !== "string" || !DATE.test(text)) return undefined;
  const [year, month, day] = text.split("-").map(Number);
  const date = new Date(year, month - 1, day);
  date.setFullYear(year);
  return date.getMonth() === month - 1 ? date : undefined;
}

function toIso(date: Date): string {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

const MONTH_NAMES = [
  "一月",
  "二月",
  "三月",
  "四月",
  "五月",
  "六月",
  "七月",
  "八月",
  "九月",
  "十月",
  "十一月",
  "十二月",
];
const WEEKDAY_NAMES = ["一", "二", "三", "四", "五", "六", "日"];
const FULL_WEEKDAY_NAMES = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"];

function formatChineseDate(date: Date): string {
  return `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日`;
}

function spokenDate(text: string): string {
  const date = toDate(text);
  return date ? formatChineseDate(date) : text;
}

function outOfRange(text: string, min: unknown, max: unknown): string | undefined {
  if (!text) return undefined;
  if (typeof min === "string" && DATE.test(min) && text < min) {
    return `请选择 ${spokenDate(min)} 或更晚的日期`;
  }
  if (typeof max === "string" && DATE.test(max) && text > max) {
    return `请选择 ${spokenDate(max)} 或更早的日期`;
  }
  return undefined;
}

const CALENDAR_STYLE: CSSProperties = {
  position: "absolute",
  top: "calc(100% + 4px)",
  left: 0,
  zIndex: 30,
  minWidth: 280,
  padding: 12,
  border: BORDER,
  borderRadius: 12,
  background: "var(--openui-intelligent-canvas, Canvas)",
  boxShadow: "0 8px 24px color-mix(in srgb, black 18%, transparent)",
};

const CALENDAR_HEAD_STYLE: CSSProperties = {
  display: "flex",
  alignItems: "center",
  gap: 6,
  marginBottom: 8,
};

const CALENDAR_NAV_STYLE: CSSProperties = {
  border: BORDER,
  borderRadius: 6,
  background: "none",
  color: "inherit",
  cursor: "pointer",
  padding: "2px 8px",
  font: "inherit",
};

const CALENDAR_SELECT_STYLE: CSSProperties = {
  border: BORDER,
  borderRadius: 6,
  background: "none",
  color: "inherit",
  padding: "2px 4px",
  font: "inherit",
};

const CALENDAR_GRID_STYLE: CSSProperties = {
  display: "grid",
  gridTemplateColumns: "repeat(7, 1fr)",
  gap: 2,
};

const CALENDAR_WEEKDAY_STYLE: CSSProperties = {
  textAlign: "center",
  fontSize: 12,
  color: MUTED,
  padding: "4px 0",
};

function CalendarDay({
  date,
  selected,
  onPick,
}: {
  date: Date;
  selected: string;
  onPick: (date: Date) => void;
}) {
  const iso = toIso(date);
  const dayStyle: CSSProperties = {
    border: "none",
    borderRadius: 6,
    padding: "6px 0",
    cursor: "pointer",
    font: "inherit",
    background: iso === selected ? "var(--openui-intelligent-accent, #2563eb)" : "none",
    color: iso === selected ? "white" : "inherit",
  };
  const weekday = FULL_WEEKDAY_NAMES[(date.getDay() + 6) % 7];
  return (
    <button
      type="button"
      aria-label={`${formatChineseDate(date)} ${weekday}`}
      aria-pressed={iso === selected}
      onClick={() => onPick(date)}
      style={dayStyle}
    >
      {date.getDate()}
    </button>
  );
}

function LocalizedCalendar({
  selected,
  viewMonth,
  onViewMonth,
  onPick,
}: {
  selected: string;
  viewMonth: Date;
  onViewMonth: (next: Date) => void;
  onPick: (date: Date) => void;
}) {
  const year = viewMonth.getFullYear();
  const month = viewMonth.getMonth();
  const first = new Date(year, month, 1);
  const leading = (first.getDay() + 6) % 7;
  const daysInMonth = new Date(year, month + 1, 0).getDate();
  const years = useMemo(() => {
    const values: number[] = [];
    for (let value = 1900; value <= 2100; value += 1) values.push(value);
    return values;
  }, []);
  const move = (delta: number) => onViewMonth(new Date(year, month + delta, 1));
  const cells: Array<Date | null> = [];
  for (let i = 0; i < leading; i += 1) cells.push(null);
  for (let day = 1; day <= daysInMonth; day += 1) cells.push(new Date(year, month, day));
  return (
    <div
      className="openui-localized-calendar"
      role="dialog"
      aria-label="选择日期"
      style={CALENDAR_STYLE}
    >
      <div style={CALENDAR_HEAD_STYLE}>
        <button type="button" aria-label="上个月" onClick={() => move(-1)} style={CALENDAR_NAV_STYLE}>
          ‹
        </button>
        <select
          aria-label="选择月份"
          value={month}
          onChange={(event) => onViewMonth(new Date(year, Number(event.target.value), 1))}
          style={CALENDAR_SELECT_STYLE}
        >
          {MONTH_NAMES.map((name, index) => (
            <option key={name} value={index}>
              {name}
            </option>
          ))}
        </select>
        <select
          aria-label="选择年份"
          value={year}
          onChange={(event) => onViewMonth(new Date(Number(event.target.value), month, 1))}
          style={CALENDAR_SELECT_STYLE}
        >
          {years.map((value) => (
            <option key={value} value={value}>
              {value}年
            </option>
          ))}
        </select>
        <button type="button" aria-label="下个月" onClick={() => move(1)} style={CALENDAR_NAV_STYLE}>
          ›
        </button>
      </div>
      <div style={CALENDAR_GRID_STYLE} role="row">
        {WEEKDAY_NAMES.map((name) => (
          <span key={name} style={CALENDAR_WEEKDAY_STYLE}>
            {name}
          </span>
        ))}
      </div>
      <div style={CALENDAR_GRID_STYLE}>
        {cells.map((date, index) =>
          date ? (
            <CalendarDay key={toIso(date)} date={date} selected={selected} onPick={onPick} />
          ) : (
            <span key={`blank-${index}`} />
          ),
        )}
      </div>
    </div>
  );
}

export function LocalizedDatePicker({ props, statementId }: AdapterProps) {
  const label = typeof props.label === "string" ? props.label : undefined;
  const name = statementId || label || "日期";
  const field = useStateField<string | undefined>(
    name,
    props.value as string | undefined,
  );
  const rules = useLocalizedFieldRules(name, props.rules, field.value);
  const [isOpen, setIsOpen] = useState(false);
  const [rangeError, setRangeError] = useState<string | undefined>(undefined);
  const stored = typeof field.value === "string" ? field.value : "";
  const storedDate = toDate(stored);
  const storedError =
    stored && !storedDate ? `“${stored}”不是有效日期` : outOfRange(stored, props.min, props.max);
  const [viewMonth, setViewMonth] = useState(() => {
    const base = storedDate ?? new Date();
    return new Date(base.getFullYear(), base.getMonth(), 1);
  });
  const rootRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!isOpen) return;
    const onPointer = (event: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setIsOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) setIsOpen(false);
    };
    document.addEventListener("pointerdown", onPointer);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      window.removeEventListener("keydown", onKey);
    };
  }, [isOpen]);
  const error = rangeError ?? storedError ?? rules.error;
  const pick = (date: Date) => {
    const text = toIso(date);
    const problem = outOfRange(text, props.min, props.max);
    setRangeError(problem);
    if (problem) return;
    rules.clear();
    field.setValue(text);
    setIsOpen(false);
  };
  const triggerText = storedDate ? formatChineseDate(storedDate) : "选择日期";
  return (
    <LocalizedField label={label} required={rules.required} error={error}>
      <div ref={rootRef} style={{ position: "relative", minWidth: 0 }}>
        <button
          type="button"
          className="openui-date-picker-trigger"
          aria-label={label || "选择日期"}
          aria-haspopup="dialog"
          aria-expanded={isOpen}
          aria-required={rules.required || undefined}
          aria-invalid={error ? true : undefined}
          onClick={() => {
            if (!isOpen) {
              const base = storedDate ?? new Date();
              setViewMonth(new Date(base.getFullYear(), base.getMonth(), 1));
            }
            setIsOpen((open) => !open);
          }}
          style={{
            ...FIELD_CONTROL_STYLE,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            cursor: "pointer",
            borderColor: error ? DANGER : undefined,
            textAlign: "left",
          }}
        >
          <span>{triggerText}</span>
          <span aria-hidden="true">▾</span>
        </button>
        {isOpen ? (
          <LocalizedCalendar
            selected={storedDate ? toIso(storedDate) : ""}
            viewMonth={viewMonth}
            onViewMonth={setViewMonth}
            onPick={pick}
          />
        ) : null}
      </div>
    </LocalizedField>
  );
}

function clock(seconds: number): string {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const secs = seconds % 60;
  const mm = hours ? pad(minutes) : String(minutes);
  return `${hours ? `${hours}:` : ""}${mm}:${pad(secs)}`;
}

const TIMER_BUTTON_STYLE: CSSProperties = {
  border: BORDER,
  borderRadius: 6,
  padding: "4px 10px",
  background: "none",
  color: "inherit",
  font: "inherit",
  cursor: "pointer",
};

export function LocalizedTimer({ props, statementId }: AdapterProps) {
  const label = typeof props.label === "string" ? props.label : "计时器";
  const name = statementId || label;
  const field = useStateField<number>(name, (props.seconds ?? 0) as number);
  const streaming = useIsStreaming();
  const seconds = typeof field.value === "number" ? field.value : Number(field.value);
  const left = Number.isFinite(seconds) ? Math.max(0, Math.floor(seconds)) : 0;
  const [running, setRunning] = useState(false);
  const [startedAt, setStartedAt] = useState<number | null>(null);
  const own = useRef(left);
  const live = useRef({ left, setValue: field.setValue });
  live.current = { left, setValue: field.setValue };
  useEffect(() => {
    if (left === own.current) return;
    own.current = left;
    setStartedAt((at) => (at === null ? at : running ? left : null));
  }, [left, running]);
  useEffect(() => {
    if (!running) return;
    const id = setInterval(() => {
      const next = Math.max(0, live.current.left - 1);
      live.current.left = next;
      own.current = next;
      live.current.setValue(next);
      if (next === 0) setRunning(false);
    }, 1000);
    return () => clearInterval(id);
  }, [running]);
  const toggle = () => {
    if (!running && startedAt === null) setStartedAt(left);
    setRunning(!running);
  };
  const reset = () => {
    setRunning(false);
    if (startedAt !== null) {
      own.current = startedAt;
      field.setValue(startedAt);
    }
    setStartedAt(null);
  };
  const done = left === 0 && startedAt !== null;
  return (
    <div
      className="openui-intelligent-timer"
      role="timer"
      aria-label={label}
      data-state={done ? "done" : running ? "running" : undefined}
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 12,
        padding: "10px 12px",
        border: BORDER,
        borderRadius: RADIUS,
        background: SURFACE,
      }}
    >
      <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
        {label ? (
          <span className="openui-intelligent-field-label" style={FIELD_LABEL_STYLE}>
            {label}
          </span>
        ) : null}
        <span style={{ fontSize: 24, fontVariantNumeric: "tabular-nums" }}>{clock(left)}</span>
      </div>
      <div style={{ display: "flex", gap: 6 }}>
        <button
          type="button"
          disabled={streaming || left === 0}
          onClick={toggle}
          style={{ ...TIMER_BUTTON_STYLE, opacity: streaming || left === 0 ? 0.5 : 1 }}
        >
          {running ? "暂停" : startedAt === null || left === 0 ? "开始" : "继续"}
        </button>
        <button
          type="button"
          disabled={streaming || startedAt === null}
          onClick={reset}
          style={{ ...TIMER_BUTTON_STYLE, opacity: streaming || startedAt === null ? 0.5 : 1 }}
        >
          重置
        </button>
      </div>
    </div>
  );
}

const INTERACTIVE = new Set([
  "Button",
  "IconButton",
  "Link",
  "Pressable",
  "Checkbox",
  "Input",
  "TextArea",
  "Select",
  "Slider",
  "RadioGroup",
  "SegmentedControl",
  "DatePicker",
  "Form",
  "Timer",
  "Flashcard",
  "Carousel",
  "Popover",
  FREE_VIEW_COMPONENT,
  "YouTube",
]);

function isElement(value: unknown): value is { type: "element"; typeName: string; props: Record<string, unknown> } {
  return (
    !!value &&
    typeof value === "object" &&
    (value as { type?: unknown }).type === "element" &&
    typeof (value as { typeName?: unknown }).typeName === "string"
  );
}

/** Prevents nested interactive content inside the Popover trigger button. */
function plainTrigger(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(plainTrigger);
  if (!isElement(value)) return value;
  const props = value.props;
  if (!INTERACTIVE.has(value.typeName)) {
    const plain: Record<string, unknown> = {};
    for (const [key, prop] of Object.entries(props)) plain[key] = plainTrigger(prop);
    return { ...value, props: plain };
  }
  switch (value.typeName) {
    case "Link":
      return typeof props.text === "string" ? props.text : null;
    case "IconButton":
      return {
        ...value,
        typeName: "Icon",
        props: { name: props.icon, size: "sm" },
      };
    case "Pressable":
      return plainTrigger(props.children);
    default:
      return typeof props.label === "string" ? props.label : null;
  }
}

function renderSlot(value: unknown, renderNode: AdapterProps["renderNode"]): ReactNode {
  if (typeof value === "string" || typeof value === "number") return String(value);
  if (Array.isArray(value)) {
    return value.map((item, index) => <span key={index}>{renderSlot(item, renderNode)}</span>);
  }
  return renderNode(value);
}

const useBrowserLayoutEffect = typeof window === "undefined" ? useEffect : useLayoutEffect;

const POPOVER_TRIGGER_STYLE: CSSProperties = {
  display: "inline-flex",
  alignItems: "center",
  gap: 4,
  border: "none",
  background: "none",
  color: "inherit",
  cursor: "pointer",
  padding: 0,
  font: "inherit",
};

const POPOVER_PANEL_STYLE: CSSProperties = {
  position: "fixed",
  zIndex: 60,
  maxWidth: "calc(100vw - 24px)",
  padding: 12,
  border: BORDER,
  borderRadius: 12,
  background: "var(--openui-intelligent-canvas, Canvas)",
  color: "inherit",
  boxShadow: "0 8px 24px color-mix(in srgb, black 18%, transparent)",
  outline: "none",
};

export function LocalizedPopover({ props, renderNode }: AdapterProps) {
  const [open, setOpen] = useState(false);
  const [at, setAt] = useState<{ left: number; top: number; maxHeight: number } | null>(null);
  const [unnamed, setUnnamed] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const id = useId();
  const triggerId = `${id}-trigger`;
  const panelId = `${id}-panel`;
  const trigger = useMemo(() => plainTrigger(props.trigger), [props.trigger]);
  useBrowserLayoutEffect(() => {
    setUnnamed(!button.current?.textContent?.trim());
  }, [props.trigger]);
  const close = (refocus: boolean) => {
    setOpen(false);
    setAt(null);
    if (refocus) button.current?.focus({ preventScroll: true });
  };
  useBrowserLayoutEffect(() => {
    if (!open || !button.current || !panel.current) return;
    const rect = button.current.getBoundingClientRect();
    const size = panel.current.getBoundingClientRect();
    const below = window.innerHeight - 12 - rect.bottom - 8;
    const above = rect.top - 8 - 12;
    const up = size.height > below && (size.height <= above || above > below);
    const maxHeight = Math.max(up ? above : below, 0);
    const top = up ? rect.top - 8 - Math.min(size.height, maxHeight) : rect.bottom + 8;
    const left = Math.min(Math.max(12, rect.left), window.innerWidth - size.width - 12);
    setAt({ left: Math.max(12, left), top, maxHeight });
  }, [open]);
  useEffect(() => {
    if (at) panel.current?.focus({ preventScroll: true });
  }, [at]);
  useEffect(() => {
    if (!open) return;
    const onPointer = (event: PointerEvent) => {
      const target = event.target;
      if (!panel.current?.contains(target as Node) && !button.current?.contains(target as Node)) {
        close(false);
      }
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) close(true);
    };
    const onScroll = (event: Event) => {
      if (event.target instanceof Node && panel.current?.contains(event.target)) return;
      close(!!panel.current?.contains(document.activeElement));
    };
    document.addEventListener("pointerdown", onPointer);
    window.addEventListener("keydown", onKey);
    window.addEventListener("scroll", onScroll, true);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", onScroll, true);
    };
  }, [open]);
  return (
    <>
      <button
        ref={button}
        id={triggerId}
        type="button"
        className="openui-intelligent-popover-trigger"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        aria-label={unnamed ? "查看详情" : undefined}
        onClick={() => (open ? close(false) : setOpen(true))}
        style={POPOVER_TRIGGER_STYLE}
      >
        {renderSlot(trigger, renderNode)}
      </button>
      {open
        ? createPortal(
            <div
              ref={panel}
              id={panelId}
              role="dialog"
              data-openui-overlay-root=""
              aria-labelledby={triggerId}
              tabIndex={-1}
              className="openui-intelligent-popover-panel"
              style={{
                ...POPOVER_PANEL_STYLE,
                ...(at
                  ? { left: at.left, top: at.top, maxHeight: at.maxHeight }
                  : { left: 0, top: 0, visibility: "hidden" }),
              }}
            >
              {renderSlot(props.content, renderNode)}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

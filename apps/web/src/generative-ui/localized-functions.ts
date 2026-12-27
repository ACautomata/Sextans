// Adapter overrides for upstream deterministic functions whose output is
// hard-coded to English locale (dates and numbers). The upstream function
// schemas/params stay untouched; only the implementation is replaced in the
// adapter library, never in the pinned package.

const DAY = 86_400_000;
const DATE_ONLY = /^(\d{4})-(\d{2})-(\d{2})$/;

interface ParsedDate {
  day: number;
  instant: Date | null;
}

function parseDateValue(value: unknown): ParsedDate {
  if (typeof value === "string") {
    const match = DATE_ONLY.exec(value.trim());
    if (match) {
      const [year, month, day] = [Number(match[1]), Number(match[2]), Number(match[3])];
      const utc = Date.UTC(year, month - 1, day);
      const check = new Date(utc);
      if (check.getUTCMonth() !== month - 1 || check.getUTCDate() !== day) {
        throw new Error(`invalid date "${value}"`);
      }
      return { day: utc / DAY, instant: null };
    }
  }
  const instant = new Date(value as string | number | Date);
  if (Number.isNaN(instant.getTime())) throw new Error(`invalid date "${String(value)}"`);
  return {
    day: Date.UTC(instant.getFullYear(), instant.getMonth(), instant.getDate()) / DAY,
    instant,
  };
}

function isoDay(day: number): string {
  return new Date(day * DAY).toISOString().slice(0, 10);
}

function chineseWeekday(index: number): string {
  return `星期${"日一二三四五六"[index]}`;
}

function relativeWeekday(index: number): string {
  return `周${"日一二三四五六"[index]}`;
}

function formatChineseDate(value: unknown, style = "date"): string {
  const { day, instant } = parseDateValue(value);
  if (style === "iso") return isoDay(day);
  const base = instant ?? new Date(day * DAY);
  const year = instant ? base.getFullYear() : base.getUTCFullYear();
  const month = (instant ? base.getMonth() : base.getUTCMonth()) + 1;
  const date = instant ? base.getDate() : base.getUTCDate();
  const weekdayIndex = instant ? base.getDay() : base.getUTCDay();
  switch (style) {
    case "short":
      return `${month}月${date}日`;
    case "long":
      return `${year}年${month}月${date}日 ${chineseWeekday(weekdayIndex)}`;
    case "weekday":
      return relativeWeekday(weekdayIndex);
    case "month":
      return `${year}年${month}月`;
    case "time": {
      const hours = instant ? base.getHours() : base.getUTCHours();
      const minutes = instant ? base.getMinutes() : base.getUTCMinutes();
      return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}`;
    }
    case "datetime": {
      const hours = instant ? base.getHours() : base.getUTCHours();
      const minutes = instant ? base.getMinutes() : base.getUTCMinutes();
      return `${year}年${month}月${date}日 ${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}`;
    }
    default:
      return `${year}年${month}月${date}日`;
  }
}

function localizeNumber(value: number, options: Intl.NumberFormatOptions): string {
  let text: string;
  try {
    text = value.toLocaleString("zh-CN", options);
  } catch {
    text = value.toLocaleString("zh-CN", { ...options, currency: "USD" });
  }
  return text;
}

function formatChineseNumber(args: {
  value: number;
  kind?: "number" | "currency" | "percent" | "compact";
  decimals?: number;
  currency?: string;
}): string {
  const { value, kind = "number", decimals, currency } = args;
  if (!Number.isFinite(value)) throw new Error("value is not a finite number");
  const digits = (fallbackMax: number, fallbackMin = 0): Intl.NumberFormatOptions => {
    const maximumFractionDigits = decimals === undefined ? fallbackMax : Math.min(Math.max(Math.trunc(decimals), 0), 10);
    const minimumFractionDigits = decimals === undefined ? fallbackMin : fallbackMin ? maximumFractionDigits : fallbackMin;
    return { minimumFractionDigits, maximumFractionDigits };
  };
  switch (kind) {
    case "currency":
      return localizeNumber(value, {
        style: "currency",
        currency: (currency ?? "USD").trim().toUpperCase(),
        ...(decimals === undefined ? {} : { minimumFractionDigits: 2, maximumFractionDigits: 2 }),
      });
    case "percent":
      return `${localizeNumber(value, digits(1))}%`;
    case "compact":
      return localizeNumber(value, {
        notation: "compact",
        ...digits(1),
        ...(currency ? { style: "currency", currency: currency.trim().toUpperCase() } : {}),
      });
    default:
      return localizeNumber(value, digits(2));
  }
}

type FunctionImplementation = (args: unknown) => unknown;

export const LOCALIZED_FUNCTION_IMPLEMENTATIONS: Record<string, FunctionImplementation> = {
  FormatDate: (args) => {
    const value = args as { date: unknown; style?: string };
    return formatChineseDate(value.date, value.style ?? "date");
  },
  Format: (args) => {
    const value = args as {
      value: number;
      kind?: "number" | "currency" | "percent" | "compact";
      decimals?: number;
      currency?: string;
    };
    return formatChineseNumber(value);
  },
};

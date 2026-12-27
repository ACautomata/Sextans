import type { ReactNode } from "react";
import { displayTitle } from "../domain";
import type { ReviewRecord } from "../stream";
import {
  QueryRecord,
  type EvidenceItem,
  type QueryStatus,
  type ResultTable,
} from "./message-elements";

const COMPOUND_COLUMNS = ["编号", "名称", "CAS 号", "分子式", "分子量", "SMILES"];

const SOURCE_TYPE_LABELS: Record<string, string> = {
  literature: "文献",
  patent: "专利",
  internal_report: "内部报告",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function cell(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  return String(value);
}

function compoundRow(item: Record<string, unknown>): Array<string | number> {
  return [
    cell(item.compound_id),
    cell(item.name),
    cell(item.cas_number),
    cell(item.molecular_formula),
    typeof item.molecular_weight === "number" ? item.molecular_weight : cell(item.molecular_weight),
    cell(item.smiles),
  ];
}

export function resultTableFor(output: unknown): ResultTable | undefined {
  if (!isRecord(output) || output.ok === false) return undefined;
  if (Array.isArray(output.items)) {
    const items = output.items.filter(isRecord);
    if (items.length === 0) return undefined;
    return { columns: COMPOUND_COLUMNS, rows: items.map(compoundRow) };
  }
  if (isRecord(output.compound)) {
    return { columns: COMPOUND_COLUMNS, rows: [compoundRow(output.compound)] };
  }
  return undefined;
}

function locatorParts(locator: unknown): string[] {
  if (!isRecord(locator)) return [];
  const parts: string[] = [];
  if (typeof locator.section === "string" && locator.section) parts.push(locator.section);
  if (typeof locator.sheet === "string" && locator.sheet) {
    const start = typeof locator.row_start === "number" ? locator.row_start : undefined;
    const end = typeof locator.row_end === "number" ? locator.row_end : start;
    if (start !== undefined) {
      parts.push(
        end !== undefined && end !== start
          ? `工作表「${locator.sheet}」第 ${start}–${end} 行`
          : `工作表「${locator.sheet}」第 ${start} 行`,
      );
    } else {
      parts.push(`工作表「${locator.sheet}」`);
    }
  }
  if (typeof locator.page === "number") parts.push(`第 ${locator.page} 页`);
  if (parts.length === 0 && typeof locator.paragraph === "number") {
    parts.push(`第 ${locator.paragraph} 段`);
  }
  return parts;
}

function evidenceItem(card: Record<string, unknown>): EvidenceItem | undefined {
  const title = displayTitle(typeof card.title === "string" && card.title ? card.title : "文献片段");
  const parts: string[] = [];
  if (typeof card.source_type === "string" && SOURCE_TYPE_LABELS[card.source_type]) {
    parts.push(SOURCE_TYPE_LABELS[card.source_type]);
  }
  if (typeof card.authors_or_assignee === "string" && card.authors_or_assignee) {
    parts.push(card.authors_or_assignee);
  }
  if (typeof card.year === "number") parts.push(String(card.year));
  if (typeof card.identifier === "string" && card.identifier) parts.push(card.identifier);
  parts.push(...locatorParts(card.locator));
  const snippet =
    typeof card.excerpt === "string" && card.excerpt
      ? card.excerpt
      : typeof card.content === "string"
        ? card.content
        : undefined;
  return {
    title,
    source: parts,
    snippet,
  };
}

export function evidenceFor(output: unknown): EvidenceItem[] | undefined {
  if (!isRecord(output) || output.ok === false) return undefined;
  const cards: Record<string, unknown>[] = [];
  if (Array.isArray(output.passages)) cards.push(...output.passages.filter(isRecord));
  if (isRecord(output.passage)) cards.push(output.passage);
  if (cards.length === 0) return undefined;
  const items = cards
    .map(evidenceItem)
    .filter((item): item is EvidenceItem => item !== undefined);
  return items.length > 0 ? items : undefined;
}

export function querySummaryFor(output: unknown): string | undefined {
  if (!isRecord(output)) return undefined;
  if (output.ok === false && isRecord(output.error) && typeof output.error.message === "string") {
    return output.error.message;
  }
  if (typeof output.summary === "string" && output.summary.length > 0) return output.summary;
  return undefined;
}

function formatDuration(durationMs?: number): string | undefined {
  if (typeof durationMs !== "number") return undefined;
  if (durationMs < 1000) return `${durationMs} ms`;
  return `${(durationMs / 1000).toFixed(1)} s`;
}

function queryStatus(status: ReviewRecord["status"]): QueryStatus {
  if (status === "running") return "running";
  if (status === "error") return "error";
  return "done";
}

export function QueryRecordCard({
  review,
  generated,
}: {
  review: ReviewRecord;
  /** Validated generated interface that replaces the heuristic table/evidence. */
  generated?: ReactNode;
}) {
  return (
    <QueryRecord
      recordId={review.toolCallId}
      service={review.mcpServer}
      query={review.toolName}
      status={queryStatus(review.status)}
      duration={formatDuration(review.durationMs)}
      summary={querySummaryFor(review.output)}
      params={review.input}
      output={review.output}
      evidence={evidenceFor(review.output)}
      table={resultTableFor(review.output)}
      generated={generated}
    />
  );
}

export function hasQueryRecord(review: ReviewRecord): boolean {
  // Generating an interface is not a domain query record of its own.
  if (review.toolName === "generate_interface") return false;
  if (review.status === "running" || review.status === "success") return true;
  return review.status === "error" && review.output !== undefined;
}

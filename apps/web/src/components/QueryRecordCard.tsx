import type { ReviewRecord } from "../stream";
import { QueryRecord, type QueryStatus, type ResultTable } from "./message-elements";

const COMPOUND_COLUMNS = ["编号", "名称", "CAS 号", "分子式", "分子量", "SMILES"];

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

export function QueryRecordCard({ review }: { review: ReviewRecord }) {
  return (
    <QueryRecord
      service={review.mcpServer}
      query={review.toolName}
      status={queryStatus(review.status)}
      duration={formatDuration(review.durationMs)}
      summary={querySummaryFor(review.output)}
      params={review.input}
      table={resultTableFor(review.output)}
    />
  );
}

export function hasQueryRecord(review: ReviewRecord): boolean {
  if (review.status === "running" || review.status === "success") return true;
  return review.status === "error" && review.output !== undefined;
}

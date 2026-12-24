import type { MemorySuggestion } from "../stream";

export function MemorySuggestionCard({ suggestion }: { suggestion: MemorySuggestion }) {
  const stateLabel = suggestion.state === "accepted"
    ? "已接受，已通过记忆工具创建索引"
    : suggestion.state === "ignored"
      ? "已忽略，未创建索引"
      : "待处理，可忽略；不会自动创建索引";
  return (
    <article className="memory-suggestion" data-state={suggestion.state} aria-label="记忆索引建议">
      <strong>记忆索引建议</strong>
      <p>{suggestion.reason}</p>
      <p>{stateLabel}</p>
      <small>{suggestion.operation.tool_name} · {suggestion.operation.tool_call_id}</small>
      {suggestion.tags.length > 0 && <small>标签：{suggestion.tags.join("、")}</small>}
      <details>
        <summary>独立审计引用</summary>
        <ul>{suggestion.rawRecordRefs.map((ref) => <li key={ref}><code>{ref}</code></li>)}</ul>
      </details>
    </article>
  );
}

import type { MemorySuggestion } from "../stream";

export function MemorySuggestionCard({ suggestion }: { suggestion: MemorySuggestion }) {
  const stateLabel = suggestion.state === "accepted"
    ? "已接受"
    : suggestion.state === "ignored"
      ? "已忽略"
      : "待处理";
  return (
    <article className="memory-suggestion" data-state={suggestion.state} aria-label="记忆卡片建议">
      <strong>记忆卡片建议</strong>
      <p>{suggestion.reason}</p>
      <p>{stateLabel}</p>
      {suggestion.tags.length > 0 && <small>标签：{suggestion.tags.join("、")}</small>}
      <details>
        <summary>审计信息</summary>
        <p>
          <span>{suggestion.operation.tool_name}</span>
          <span>{suggestion.operation.tool_call_id}</span>
        </p>
        <ul>{suggestion.rawRecordRefs.map((ref) => <li key={ref}><code>{ref}</code></li>)}</ul>
      </details>
    </article>
  );
}

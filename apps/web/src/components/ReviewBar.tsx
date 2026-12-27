import { useState } from "react";
import type { ReviewRecord } from "../stream";
import { toolLabel } from "../toolNames";

const DECISION_LABELS: Record<string, string> = {
  allow: "已放行",
  escalate: "需您确认",
  deny: "已拒绝",
};

export function ReviewBar({ review }: { review: ReviewRecord }) {
  const [expanded, setExpanded] = useState(false);
  return (
    <section className={`review-bar ${review.decision}`}>
      <span className="review-tag">
        <span>自动审核</span>
        <span>{DECISION_LABELS[review.decision] ?? "需您确认"}</span>
      </span>
      <div className="review-body">
        <div className="review-head">
          <strong>{toolLabel(review.toolName)}</strong>
          <span>{review.reason}</span>
        </div>
        <button type="button" className="link-btn" onClick={() => setExpanded((value) => !value)}>
          {expanded ? "收起参数" : "查看参数"}
        </button>
        {expanded && (
          <div className="review-detail">
            <pre>{JSON.stringify(review.input, null, 2)}</pre>
            {review.output !== undefined && <pre>{JSON.stringify(review.output, null, 2)}</pre>}
          </div>
        )}
      </div>
    </section>
  );
}

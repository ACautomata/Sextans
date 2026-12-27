import { useState } from "react";
import { GeneratedInterface } from "../generative-ui/GeneratedInterface";
import { isGeneratedInterfaceUsable } from "../generative-ui/query-record";
import type { FreeViewDataResolver } from "../generative-ui/free-view/data";
import type { GeneratedInterfaceRecord } from "../generative-ui/types";
import type { ReviewRecord } from "../stream";
import { QueryRecordCard } from "./QueryRecordCard";

/**
 * Renders one query record: the validated generated interface takes the place
 * of the heuristic result table/evidence, while the native record frame keeps
 * the deterministic validation state. When the interface is downgraded,
 * invalid or fails to render, the heuristic query card stays as the fallback.
 */
export function GeneratedQueryRecord({
  review,
  interfaceRecord,
  onContinueAsking,
  resolveFreeViewData,
}: {
  review: ReviewRecord;
  interfaceRecord: GeneratedInterfaceRecord;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  resolveFreeViewData?: FreeViewDataResolver;
}) {
  const [renderFailed, setRenderFailed] = useState(false);
  const usable = !renderFailed && isGeneratedInterfaceUsable(interfaceRecord);
  if (usable) {
    return (
      <QueryRecordCard
        review={review}
        generated={
          <GeneratedInterface
            record={interfaceRecord}
            onContinueAsking={onContinueAsking}
            resolveFreeViewData={resolveFreeViewData}
            onRenderError={() => setRenderFailed(true)}
          />
        }
      />
    );
  }
  return (
    <>
      <QueryRecordCard review={review} />
      {!renderFailed && (
        <GeneratedInterface
          record={interfaceRecord}
          onContinueAsking={onContinueAsking}
          resolveFreeViewData={resolveFreeViewData}
        />
      )}
    </>
  );
}

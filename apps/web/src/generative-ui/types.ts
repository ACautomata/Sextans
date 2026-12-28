import type { InterfaceDescriptor, PresentationDecision } from "@sextans/api-client";

/** One rendered (or downgraded) generated interface attached to the message stream. */
export interface GeneratedInterfaceRecord {
  interfaceId: string;
  toolCallId: string;
  descriptor: InterfaceDescriptor;
  decision: PresentationDecision;
  reason: string;
  rule?: string;
  code?: string | null;
  /** True when the record comes from (or matches) a persisted raw archive tool.result. */
  archived?: boolean;
}

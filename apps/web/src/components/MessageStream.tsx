import { Fragment, useMemo } from "react";
import type {
  Artifact,
  ExportFormat,
  HandoffDocument,
  InterruptAction,
  Message,
  RawArchiveRecord,
} from "@sextans/api-client";
import { displayTitle } from "../domain";
import {
  messageText,
  type ActivityEntry,
  type ConfirmationResolution,
  type MemorySuggestion,
  type PendingInterrupt,
  type ReviewRecord,
} from "../stream";
import { ActivityTimeline } from "./ActivityTimeline";
import { MemorySuggestionCard } from "./MemorySuggestionCard";
import { ConfirmCard } from "./ConfirmCard";
import {
  ArtifactCard,
  AssistantReply,
  HandoffDocumentCard,
  SystemNote,
  UserInstructionBlock,
} from "./message-elements";
import { ArtifactDisplayBody } from "./ArtifactDisplayBody";
import { ExperimentPlanCard } from "./ExperimentPlanCard";
import { ExperimentPlanningReportCard } from "./ExperimentPlanningReportCard";
import { FormulationCandidatesCard } from "./FormulationCandidatesCard";
import { MoleculeCandidatesCard } from "./MoleculeCandidatesCard";
import { hasQueryRecord, QueryRecordCard } from "./QueryRecordCard";
import { GeneratedQueryRecord } from "./GeneratedQueryRecord";
import { ReviewBar } from "./ReviewBar";
import { GeneratedInterface } from "../generative-ui/GeneratedInterface";
import { LegacySurfaceReplay } from "../generative-ui/LegacySurfaceReplay";
import { descriptorSurface } from "../generative-ui/surface";
import { bindQueryRecordInterfaces } from "../generative-ui/query-record";
import type { GeneratedInterfaceRecord } from "../generative-ui/types";
import type { FreeViewDataResolver } from "../generative-ui/legacy/data";
import {
  bindArtifactInterfaces,
  buildArtifactToolCallMap,
  type ArtifactGeneratedDisplay,
} from "../generative-ui/artifact-binding";
import type { ArtifactDecisionHandler } from "./useArtifactEdit";

export function MessageStream({
  messages,
  streamingText,
  error,
  reviews = [],
  declarations = [],
  pendingInterrupt = null,
  onResolveInterrupt,
  resolving = false,
  artifacts = [],
  onDecideArtifact,
  decidingId = null,
  handoffDocument = null,
  handoffFromTitle = "上级会话",
  referencedArtifacts = [],
  onExportArtifact,
  exporting = null,
  exportError = null,
  readOnly = false,
  activities = [],
  teammateStreaming = {},
  interfaces = [],
  legacySurfaceInterfaces = [],
  sessionId = null,
  onContinueAsking,
  resolveFreeViewData,
  rawArchiveRecords = null,
}: {
  messages: Message[];
  streamingText: string | null;
  error: string | null;
  reviews?: ReviewRecord[];
  declarations?: MemorySuggestion[];
  pendingInterrupt?: PendingInterrupt | null;
  onResolveInterrupt?: (action: InterruptAction, resolution?: ConfirmationResolution) => void;
  resolving?: boolean;
  artifacts?: Artifact[];
  onDecideArtifact?: ArtifactDecisionHandler;
  decidingId?: string | null;
  handoffDocument?: HandoffDocument | null;
  handoffFromTitle?: string;
  referencedArtifacts?: Artifact[];
  onExportArtifact?: (artifact: Artifact, format: ExportFormat) => void;
  exporting?: { artifactId: string; format: ExportFormat } | null;
  exportError?: { artifactId: string; message: string } | null;
  readOnly?: boolean;
  activities?: ActivityEntry[];
  teammateStreaming?: Record<string, string>;
  interfaces?: GeneratedInterfaceRecord[];
  legacySurfaceInterfaces?: readonly GeneratedInterfaceRecord[];
  sessionId?: string | null;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  /** Authoritative record resolver for legacy free views. */
  resolveFreeViewData?: FreeViewDataResolver;
  rawArchiveRecords?: RawArchiveRecord[] | null;
}) {
  const messageInterfaces = useMemo(
    () => interfaces.filter((record) => descriptorSurface(record.descriptor) === "message"),
    [interfaces],
  );
  const toolCallArtifactIds = useMemo(
    () => buildArtifactToolCallMap({ reviews, rawArchiveRecords, artifacts }),
    [reviews, rawArchiveRecords, artifacts],
  );
  const interfaceBinding = useMemo(
    () => bindArtifactInterfaces(messageInterfaces, artifacts, { toolCallArtifactIds }),
    [messageInterfaces, artifacts, toolCallArtifactIds],
  );
  const artifactBoundInterfaceIds = useMemo(
    () =>
      new Set(
        Array.from(interfaceBinding.byArtifactId.values()).map((record) => record.interfaceId),
      ),
    [interfaceBinding],
  );
  const bindings = useMemo(
    () =>
      bindQueryRecordInterfaces(
        messageInterfaces.filter(
          (record) => !artifactBoundInterfaceIds.has(record.interfaceId),
        ),
      ),
    [messageInterfaces, artifactBoundInterfaceIds],
  );
  const reviewIds = new Set(reviews.filter(hasQueryRecord).map((review) => review.toolCallId));
  const claimedInterfaces = new Set<string>();
  for (const [recordId, record] of bindings.byRecord) {
    if (reviewIds.has(recordId)) claimedInterfaces.add(record.interfaceId);
  }
  const standaloneInterfaces = messageInterfaces.filter(
    (record) =>
      !artifactBoundInterfaceIds.has(record.interfaceId) &&
      !claimedInterfaces.has(record.interfaceId),
  );
  const empty =
    messages.length === 0 &&
    streamingText === null &&
    !error &&
    reviews.length === 0 &&
    declarations.length === 0 &&
    pendingInterrupt === null &&
    handoffDocument === null &&
    referencedArtifacts.length === 0 &&
    activities.length === 0 &&
    messageInterfaces.length === 0 &&
    Object.keys(teammateStreaming).length === 0;
  const referencedTitles = referencedArtifacts.map((artifact) => displayTitle(artifact.title));
  const generatedDisplay = (artifact: Artifact): ArtifactGeneratedDisplay | null => {
    const record = interfaceBinding.byArtifactId.get(artifact.id);
    return record ? { record, onContinueAsking, resolveFreeViewData } : null;
  };
  return (
    <section className="message-stream" aria-label="消息流">
      {empty && <p className="empty">描述你的研发目标，助手将自动推进并产出结果。</p>}
      {handoffDocument && (
        <HandoffDocumentCard
          fromTitle={handoffFromTitle}
          summary={handoffDocument.prompt}
          artifactRefs={
            referencedTitles.length > 0 ? referencedTitles : handoffDocument.artifact_refs
          }
          suggestedCapabilities={handoffDocument.suggested_skills}
        />
      )}
      {referencedArtifacts.map((artifact) =>
        artifact.artifact_type === "molecule_candidates" ? (
          <MoleculeCandidatesCard key={`ref-${artifact.id}`} artifact={artifact} readOnly />
        ) : artifact.artifact_type === "formulation_candidates" ? (
          <FormulationCandidatesCard key={`ref-${artifact.id}`} artifact={artifact} readOnly />
        ) : artifact.artifact_type === "experiment_plan" ? (
          <ExperimentPlanCard key={`ref-${artifact.id}`} artifact={artifact} readOnly />
        ) : artifact.artifact_type === "experiment_planning_report" ? (
          <ExperimentPlanningReportCard
            key={`ref-${artifact.id}`}
            artifact={artifact}
            readOnly
          />
        ) : (
          <ArtifactCard
            key={`ref-${artifact.id}`}
            kind={artifact.artifact_type}
            title={artifact.title}
            status={artifact.status}
            readOnly
          >
            <p>{artifact.summary}</p>
          </ArtifactCard>
        ),
      )}
      {messages.map((message) => {
        const text = messageText(message);
        if (message.role === "user") {
          return <UserInstructionBlock key={message.id}>{text}</UserInstructionBlock>;
        }
        if (message.role === "assistant") {
          return (
            <AssistantReply key={message.id} cancelled={message.status === "cancelled"}>
              {text}
            </AssistantReply>
          );
        }
        return <SystemNote key={message.id}>{text}</SystemNote>;
      })}
      {artifacts.map((artifact) =>
        artifact.artifact_type === "molecule_candidates" ? (
          <MoleculeCandidatesCard
            key={artifact.id}
            artifact={artifact}
            readOnly={readOnly}
            busy={decidingId === artifact.id}
            onDecide={(action, payload) => onDecideArtifact?.(artifact, action, payload)}
            generated={generatedDisplay(artifact)}
          />
        ) : artifact.artifact_type === "formulation_candidates" ? (
          <FormulationCandidatesCard
            key={artifact.id}
            artifact={artifact}
            readOnly={readOnly}
            busy={decidingId === artifact.id}
            onDecide={(action, payload) => onDecideArtifact?.(artifact, action, payload)}
            generated={generatedDisplay(artifact)}
          />
        ) : artifact.artifact_type === "experiment_plan" ? (
          <ExperimentPlanCard
            key={artifact.id}
            artifact={artifact}
            readOnly={readOnly}
            busy={decidingId === artifact.id}
            onDecide={(action, payload) => onDecideArtifact?.(artifact, action, payload)}
            generated={generatedDisplay(artifact)}
            onExport={
              onExportArtifact
                ? (format) => onExportArtifact(artifact, format)
                : undefined
            }
            exporting={exporting?.artifactId === artifact.id ? exporting.format : null}
            exportError={
              exportError?.artifactId === artifact.id ? exportError.message : null
            }
          />
        ) : artifact.artifact_type === "experiment_planning_report" ? (
          <ExperimentPlanningReportCard
            key={artifact.id}
            artifact={artifact}
            readOnly={readOnly}
            busy={decidingId === artifact.id}
            onDecide={(action, payload) => onDecideArtifact?.(artifact, action, payload)}
            generated={generatedDisplay(artifact)}
            onExport={
              onExportArtifact
                ? (format) => onExportArtifact(artifact, format)
                : undefined
            }
            exporting={exporting?.artifactId === artifact.id ? exporting.format : null}
            exportError={
              exportError?.artifactId === artifact.id ? exportError.message : null
            }
          />
        ) : (
          <ArtifactCard
            key={artifact.id}
            kind={artifact.artifact_type}
            title={artifact.title}
            status={artifact.status}
            readOnly={readOnly}
          >
            <ArtifactDisplayBody
              display={generatedDisplay(artifact)}
              editing={false}
              renderNative={() => <p>{artifact.summary}</p>}
            />
          </ArtifactCard>
        ),
      )}
      {declarations.map((suggestion) => (
        <MemorySuggestionCard key={suggestion.id} suggestion={suggestion} />
      ))}
      {reviews.map((review) => {
        const bound = hasQueryRecord(review)
          ? bindings.byRecord.get(review.toolCallId)
          : undefined;
        return (
          <Fragment key={review.toolCallId}>
            <ReviewBar review={review} />
            {hasQueryRecord(review) &&
              (bound ? (
                <GeneratedQueryRecord
                  review={review}
                  interfaceRecord={bound}
                  onContinueAsking={onContinueAsking}
                  resolveFreeViewData={resolveFreeViewData}
                />
              ) : (
                <QueryRecordCard review={review} />
              ))}
          </Fragment>
        );
      })}
      {standaloneInterfaces.map((record) => (
        <GeneratedInterface
          key={record.interfaceId}
          record={record}
          onContinueAsking={onContinueAsking}
          resolveFreeViewData={resolveFreeViewData}
        />
      ))}
      <LegacySurfaceReplay
        surface="review_detail"
        interfaces={legacySurfaceInterfaces}
        sessionId={sessionId}
        onContinueAsking={onContinueAsking}
        resolveFreeViewData={resolveFreeViewData}
      />
      <LegacySurfaceReplay
        surface="validation_detail"
        interfaces={legacySurfaceInterfaces}
        sessionId={sessionId}
        onContinueAsking={onContinueAsking}
        resolveFreeViewData={resolveFreeViewData}
      />
      <ActivityTimeline
        activities={activities}
        teammateStreaming={teammateStreaming}
        legacySurfaceInterfaces={legacySurfaceInterfaces}
        sessionId={sessionId}
        onContinueAsking={onContinueAsking}
        resolveFreeViewData={resolveFreeViewData}
      />
      {pendingInterrupt && (
        <p className="operation-state" role="status">等待您确认后继续。</p>
      )}
      {pendingInterrupt && onResolveInterrupt && (
        <ConfirmCard
          key={`${pendingInterrupt.interruptId}:${pendingInterrupt.version ?? 1}`}
          interrupt={pendingInterrupt}
          onResolve={onResolveInterrupt}
          busy={resolving}
          readOnly={readOnly}
        />
      )}
      {streamingText !== null && (
        <AssistantReply streaming>{streamingText || "…"}</AssistantReply>
      )}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}

import { Fragment, useMemo } from "react";
import type {
  Artifact,
  ExportFormat,
  HandoffDocument,
  InterruptAction,
  Message,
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
import { QueryValidationStatus } from "./message-elements";
import { DetailReplacementProvider } from "./DetailReplacement";
import { ReviewBar } from "./ReviewBar";
import { GeneratedInterface } from "../generative-ui/GeneratedInterface";
import {
  SurfaceInterface,
  useSurfaceReplacement,
} from "../generative-ui/SurfaceInterface";
import { descriptorSurface } from "../generative-ui/surface";
import { bindQueryRecordInterfaces } from "../generative-ui/query-record";
import type { GeneratedInterfaceRecord } from "../generative-ui/types";
import type { FreeViewDataResolver } from "../generative-ui/free-view/data";
import {
  bindArtifactInterfaces,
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
  sessionId = null,
  onContinueAsking,
  resolveFreeViewData,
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
  sessionId?: string | null;
  onContinueAsking?: (text: string) => void | boolean | Promise<void | boolean>;
  /** Authoritative record resolver for free views (issue #153 wires it from task state). */
  resolveFreeViewData?: FreeViewDataResolver;
}) {
  const messageInterfaces = useMemo(
    () => interfaces.filter((record) => descriptorSurface(record.descriptor) === "message"),
    [interfaces],
  );
  const bindings = useMemo(
    () => bindQueryRecordInterfaces(messageInterfaces),
    [messageInterfaces],
  );
  const reviewIds = new Set(reviews.filter(hasQueryRecord).map((review) => review.toolCallId));
  const claimedInterfaces = new Set<string>();
  for (const [recordId, record] of bindings.byRecord) {
    if (reviewIds.has(recordId)) claimedInterfaces.add(record.interfaceId);
  }
  const artifactCandidates = messageInterfaces.filter(
    (record) => !claimedInterfaces.has(record.interfaceId),
  );
  const interfaceBinding = bindArtifactInterfaces(artifactCandidates, artifacts);
  const standaloneInterfaces = interfaceBinding.standalone;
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
  const reviewDetailSurface = useSurfaceReplacement("review_detail", interfaces, sessionId);
  const validationDetailSurface = useSurfaceReplacement(
    "validation_detail",
    interfaces,
    sessionId,
  );
  const reviewDetailReplaced = reviewDetailSurface.replaced;
  const validationDetailReplaced = validationDetailSurface.replaced;
  const generatedDisplay = (artifact: Artifact): ArtifactGeneratedDisplay | null => {
    const record = interfaceBinding.byArtifactId.get(artifact.id);
    return record ? { record, onContinueAsking, resolveFreeViewData } : null;
  };
  return (
    <DetailReplacementProvider
      value={{
        reviewReplaced: reviewDetailReplaced,
        validationReplaced: validationDetailReplaced,
      }}
    >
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
              ) : reviewDetailReplaced ? (
                <div className="query-validation-native" data-review-detail-replaced="">
                  <QueryValidationStatus output={review.output} />
                </div>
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
      {!reviewDetailSurface.renderFailed && (
        <SurfaceInterface
          surface="review_detail"
          interfaces={interfaces}
          sessionId={sessionId}
          onContinueAsking={onContinueAsking}
          resolveFreeViewData={resolveFreeViewData}
          onRenderError={reviewDetailSurface.onRenderError}
        />
      )}
      {!validationDetailSurface.renderFailed && (
        <SurfaceInterface
          surface="validation_detail"
          interfaces={interfaces}
          sessionId={sessionId}
          onContinueAsking={onContinueAsking}
          resolveFreeViewData={resolveFreeViewData}
          onRenderError={validationDetailSurface.onRenderError}
        />
      )}
      <ActivityTimeline
        activities={activities}
        teammateStreaming={teammateStreaming}
        interfaces={interfaces}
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
    </DetailReplacementProvider>
  );
}

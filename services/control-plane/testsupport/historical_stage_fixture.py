from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from adapter.db.artifact_repository import DjangoArtifactRepository
from adapter.db.handoff_repository import DjangoHandoffRepository
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import Message as MessageRow
from adapter.db.session.models import OutboxEvent as OutboxEventRow
from adapter.db.session.models import Session as SessionRow
from application.artifact.model import Artifact
from application.handoff.model import HandoffDocument
from application.session.model import Session
from sextans.contracts import HandoffConfirmedEvent, HandoffDraft


class HistoricalStageFixture:
    """Build persisted pre-#115 records without invoking retired handoff write APIs."""

    def __init__(self, user) -> None:
        self._user = UserRow.objects.using("default").get(
            id=user.user_id if hasattr(user, "user_id") else user.id
        )
        self._now = datetime.now(UTC)

    def session(
        self,
        *,
        stage: str = "molecule",
        title: str | None = None,
        depth: int = 0,
        parent_session_id: UUID | None = None,
        handoff_id: UUID | None = None,
        status: str = "active",
    ) -> Session:
        session = Session(
            id=uuid4(),
            tenant_id=self._user.tenant_id,
            user_id=self._user.id,
            stage=stage,
            title=title or "历史阶段会话",
            status=status,
            depth=depth,
            created_at=self._now,
            updated_at=self._now,
            parent_session_id=parent_session_id,
            handoff_id=handoff_id,
        )
        DjangoSessionRepository().add(session)
        return session

    def artifact(
        self,
        session: Session,
        *,
        artifact_type: str = "molecule_candidates",
        payload: dict | None = None,
        title: str = "历史候选分子",
        summary: str = "历史核验摘要",
    ) -> Artifact:
        artifact = Artifact.create(
            tenant_id=session.tenant_id,
            session_id=session.id,
            artifact_type=artifact_type,
            title=title,
            summary=summary,
            payload=payload or {"candidates": []},
            artifact_id=uuid4(),
            refs=[],
            revision=1,
            supersedes_artifact_id=None,
            now=self._now,
        )
        return DjangoArtifactRepository().add(artifact)

    def handoff(
        self,
        upstream: Session,
        draft: HandoffDraft,
        *,
        downstream_status: str = "active",
        idempotency_key: str | None = None,
    ) -> tuple[HandoffDocument, Session]:
        downstream = self.session(
            stage=draft.to_stage,
            title=HandoffDocument.downstream_title(upstream.title, draft.to_stage),
            depth=upstream.depth + 1,
            parent_session_id=upstream.id,
            status="initializing",
        )
        document = HandoffDocument.create_draft(
            tenant_id=upstream.tenant_id,
            from_session_id=upstream.id,
            from_stage=upstream.stage,
            to_stage=draft.to_stage,
            depth=upstream.depth,
            instruction=draft.instruction,
            prompt=draft.prompt,
            payload=draft.payload,
            artifact_refs=draft.artifact_refs,
            suggested_skills=draft.suggested_skills,
            redaction_notes=draft.redaction_notes,
            context_report=draft.context_report.model_dump(mode="json"),
            created_by=upstream.user_id,
            now=self._now,
        )
        document = document.confirm(
            to_session_id=downstream.id,
            idempotency_key=idempotency_key or f"historical-{document.id}",
            now=self._now,
        )
        DjangoHandoffRepository().add(document)
        # Restore the persisted incoming handoff identity from the historical record.
        SessionRow.objects.using("session").filter(id=downstream.id).update(
            handoff_id=document.id, status=downstream_status
        )
        event_payload = HandoffConfirmedEvent(
            handoff_id=str(document.id),
            from_session_id=str(upstream.id),
            to_session_id=str(downstream.id),
            tenant_id=str(upstream.tenant_id),
            user_id=str(upstream.user_id),
            stage=document.to_stage,
            instruction=document.instruction,
            prompt=document.prompt,
            payload=document.payload,
            artifact_refs=document.artifact_refs,
            suggested_skills=document.suggested_skills,
            review_mode=downstream.review_mode,
            request_id=f"historical-{document.id}",
        )
        OutboxEventRow.objects.using("session").create(
            id=uuid4(),
            tenant_id=upstream.tenant_id,
            aggregate_type="handoff",
            aggregate_id=document.id,
            event_type="handoff.confirmed",
            payload=event_payload.model_dump(mode="json"),
            status="pending",
            attempts=0,
            created_at=self._now,
        )
        persisted = DjangoSessionRepository().get(downstream.tenant_id, downstream.id)
        assert persisted is not None
        return document, persisted

    def message(self, session: Session, text: str) -> None:
        MessageRow.objects.using("session").create(
            id=uuid4(),
            tenant_id=session.tenant_id,
            session_id=session.id,
            seq=1,
            role="user",
            content=[{"type": "text", "text": text}],
            created_at=self._now,
        )

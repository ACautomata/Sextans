from __future__ import annotations

import logging

import httpx
from application.handoff.model import HandoffDraftUnavailable
from application.session.model import InterruptNotPending
from django.conf import settings
from sextans_common import InternalToken
from sextans_contracts import (
    HandoffDraft,
    HandoffDraftRequest,
    RunAccepted,
    RunCancelled,
    RuntimeCancelRequest,
    RuntimeResumeRequest,
    RuntimeRunRequest,
)

logger = logging.getLogger(__name__)


class RuntimeUnavailable(Exception):
    pass


class HttpAgentRuntimeGateway:
    def __init__(self, base_url: str | None = None, secret: str | None = None) -> None:
        self._base_url = (base_url or settings.AGENT_RUNTIME_URL).rstrip("/")
        self._secret = secret or settings.INTERNAL_JWT_SECRET

    def start_run(self, request: RuntimeRunRequest) -> str:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:run",
        )
        url = f"{self._base_url}/internal/sessions/{request.session_id}/runs"
        try:
            response = httpx.post(
                url,
                json=request.model_dump(mode="json"),
                headers={"Authorization": f"Bearer {token}", "X-Request-ID": request.request_id},
                timeout=10.0,
            )
            response.raise_for_status()
            return RunAccepted.model_validate(response.json()).run_id
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("agent runtime start_run failed: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc


    def resume(self, request: RuntimeResumeRequest, idempotency_key: str) -> str:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:resume",
        )
        url = f"{self._base_url}/internal/sessions/{request.session_id}/resumes"
        try:
            response = httpx.post(
                url,
                json=request.model_dump(mode="json"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Request-ID": request.request_id,
                    "Idempotency-Key": idempotency_key,
                },
                timeout=10.0,
            )
            if response.status_code == 409:
                raise InterruptNotPending(request.interrupt_id)
            response.raise_for_status()
            return RunAccepted.model_validate(response.json()).run_id
        except InterruptNotPending:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("agent runtime resume failed: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc

    def draft_handoff(self, request: HandoffDraftRequest) -> HandoffDraft:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            request_id=request.request_id,
            scope="runtime:handoff_draft",
        )
        url = f"{self._base_url}/internal/sessions/{request.session_id}/handoff-draft"
        try:
            response = httpx.post(
                url,
                json=request.model_dump(mode="json"),
                headers={"Authorization": f"Bearer {token}", "X-Request-ID": request.request_id},
                timeout=60.0,
            )
            if response.status_code == 409:
                raise HandoffDraftUnavailable(response.text)
            response.raise_for_status()
            return HandoffDraft.model_validate(response.json())
        except HandoffDraftUnavailable:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("agent runtime draft_handoff failed: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc

    def cancel(self, request: RuntimeCancelRequest) -> bool:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:cancel",
        )
        url = f"{self._base_url}/internal/sessions/{request.session_id}/cancel"
        try:
            response = httpx.post(
                url,
                json=request.model_dump(mode="json"),
                headers={"Authorization": f"Bearer {token}", "X-Request-ID": request.request_id},
                timeout=10.0,
            )
            response.raise_for_status()
            return RunCancelled.model_validate(response.json()).cancelled
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("agent runtime cancel failed: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc

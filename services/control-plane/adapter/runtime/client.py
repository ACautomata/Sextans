from __future__ import annotations

import atexit
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from application.session.model import (
    InterruptNotPending,
    InvalidSessionInput,
    RuntimeRateLimited,
    SessionBusy,
    SessionForbidden,
    SessionNotFound,
)
from django.conf import settings
from sextans.common import InternalToken
from sextans.contracts import (
    ManualCompactRequest,
    ManualCompactResponse,
    MemoryCardListOutput,
    RunAccepted,
    RunCancelled,
    RuntimeCancelRequest,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    TeammateCancelRequest,
    TeammateRunRequest,
)

logger = logging.getLogger(__name__)


class RuntimeUnavailable(Exception):
    pass


@dataclass(frozen=True)
class ClientErrorMapping:
    """Maps agent-runtime HTTP 4xx responses onto domain exceptions."""

    invalid: type[Exception]
    not_found: type[Exception]
    conflict: Callable[[str], Exception]


class HttpAgentRuntimeGateway:
    _shared_client: httpx.Client | None = None
    _client_lock = threading.Lock()
    SESSION_ERRORS = ClientErrorMapping(
        invalid=InvalidSessionInput,
        not_found=SessionNotFound,
        conflict=lambda _detail: SessionBusy("running"),
    )
    RESUME_ERRORS = ClientErrorMapping(
        invalid=InvalidSessionInput,
        not_found=SessionNotFound,
        conflict=InterruptNotPending,
    )

    def __init__(
        self,
        base_url: str | None = None,
        secret: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self._base_url = (base_url or settings.AGENT_RUNTIME_URL).rstrip("/")
        self._secret = secret or settings.INTERNAL_JWT_SECRET
        self._client = client

    @classmethod
    def shared_client(cls) -> httpx.Client:
        with cls._client_lock:
            if cls._shared_client is None:
                cls._shared_client = httpx.Client(timeout=10.0)
            return cls._shared_client

    @classmethod
    def close_shared_client(cls) -> None:
        with cls._client_lock:
            client = cls._shared_client
            cls._shared_client = None
        if client is not None:
            client.close()

    def start_run(self, request: RuntimeRunRequest) -> str:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:run",
            actor_kind=request.resume.actor_kind if request.resume else request.actor_kind,
            actor_id=request.resume.actor_id if request.resume else request.actor_id,
            session_id=str(request.session_id),
        )
        response = self._send(
            f"{self._base_url}/internal/sessions/{request.session_id}/runs",
            payload=request.model_dump(mode="json"),
            headers={"Authorization": f"Bearer {token}", "X-Request-ID": request.request_id},
            timeout=10.0,
            errors=self.SESSION_ERRORS,
        )
        try:
            return RunAccepted.model_validate(response.json()).run_id
        except ValueError as exc:
            logger.warning("agent runtime start_run returned an invalid response: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc

    def start_teammate(self, request: TeammateRunRequest) -> str:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:teammate",
            role=request.role,
            actor_kind="teammate",
            actor_id=request.actor_id,
            allowed_tools=request.tools,
            teammate_id=str(request.teammate_id),
            session_id=str(request.research_task_id),
        )
        response = self._send(
            f"{self._base_url}/internal/research-tasks/{request.research_task_id}/teammates/{request.teammate_id}/runs",
            payload=request.model_dump(mode="json"),
            headers={"Authorization": f"Bearer {token}", "X-Request-ID": request.request_id},
            timeout=5.0,
            errors=self.SESSION_ERRORS,
        )
        return RunAccepted.model_validate(response.json()).run_id

    def resume(self, request: RuntimeResumeRequest, idempotency_key: str) -> str:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:resume",
            actor_kind=request.actor_kind,
            actor_id=request.actor_id,
            session_id=str(request.session_id),
        )
        response = self._send(
            f"{self._base_url}/internal/sessions/{request.session_id}/resumes",
            payload=request.model_dump(mode="json"),
            headers={
                "Authorization": f"Bearer {token}",
                "X-Request-ID": request.request_id,
                "Idempotency-Key": idempotency_key,
            },
            timeout=10.0,
            errors=self.RESUME_ERRORS,
        )
        try:
            return RunAccepted.model_validate(response.json()).run_id
        except ValueError as exc:
            logger.warning("agent runtime resume returned an invalid response: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc

    def cancel(self, request: RuntimeCancelRequest) -> bool:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:cancel",
        )
        response = self._send(
            f"{self._base_url}/internal/sessions/{request.session_id}/cancel",
            payload=request.model_dump(mode="json"),
            headers={"Authorization": f"Bearer {token}", "X-Request-ID": request.request_id},
            timeout=10.0,
            errors=self.SESSION_ERRORS,
        )
        try:
            return RunCancelled.model_validate(response.json()).cancelled
        except ValueError as exc:
            logger.warning("agent runtime cancel returned an invalid response: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc

    def compact(self, request: ManualCompactRequest) -> ManualCompactResponse:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:compact",
            session_id=str(request.session_id),
        )
        response = self._send(
            f"{self._base_url}/internal/sessions/{request.session_id}/compact",
            payload=request.model_dump(mode="json"),
            headers={"Authorization": f"Bearer {token}", "X-Request-ID": request.request_id},
            timeout=30.0,
            errors=self.SESSION_ERRORS,
        )
        try:
            return ManualCompactResponse.model_validate(response.json())
        except ValueError as exc:
            logger.warning("agent runtime compact returned an invalid response: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc

    def list_cards(
        self, *, tenant_id, user_id, session_id, request_id: str
    ) -> MemoryCardListOutput:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(tenant_id),
            user_id=str(user_id),
            request_id=request_id,
            scope="runtime:memory_cards",
            session_id=str(session_id),
        )
        client = self._client if self._client is not None else self.shared_client()
        try:
            response = client.get(
                f"{self._base_url}/internal/sessions/{session_id}/memory-cards",
                headers={"Authorization": f"Bearer {token}", "X-Request-ID": request_id},
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            logger.warning("agent runtime request failed: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc
        if response.status_code >= 500:
            logger.warning("agent runtime returned %s", response.status_code)
            raise RuntimeUnavailable(f"agent runtime returned {response.status_code}")
        if response.status_code >= 400:
            raise self._client_error(response, self.SESSION_ERRORS)
        try:
            return MemoryCardListOutput.model_validate(response.json())
        except ValueError as exc:
            logger.warning("agent runtime memory cards returned an invalid response: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc

    def _send(
        self,
        url: str,
        *,
        payload: dict,
        headers: dict[str, str],
        timeout: float,
        errors: ClientErrorMapping,
    ) -> httpx.Response:
        client = self._client if self._client is not None else self.shared_client()
        try:
            response = client.post(url, json=payload, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            logger.warning("agent runtime request failed: %s", exc)
            raise RuntimeUnavailable(str(exc)) from exc
        if response.status_code >= 500:
            logger.warning("agent runtime returned %s", response.status_code)
            raise RuntimeUnavailable(f"agent runtime returned {response.status_code}")
        if response.status_code >= 400:
            raise self._client_error(response, errors)
        return response

    def _client_error(self, response: httpx.Response, errors: ClientErrorMapping) -> Exception:
        detail = self._detail(response)
        status_code = response.status_code
        if status_code in (400, 422):
            return errors.invalid(detail)
        if status_code in (401, 403):
            return SessionForbidden(detail)
        if status_code == 404:
            return errors.not_found(detail)
        if status_code == 409:
            return errors.conflict(detail)
        if status_code == 429:
            return RuntimeRateLimited(detail, retry_after=response.headers.get("Retry-After"))
        return errors.invalid(detail)

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return response.text
        if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
            return payload["detail"]
        return response.text

    def cancel_teammate(self, request: TeammateCancelRequest) -> bool:
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:teammate",
            actor_kind="teammate",
            actor_id=request.actor_id,
            teammate_id=str(request.teammate_id),
            session_id=str(request.research_task_id),
        )
        response = self._send(
            f"{self._base_url}/internal/research-tasks/{request.research_task_id}/teammates/{request.teammate_id}/cancel",
            payload=request.model_dump(mode="json"),
            headers={"Authorization": f"Bearer {token}", "X-Request-ID": request.request_id},
            timeout=5.0,
            errors=self.SESSION_ERRORS,
        )
        return RunCancelled.model_validate(response.json()).cancelled


atexit.register(HttpAgentRuntimeGateway.close_shared_client)

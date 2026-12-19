from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from application.audit.model import AuditAction, AuditContext, AuditEntry, AuditOutcome
from application.audit.use_case import AuditRecorder
from django.conf import settings


@dataclass(frozen=True)
class RequestMetadata:
    """Request-scoped metadata copied onto audit entries."""

    request_id: str | None
    ip: str | None
    user_agent: str | None

    @staticmethod
    def normalize_ip(raw: str | None) -> str | None:
        if not raw:
            return None
        try:
            return str(ipaddress.ip_address(raw.strip()))
        except ValueError:
            return None

    @staticmethod
    def is_trusted_proxy(ip: str) -> bool:
        address = ipaddress.ip_address(ip)
        for cidr in getattr(settings, "TRUSTED_PROXY_CIDRS", ()):
            network = ipaddress.ip_network(cidr, strict=False)
            if network.version == address.version and address in network:
                return True
        return False

    @staticmethod
    def resolve_client_ip(request: Any) -> str | None:
        remote = RequestMetadata.normalize_ip(request.META.get("REMOTE_ADDR"))
        if remote is None or not RequestMetadata.is_trusted_proxy(remote):
            return remote
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
        if hops:
            nearest = RequestMetadata.normalize_ip(hops[-1])
            if nearest is not None:
                return nearest
        real_ip = RequestMetadata.normalize_ip(request.META.get("HTTP_X_REAL_IP"))
        if real_ip is not None:
            return real_ip
        return remote

    @staticmethod
    def from_request(request: Any) -> RequestMetadata:
        user_agent = request.META.get("HTTP_USER_AGENT")
        return RequestMetadata(
            request_id=getattr(request, "request_id", None),
            ip=RequestMetadata.resolve_client_ip(request),
            user_agent=user_agent[:512] if user_agent else None,
        )

    def to_context(self) -> AuditContext:
        return AuditContext(request_id=self.request_id, ip=self.ip, user_agent=self.user_agent)


class RequestAudit:
    """Request-scoped audit sink; AuditMiddleware flushes buffered entries."""

    def __init__(self, recorder: AuditRecorder) -> None:
        self._recorder = recorder
        self._pending: list[AuditEntry] = []

    @property
    def recorder(self) -> AuditRecorder:
        return self._recorder

    @staticmethod
    def of(request: Any) -> RequestAudit | None:
        django_request = getattr(request, "_request", request)
        return getattr(django_request, "audit", None)

    @staticmethod
    def recorder_of(request: Any) -> AuditRecorder | None:
        request_audit = RequestAudit.of(request)
        return request_audit.recorder if request_audit is not None else None

    def record(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID | None,
        action: str | AuditAction,
        outcome: str | AuditOutcome = AuditOutcome.SUCCESS,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        detail: dict[str, Any] | None = None,
        context: AuditContext | None = None,
        now: datetime | None = None,
    ) -> AuditEntry:
        entry = self._recorder.build_entry(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=action,
            outcome=outcome,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail,
            context=context,
            now=now,
        )
        self._pending.append(entry)
        return entry

    def flush(self) -> None:
        pending, self._pending = self._pending, []
        for entry in pending:
            self._recorder.append(entry)

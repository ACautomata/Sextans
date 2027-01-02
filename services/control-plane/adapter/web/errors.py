from __future__ import annotations

import logging
from datetime import UTC, datetime
from math import ceil

from application.admin_identity.model import (
    AdminLocked,
    InvalidAdminCredentials,
)
from application.archive.exceptions import (
    RawArchiveUnavailable,
    RawRecordIntegrityError,
    RawRecordNotFound,
)
from application.artifact.model import (
    ArtifactNotFound,
    ExportNotFound,
    InvalidArtifactInput,
    StorageUnavailable,
    UnsupportedArtifactType,
)
from application.audit.model import AuditForbidden
from application.compaction.model import InvalidCompactionSettings
from application.identity.model import AccountLocked, InvalidCredentials
from application.ingestion.model import (
    CorpusNotFound,
    DocumentNotFound,
    DocumentStateConflict,
    InvalidEnterpriseDocument,
    KnowledgeIngestionUnavailable,
    TenantNotFound,
)
from application.session.confirmation import ConfirmationOutsideTask
from application.session.model import (
    InterruptNotPending,
    InvalidSessionInput,
    RuntimeRateLimited,
    SessionBusy,
    SessionForbidden,
    SessionNotFound,
    SessionNotWritable,
)
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import exception_handler
from sextans.contracts import ErrorCode

from adapter.runtime.client import RuntimeUnavailable

logger = logging.getLogger(__name__)


class ApiErrorEnvelopeWriter:
    def build(
        self,
        code: ErrorCode,
        message: str,
        http_status: int,
        request=None,
        details: dict[str, object] | None = None,
    ) -> Response:
        request_id = getattr(request, "request_id", None) if request is not None else None
        body: dict[str, object] = {
            "code": code.value,
            "message": message,
            "request_id": request_id,
        }
        if details is not None:
            body["details"] = details
        return Response(body, status=http_status)


ApiErrorResponse = ApiErrorEnvelopeWriter()


class ApiExceptionHandler:
    def __call__(self, exc, context):
        request = context.get("request")
        if isinstance(exc, (InvalidCredentials, InvalidAdminCredentials)):
            return ApiErrorResponse.build(
                ErrorCode.UNAUTHENTICATED, str(exc), status.HTTP_401_UNAUTHORIZED, request
            )
        if isinstance(exc, (AccountLocked, AdminLocked)):
            response = ApiErrorResponse.build(
                ErrorCode.ACCOUNT_LOCKED,
                "登录失败次数过多，账号已暂时锁定",
                status.HTTP_429_TOO_MANY_REQUESTS,
                request,
            )
            if exc.locked_until:
                seconds = ceil((exc.locked_until - datetime.now(UTC)).total_seconds())
                if seconds > 0:
                    response["Retry-After"] = str(seconds)
            return response
        if isinstance(exc, SessionNotFound):
            return ApiErrorResponse.build(
                ErrorCode.NOT_FOUND, "session not found", status.HTTP_404_NOT_FOUND, request
            )
        if isinstance(exc, (SessionForbidden, AuditForbidden)):
            return ApiErrorResponse.build(
                ErrorCode.FORBIDDEN, "forbidden", status.HTTP_403_FORBIDDEN, request
            )
        if isinstance(exc, (SessionNotWritable, SessionBusy)):
            return ApiErrorResponse.build(
                ErrorCode.CONFLICT, str(exc), status.HTTP_409_CONFLICT, request
            )
        if isinstance(exc, ConfirmationOutsideTask):
            return ApiErrorResponse.build(
                ErrorCode.NOT_FOUND, "interrupt not found", status.HTTP_404_NOT_FOUND, request
            )
        if isinstance(exc, InterruptNotPending):
            return ApiErrorResponse.build(
                ErrorCode.CONFLICT, "interrupt not pending", status.HTTP_409_CONFLICT, request
            )
        if isinstance(exc, RawRecordNotFound):
            return ApiErrorResponse.build(
                ErrorCode.NOT_FOUND, "raw archive record not found", 404, request
            )
        if isinstance(exc, RawRecordIntegrityError):
            return ApiErrorResponse.build(
                ErrorCode.DATA_MISSING, "raw archive integrity verification failed", 409, request
            )
        if isinstance(exc, RawArchiveUnavailable):
            return ApiErrorResponse.build(
                ErrorCode.UPSTREAM_UNAVAILABLE, "raw archive unavailable", 503, request
            )
        if isinstance(exc, ArtifactNotFound):
            return ApiErrorResponse.build(
                ErrorCode.NOT_FOUND, "artifact not found", status.HTTP_404_NOT_FOUND, request
            )
        if isinstance(exc, ExportNotFound):
            return ApiErrorResponse.build(
                ErrorCode.NOT_FOUND, "artifact export not found", status.HTTP_404_NOT_FOUND, request
            )
        if isinstance(exc, StorageUnavailable):
            return ApiErrorResponse.build(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "artifact storage unavailable",
                status.HTTP_503_SERVICE_UNAVAILABLE,
                request,
            )
        if isinstance(exc, InvalidArtifactInput):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT,
                str(exc),
                status.HTTP_400_BAD_REQUEST,
                request,
                details=exc.details(),
            )
        if isinstance(
            exc,
            (
                InvalidSessionInput,
                UnsupportedArtifactType,
            ),
        ):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, str(exc), status.HTTP_400_BAD_REQUEST, request
            )
        if isinstance(exc, InvalidCompactionSettings):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, str(exc), status.HTTP_400_BAD_REQUEST, request
            )
        if isinstance(exc, InvalidEnterpriseDocument):
            return ApiErrorResponse.build(
                ErrorCode.INVALID_INPUT, exc.message, status.HTTP_400_BAD_REQUEST, request
            )
        if isinstance(exc, (TenantNotFound, CorpusNotFound, DocumentNotFound)):
            return ApiErrorResponse.build(
                ErrorCode.NOT_FOUND, exc.message, status.HTTP_404_NOT_FOUND, request
            )
        if isinstance(exc, DocumentStateConflict):
            return ApiErrorResponse.build(
                ErrorCode.CONFLICT, exc.message, status.HTTP_409_CONFLICT, request
            )
        if isinstance(exc, KnowledgeIngestionUnavailable):
            return ApiErrorResponse.build(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                exc.message,
                status.HTTP_503_SERVICE_UNAVAILABLE,
                request,
            )
        if isinstance(exc, RuntimeRateLimited):
            response = ApiErrorResponse.build(
                ErrorCode.RUNTIME_CAPACITY_EXCEEDED,
                "系统繁忙，运行容量已满",
                status.HTTP_429_TOO_MANY_REQUESTS,
                request,
            )
            if exc.retry_after:
                response["Retry-After"] = exc.retry_after
            return response
        if isinstance(exc, RuntimeUnavailable):
            return ApiErrorResponse.build(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "agent runtime unavailable",
                status.HTTP_502_BAD_GATEWAY,
                request,
            )
        response = exception_handler(exc, context)
        if response is None:
            logger.error(
                "unhandled API error request_id=%s",
                getattr(request, "request_id", None),
                exc_info=exc,
            )
            return ApiErrorResponse.build(
                ErrorCode.INTERNAL,
                "internal server error",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                request,
            )
        if isinstance(exc, APIException):
            if response.status_code == 401:
                code = ErrorCode.UNAUTHENTICATED
            elif response.status_code == 403:
                code = ErrorCode.FORBIDDEN
            else:
                code = ErrorCode.INVALID_INPUT
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            return ApiErrorResponse.build(code, detail, response.status_code, request)
        return response


api_exception_handler = ApiExceptionHandler()

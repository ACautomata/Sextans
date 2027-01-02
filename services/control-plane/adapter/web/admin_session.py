from __future__ import annotations

from uuid import UUID

from application.admin_identity.model import AdminAccount
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore

from adapter.db.repositories import DjangoAdminAccountRepository

ADMIN_SESSION_COOKIE_NAME = "admin_sessionid"
ADMIN_SESSION_SCOPE = "admin"
ADMIN_SESSION_ID_KEY = "admin_id"
ADMIN_SESSION_SCOPE_KEY = "auth_scope"
ADMIN_SESSION_KEY = "admin_session_key"


class AdminSessionManager:
    """Owns the independent ``admin_sessionid`` cookie and its session payload.

    Admin sessions live in the same Django session store as workbench sessions but
    are tagged and addressed by a different cookie name, so the two login states
    are not interchangeable even when a session key is copied across cookies.
    """

    def __init__(self, accounts: DjangoAdminAccountRepository | None = None) -> None:
        self._accounts = accounts if accounts is not None else DjangoAdminAccountRepository()

    def resolve(self, request) -> AdminAccount | None:
        key = request.COOKIES.get(ADMIN_SESSION_COOKIE_NAME)
        if not key:
            return None
        session = SessionStore(session_key=key)
        try:
            data = session.load()
        except Exception:
            return None
        if not isinstance(data, dict) or data.get(ADMIN_SESSION_SCOPE_KEY) != ADMIN_SESSION_SCOPE:
            return None
        admin_id = data.get(ADMIN_SESSION_ID_KEY)
        if not isinstance(admin_id, str):
            return None
        try:
            account = self._accounts.find_by_id(UUID(admin_id))
        except ValueError:
            return None
        if account is None or not account.is_active:
            return None
        return account

    def start(self, admin: AdminAccount) -> str:
        session = SessionStore()
        session[ADMIN_SESSION_SCOPE_KEY] = ADMIN_SESSION_SCOPE
        session[ADMIN_SESSION_ID_KEY] = str(admin.id)
        session.set_expiry(settings.SESSION_COOKIE_AGE)
        session.save()
        return session.session_key

    def end(self, request) -> None:
        key = request.COOKIES.get(ADMIN_SESSION_COOKIE_NAME)
        if key:
            SessionStore(session_key=key).flush()

    @staticmethod
    def attach(response, session_key: str):
        response.set_cookie(
            ADMIN_SESSION_COOKIE_NAME,
            session_key,
            max_age=settings.SESSION_COOKIE_AGE,
            path="/",
            httponly=True,
            samesite=settings.SESSION_COOKIE_SAMESITE,
            secure=settings.SESSION_COOKIE_SECURE,
        )
        return response

    @staticmethod
    def clear(response):
        response.delete_cookie(
            ADMIN_SESSION_COOKIE_NAME,
            path="/",
            samesite=settings.SESSION_COOKIE_SAMESITE,
        )
        return response

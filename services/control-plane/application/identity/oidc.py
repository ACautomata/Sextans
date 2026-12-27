from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlencode

import jwt

from application.audit.model import UNKNOWN_TENANT_ID, AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.identity.model import AccountLocked, InvalidCredentials, User
from application.identity.repository import UserRepository


class OidcError(Exception):
    pass


class OidcNotConfigured(OidcError):
    pass


class OidcStateMismatch(OidcError):
    pass


class OidcProviderError(OidcError):
    pass


class OidcTokenInvalid(OidcError):
    pass


class OidcAccountNotLinked(OidcError):
    pass


@dataclass(frozen=True)
class OidcConfig:
    issuer: str
    client_id: str
    client_secret: str
    redirect_uri: str
    scopes: str
    provider_name: str
    post_login_redirect: str = "/"

    @property
    def enabled(self) -> bool:
        return bool(self.issuer and self.client_id and self.redirect_uri)


@dataclass(frozen=True)
class OidcDiscovery:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    userinfo_endpoint: str
    jwks_uri: str = ""


@dataclass(frozen=True)
class OidcTokens:
    access_token: str
    id_token: str | None = None
    token_type: str = "Bearer"


@dataclass(frozen=True)
class PkceChallenge:
    verifier: str
    challenge: str
    method: str = "S256"


class PkceChallengeGenerator:
    """PKCE S256 challenge generation (RFC 7636)."""

    def generate(self) -> PkceChallenge:
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        return PkceChallenge(verifier=verifier, challenge=challenge)

    def challenge_for(self, verifier: str) -> str:
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


Pkce = PkceChallengeGenerator()


@dataclass(frozen=True)
class OidcAuthorizationRequest:
    state: str
    nonce: str
    code_verifier: str
    authorization_url: str


class OidcClient(Protocol):
    def discover(self, config: OidcConfig) -> OidcDiscovery: ...

    def exchange_code(
        self, config: OidcConfig, code: str, code_verifier: str
    ) -> OidcTokens: ...

    def fetch_userinfo(self, config: OidcConfig, access_token: str) -> dict[str, Any]: ...

    def fetch_jwks(self, config: OidcConfig) -> dict[str, Any]: ...


class StartOidcLogin:
    """Build the Authorization Code + PKCE redirect to the identity provider."""

    def __init__(self, config: OidcConfig, client: OidcClient) -> None:
        self._config = config
        self._client = client

    def execute(self) -> OidcAuthorizationRequest:
        if not self._config.enabled:
            raise OidcNotConfigured("OIDC is not configured")
        discovery = self._client.discover(self._config)
        pkce = Pkce.generate()
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        params = {
            "response_type": "code",
            "client_id": self._config.client_id,
            "redirect_uri": self._config.redirect_uri,
            "scope": self._config.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": pkce.challenge,
            "code_challenge_method": pkce.method,
        }
        separator = "&" if "?" in discovery.authorization_endpoint else "?"
        url = f"{discovery.authorization_endpoint}{separator}{urlencode(params)}"
        return OidcAuthorizationRequest(
            state=state,
            nonce=nonce,
            code_verifier=pkce.verifier,
            authorization_url=url,
        )


class CompleteOidcLogin:
    """Exchange the authorization code, validate the OIDC response and log the user in."""

    def __init__(
        self,
        users: UserRepository,
        client: OidcClient,
        config: OidcConfig,
        audit: AuditSink | None = None,
    ) -> None:
        self._users = users
        self._client = client
        self._config = config
        self._audit = audit

    def execute(
        self,
        *,
        code: str,
        state: str,
        expected_state: str | None,
        expected_nonce: str | None,
        code_verifier: str,
        now: datetime,
    ) -> User:
        if not self._config.enabled:
            raise OidcNotConfigured("OIDC is not configured")
        if (
            not code
            or not expected_state
            or not state
            or not secrets.compare_digest(state, expected_state)
        ):
            self._record_failure(None, "state_mismatch")
            raise OidcStateMismatch("OIDC state mismatch")
        try:
            tokens = self._client.exchange_code(self._config, code, code_verifier)
            claims = self._client.fetch_userinfo(self._config, tokens.access_token)
        except OidcError:
            self._record_failure(None, "provider_error")
            raise
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            self._record_failure(None, "missing_subject")
            raise OidcTokenInvalid("missing subject")
        if tokens.id_token:
            self._validate_id_token(tokens.id_token, subject, expected_nonce, now)
        user = self._users.find_by_external_identity(self._config.provider_name, subject)
        if user is None:
            email = claims.get("email")
            verified = claims.get("email_verified") in (True, "true", "True")
            if isinstance(email, str) and verified:
                user = self._users.find_by_email(email)
                if user is not None:
                    self._users.link_external_identity(
                        self._config.provider_name, subject, user.id
                    )
        if user is None:
            self._record_failure(None, "account_not_linked")
            raise OidcAccountNotLinked("no linked account")
        if not user.is_active:
            self._record_failure(user, "inactive_account")
            raise InvalidCredentials("invalid account")
        if user.is_locked(now):
            self._record_failure(user, "account_locked")
            raise AccountLocked("account temporarily locked", locked_until=user.locked_until)
        tenant = self._users.find_tenant(user.tenant_id)
        if tenant is None or not tenant.is_active:
            self._record_failure(user, "inactive_tenant")
            raise InvalidCredentials("invalid account")
        logged_in = self._users.save_login_success(user, now)
        if logged_in is None:
            self._record_failure(user, "account_locked")
            current = self._users.find_by_id(user.id)
            raise AccountLocked(
                "account temporarily locked", locked_until=current.locked_until if current else None
            )
        if self._audit is not None:
            self._audit.record(
                tenant_id=logged_in.tenant_id,
                actor_id=logged_in.id,
                action=AuditAction.LOGIN,
                resource_type="user",
                resource_id=logged_in.id,
                detail={"method": "oidc", "provider": self._config.provider_name},
            )
        return logged_in

    ID_TOKEN_ALGORITHMS = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512")

    def _validate_id_token(
        self, id_token: str, subject: str, expected_nonce: str | None, now: datetime
    ) -> None:
        try:
            claims = self._decode_verified_id_token(id_token)
        except OidcError as exc:
            reason = "provider_error" if isinstance(exc, OidcProviderError) else "invalid_id_token"
            self._record_failure(None, reason)
            raise
        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        nonce = claims.get("nonce")
        expires = claims.get("exp")
        valid = (
            claims.get("iss") == self._config.issuer
            and self._config.client_id in audiences
            and isinstance(expires, int | float)
            and expires > now.timestamp()
            and claims.get("sub") == subject
            and (expected_nonce is None or nonce == expected_nonce)
        )
        if not valid:
            self._record_failure(None, "invalid_id_token")
            raise OidcTokenInvalid("invalid ID token claims")

    def _decode_verified_id_token(self, id_token: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise OidcTokenInvalid("invalid ID token") from exc
        algorithm = header.get("alg")
        if algorithm not in self.ID_TOKEN_ALGORITHMS:
            raise OidcTokenInvalid("unsupported ID token algorithm")
        jwks = self._client.fetch_jwks(self._config)
        try:
            key_set = jwt.PyJWKSet.from_dict(jwks)
        except jwt.PyJWTError as exc:
            raise OidcTokenInvalid("invalid JWKS") from exc
        signing_key = self._select_key(key_set, header.get("kid"))
        try:
            return jwt.decode(
                id_token,
                signing_key.key,
                algorithms=[algorithm],
                options={"verify_exp": False, "verify_aud": False},
            )
        except jwt.PyJWTError as exc:
            raise OidcTokenInvalid("invalid ID token signature") from exc

    @staticmethod
    def _select_key(key_set: jwt.PyJWKSet, key_id: Any) -> jwt.PyJWK:
        if key_id is not None:
            for key in key_set.keys:
                if key.key_id == key_id:
                    return key
            raise OidcTokenInvalid("unknown ID token signing key")
        if len(key_set.keys) == 1:
            return key_set.keys[0]
        raise OidcTokenInvalid("ID token is missing key id")

    def _record_failure(self, user: User | None, reason: str) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=user.tenant_id if user is not None else UNKNOWN_TENANT_ID,
            actor_id=user.id if user is not None else None,
            action=AuditAction.LOGIN_FAILED,
            outcome=AuditOutcome.DENIED,
            resource_type="user",
            resource_id=user.id if user is not None else None,
            detail={
                "method": "oidc",
                "provider": self._config.provider_name,
                "reason": reason,
            },
        )

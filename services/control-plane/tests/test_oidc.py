from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import jwt
import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.identity.models import UserIdentity as UserIdentityRow
from adapter.db.session.models import AuditLog as AuditLogRow
from adapter.identity.oidc_client import HttpOidcClient
from application.identity.oidc import Pkce
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth.hashers import make_password
from django.test import Client, override_settings
from jwt.algorithms import RSAAlgorithm

ISSUER = "https://idp.example"
CLIENT_ID = "sextans-web"
REDIRECT_URI = "http://testserver/api/auth/oidc/callback"
OIDC_SETTINGS = {
    "OIDC_ISSUER": ISSUER,
    "OIDC_CLIENT_ID": CLIENT_ID,
    "OIDC_CLIENT_SECRET": "client-secret",
    "OIDC_REDIRECT_URI": REDIRECT_URI,
    "OIDC_SCOPES": "openid profile email",
    "OIDC_PROVIDER_NAME": "corp",
    "OIDC_POST_LOGIN_REDIRECT": "/",
}

KEY_ID = "test-signing-key"


class FakeIdpKey:
    """RSA key pair and JWK published by the in-process OIDC provider."""

    def __init__(self) -> None:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
        jwk["kid"] = KEY_ID
        jwk["use"] = "sig"
        jwk["alg"] = "RS256"
        self.private_key = private_key
        self.jwk = jwk


class FakeIdpSigner:
    """Signs id tokens for the fake provider and publishes its verification JWK."""

    def __init__(
        self,
        *,
        signing_key: object | None = None,
        token_algorithm: str = "RS256",
        include_kid: bool = True,
    ) -> None:
        key = FakeIdpKey()
        self.jwk = key.jwk
        self._signing_key = signing_key or key.private_key
        self._token_algorithm = token_algorithm
        self._include_kid = include_kid

    def sign(self, claims: dict) -> str:
        headers = {"kid": KEY_ID} if self._include_kid else {}
        return jwt.encode(
            claims,
            self._signing_key,
            algorithm=self._token_algorithm,
            headers=headers,
        )


class FakeIdp:
    """In-process OIDC provider served through httpx.MockTransport."""

    def __init__(
        self,
        *,
        subject: str = "sub-1",
        email: str | None = "alice@example.com",
        email_verified: bool = True,
        token_status: int = 200,
        signing_key: object | None = None,
        jwks_uri: str | None = None,
        token_algorithm: str = "RS256",
        include_kid: bool = True,
    ) -> None:
        self.subject = subject
        self.email = email
        self.email_verified = email_verified
        self.token_status = token_status
        self.expected_challenge: str | None = None
        self.token_requests: list[dict[str, str]] = []
        self.nonce: str | None = None
        self._jwks_uri = jwks_uri
        self._signer = FakeIdpSigner(
            signing_key=signing_key,
            token_algorithm=token_algorithm,
            include_kid=include_kid,
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/.well-known/openid-configuration":
            payload = {
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": f"{ISSUER}/token",
                "userinfo_endpoint": f"{ISSUER}/userinfo",
            }
            if self._jwks_uri != "":
                payload["jwks_uri"] = self._jwks_uri or f"{ISSUER}/jwks"
            return httpx.Response(200, json=payload)
        if request.method == "GET" and request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [self._signer.jwk]})
        if request.method == "POST" and request.url.path == "/token":
            form = parse_qs(request.content.decode())
            flat = {key: values[0] for key, values in form.items()}
            self.token_requests.append(flat)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            if self.expected_challenge is not None:
                assert Pkce.challenge_for(flat["code_verifier"]) == self.expected_challenge
            id_token = self._signer.sign(
                {
                    "iss": ISSUER,
                    "aud": CLIENT_ID,
                    "sub": self.subject,
                    "nonce": self.nonce,
                    "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
                }
            )
            return httpx.Response(
                200,
                json={
                    "access_token": "access-token-1",
                    "id_token": id_token,
                    "token_type": "Bearer",
                },
            )
        if request.method == "GET" and request.url.path == "/userinfo":
            assert request.headers["Authorization"] == "Bearer access-token-1"
            payload = {"sub": self.subject, "name": "Alice"}
            if self.email is not None:
                payload["email"] = self.email
                payload["email_verified"] = self.email_verified
            return httpx.Response(200, json=payload)
        return httpx.Response(404, json={"error": "not_found"})

    def client(self) -> HttpOidcClient:
        return HttpOidcClient(http_client=httpx.Client(transport=self.transport()))


class TestOidc:
    def create_tenant(self) -> TenantRow:
        return TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
        )

    def create_user(
        self,
        tenant: TenantRow, username: str | None = None, email: str | None = None
    ) -> UserRow:
        return UserRow.objects.using("default").create(
            tenant=tenant,
            username=username or f"user-{uuid4().hex[:8]}",
            role="member",
            email=email,
            password_hash=make_password("demo1234"),
        )

    def rsa_key_pair(self) -> tuple[object, dict]:
        key = FakeIdpKey()
        return key.private_key, key.jwk

    def start_login(self, client: Client) -> dict[str, str]:
        response = client.get("/api/auth/oidc/login")
        assert response.status_code == 302
        location = urlparse(response["Location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == f"{ISSUER}/authorize"
        params = {key: values[0] for key, values in parse_qs(location.query).items()}
        return params

    def test_pkce_challenge_matches_rfc7636_vector(self) -> None:
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        assert Pkce.challenge_for(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        generated = Pkce.generate()
        assert generated.method == "S256"
        assert Pkce.challenge_for(generated.verifier) == generated.challenge
        assert len(generated.verifier) >= 43

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_login_redirects_with_pkce_state_and_nonce(self) -> None:
        idp = FakeIdp()
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)

        assert params["response_type"] == "code"
        assert params["client_id"] == CLIENT_ID
        assert params["redirect_uri"] == REDIRECT_URI
        assert params["scope"] == "openid profile email"
        assert params["code_challenge_method"] == "S256"
        assert params["code_challenge"]
        assert params["state"]
        assert params["nonce"]

        session = client.session
        assert session["oidc_state"] == params["state"]
        assert session["oidc_nonce"] == params["nonce"]
        assert Pkce.challenge_for(session["oidc_code_verifier"]) == params["code_challenge"]

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_callback_exchanges_code_and_logs_in_linked_identity(self) -> None:
        tenant = self.create_tenant()
        user = self.create_user(tenant, username="alice")
        UserIdentityRow.objects.using("default").create(
            user=user, provider="corp", subject="sub-1"
        )
        idp = FakeIdp(subject="sub-1")
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            idp.expected_challenge = params["code_challenge"]
            idp.nonce = params["nonce"]
            callback = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}",
                REMOTE_ADDR="10.7.0.1",
            )

        assert callback.status_code == 302
        assert callback["Location"] == "/"
        assert client.session["user_id"] == str(user.id)
        token_request = idp.token_requests[0]
        assert token_request["grant_type"] == "authorization_code"
        assert token_request["code"] == "auth-code-1"
        assert token_request["redirect_uri"] == REDIRECT_URI
        assert token_request["client_id"] == CLIENT_ID
        assert token_request["client_secret"] == "client-secret"
        assert token_request["code_verifier"]

        entry = AuditLogRow.objects.using("session").get(action="auth.login")
        assert entry.actor_id == user.id
        assert entry.detail == {"method": "oidc", "provider": "corp"}
        user.refresh_from_db(using="default")
        assert user.last_login_at is not None

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_reports_remaining_lock_time_after_identity_verification(self) -> None:
        user = self.create_user(self.create_tenant())
        UserIdentityRow.objects.using("default").create(
            user=user, provider="corp", subject="sub-1"
        )
        idp = FakeIdp()
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            idp.nonce = params["nonce"]
            user.locked_until = datetime.now(UTC) + timedelta(seconds=90)
            user.save(update_fields=["locked_until"])
            response = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}"
            )
        assert response.status_code == 429
        assert response.json()["code"] == "ACCOUNT_LOCKED"
        assert 0 < int(response["Retry-After"]) <= 90
        assert "user_id" not in client.session

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_callback_rejects_state_mismatch(self) -> None:
        idp = FakeIdp()
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            self.start_login(client)
            response = client.get("/api/auth/oidc/callback?code=auth-code-1&state=wrong-state")
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_INPUT"
        assert "user_id" not in client.session
        assert idp.token_requests == []
        failure = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert failure.detail["reason"] == "state_mismatch"

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_callback_rejects_unlinked_account(self) -> None:
        idp = FakeIdp(subject="unknown-sub", email="nobody@example.com", email_verified=False)
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            idp.nonce = params["nonce"]
            response = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}"
            )
        assert response.status_code == 403
        assert response.json()["code"] == "FORBIDDEN"
        assert "user_id" not in client.session
        failure = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert failure.detail["reason"] == "account_not_linked"

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_callback_links_verified_email_to_existing_user(self) -> None:
        tenant = self.create_tenant()
        user = self.create_user(tenant, username="alice", email="alice@example.com")
        idp = FakeIdp(subject="sub-new", email="alice@example.com", email_verified=True)
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            idp.nonce = params["nonce"]
            response = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}"
            )
        assert response.status_code == 302
        assert client.session["user_id"] == str(user.id)
        identity = UserIdentityRow.objects.using("default").get(provider="corp", subject="sub-new")
        assert identity.user_id == user.id

    @pytest.mark.django_db(databases=["default", "session"])
    def test_oidc_endpoints_return_404_when_not_configured(self) -> None:
        client = Client()
        assert client.get("/api/auth/oidc/login").status_code == 404
        assert client.get("/api/auth/oidc/callback?code=x&state=y").status_code == 404

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_local_login_still_works_when_oidc_is_configured(self) -> None:
        tenant = self.create_tenant()
        self.create_user(tenant, username="demo", email="demo@example.com")
        client = Client()
        response = client.post(
            "/api/auth/login",
            data=json.dumps({"username": "demo", "password": "demo1234"}),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert response.json()["user"]["username"] == "demo"

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_provider_failure_returns_generic_401_without_stack(self) -> None:
        idp = FakeIdp(token_status=500)
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            response = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}",
                REMOTE_ADDR="10.7.0.9",
            )
        assert response.status_code == 401
        body = response.content.decode()
        assert "Traceback" not in body
        assert "token exchange failed" not in body
        assert response.json()["code"] == "UNAUTHENTICATED"

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_callback_rejects_id_token_signed_by_unknown_key(self) -> None:
        tenant = self.create_tenant()
        user = self.create_user(tenant, username="alice")
        UserIdentityRow.objects.using("default").create(
            user=user, provider="corp", subject="sub-1"
        )
        wrong_key, _jwk = self.rsa_key_pair()
        idp = FakeIdp(subject="sub-1", signing_key=wrong_key)
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            idp.nonce = params["nonce"]
            response = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}"
            )
        assert response.status_code == 401
        assert response.json()["code"] == "UNAUTHENTICATED"
        assert "user_id" not in client.session
        failure = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert failure.detail["reason"] == "invalid_id_token"

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_callback_rejects_unsigned_or_hmac_id_token(self) -> None:
        tenant = self.create_tenant()
        user = self.create_user(tenant, username="alice")
        UserIdentityRow.objects.using("default").create(
            user=user, provider="corp", subject="sub-1"
        )
        idp = FakeIdp(subject="sub-1", signing_key="shared-secret", token_algorithm="HS256")
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            idp.nonce = params["nonce"]
            response = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}"
            )
        assert response.status_code == 401
        assert "user_id" not in client.session
        failure = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert failure.detail["reason"] == "invalid_id_token"

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_callback_rejects_when_provider_has_no_jwks_endpoint(self) -> None:
        tenant = self.create_tenant()
        user = self.create_user(tenant, username="alice")
        UserIdentityRow.objects.using("default").create(
            user=user, provider="corp", subject="sub-1"
        )
        idp = FakeIdp(subject="sub-1", jwks_uri="")
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            idp.nonce = params["nonce"]
            response = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}"
            )
        assert response.status_code == 401
        assert "user_id" not in client.session
        failure = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert failure.detail["reason"] == "provider_error"

    @pytest.mark.django_db(databases=["default", "session"])
    @override_settings(**OIDC_SETTINGS)
    def test_oidc_callback_rejects_tampered_id_token_claims(self) -> None:
        tenant = self.create_tenant()
        user = self.create_user(tenant, username="alice")
        UserIdentityRow.objects.using("default").create(
            user=user, provider="corp", subject="sub-1"
        )
        idp = FakeIdp(subject="sub-1")
        original_handle = idp.handle

        def tampered(request: httpx.Request) -> httpx.Response:
            response = original_handle(request)
            if request.url.path == "/token" and response.status_code == 200:
                payload = response.json()
                header, body, signature = payload["id_token"].split(".")
                padded = body + "=" * (-len(body) % 4)
                claims = json.loads(base64.urlsafe_b64decode(padded))
                claims["sub"] = "tampered-subject"
                forged = (
                    base64.urlsafe_b64encode(json.dumps(claims).encode())
                    .rstrip(b"=")
                    .decode()
                )
                payload["id_token"] = f"{header}.{forged}.{signature}"
                return httpx.Response(200, json=payload)
            return response

        idp.transport = lambda: httpx.MockTransport(tampered)
        client = Client()
        with patch("adapter.web.views.OidcClientFactory.create", return_value=idp.client()):
            params = self.start_login(client)
            idp.nonce = params["nonce"]
            response = client.get(
                f"/api/auth/oidc/callback?code=auth-code-1&state={params['state']}"
            )
        assert response.status_code == 401
        assert "user_id" not in client.session
        failure = AuditLogRow.objects.using("session").get(action="auth.login_failed")
        assert failure.detail["reason"] == "invalid_id_token"

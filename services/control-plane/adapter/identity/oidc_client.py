from __future__ import annotations

from typing import Any

import httpx
from application.identity.oidc import (
    OidcConfig,
    OidcDiscovery,
    OidcProviderError,
    OidcTokens,
)
from django.conf import settings


class OidcConfigurationLoader:
    def load(self) -> OidcConfig:
        return OidcConfig(
            issuer=settings.OIDC_ISSUER,
            client_id=settings.OIDC_CLIENT_ID,
            client_secret=settings.OIDC_CLIENT_SECRET,
            redirect_uri=settings.OIDC_REDIRECT_URI,
            scopes=settings.OIDC_SCOPES,
            provider_name=settings.OIDC_PROVIDER_NAME,
            post_login_redirect=settings.OIDC_POST_LOGIN_REDIRECT,
        )


OidcSettings = OidcConfigurationLoader()


class HttpOidcClient:
    """OIDC client using discovery, token and userinfo endpoints over HTTP."""

    def __init__(self, http_client: httpx.Client | None = None, timeout: float = 5.0) -> None:
        self._http = http_client or httpx.Client(timeout=timeout)
        self._discoveries: dict[str, OidcDiscovery] = {}
        self._jwks: dict[str, dict[str, Any]] = {}

    def discover(self, config: OidcConfig) -> OidcDiscovery:
        cached = self._discoveries.get(config.issuer)
        if cached is not None:
            return cached
        url = f"{config.issuer.rstrip('/')}/.well-known/openid-configuration"
        try:
            response = self._http.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise OidcProviderError("identity provider discovery failed") from exc
        if response.status_code != 200:
            raise OidcProviderError("identity provider discovery failed")
        try:
            payload = response.json()
        except ValueError as exc:
            raise OidcProviderError("identity provider discovery failed") from exc
        if payload.get("issuer") != config.issuer:
            raise OidcProviderError("identity provider issuer mismatch")
        try:
            discovery = OidcDiscovery(
                issuer=payload["issuer"],
                authorization_endpoint=payload["authorization_endpoint"],
                token_endpoint=payload["token_endpoint"],
                userinfo_endpoint=payload["userinfo_endpoint"],
                jwks_uri=str(payload.get("jwks_uri") or ""),
            )
        except KeyError as exc:
            raise OidcProviderError("identity provider discovery incomplete") from exc
        self._discoveries[config.issuer] = discovery
        return discovery

    def exchange_code(self, config: OidcConfig, code: str, code_verifier: str) -> OidcTokens:
        discovery = self.discover(config)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": config.redirect_uri,
            "client_id": config.client_id,
            "code_verifier": code_verifier,
        }
        if config.client_secret:
            form["client_secret"] = config.client_secret
        try:
            response = self._http.post(
                discovery.token_endpoint,
                data=form,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise OidcProviderError("token exchange failed") from exc
        if response.status_code != 200:
            raise OidcProviderError("token exchange failed")
        try:
            payload = response.json()
        except ValueError as exc:
            raise OidcProviderError("token exchange failed") from exc
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise OidcProviderError("token exchange returned no access token")
        id_token = payload.get("id_token")
        return OidcTokens(
            access_token=access_token,
            id_token=id_token if isinstance(id_token, str) else None,
            token_type=str(payload.get("token_type", "Bearer")),
        )

    def fetch_jwks(self, config: OidcConfig) -> dict[str, Any]:
        cached = self._jwks.get(config.issuer)
        if cached is not None:
            return cached
        discovery = self.discover(config)
        if not discovery.jwks_uri:
            raise OidcProviderError("identity provider has no JWKS endpoint")
        try:
            response = self._http.get(
                discovery.jwks_uri, headers={"Accept": "application/json"}
            )
        except httpx.HTTPError as exc:
            raise OidcProviderError("JWKS request failed") from exc
        if response.status_code != 200:
            raise OidcProviderError("JWKS request failed")
        try:
            payload = response.json()
        except ValueError as exc:
            raise OidcProviderError("JWKS response invalid") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("keys"), list):
            raise OidcProviderError("JWKS response invalid")
        self._jwks[config.issuer] = payload
        return payload

    def fetch_userinfo(self, config: OidcConfig, access_token: str) -> dict[str, Any]:
        discovery = self.discover(config)
        try:
            response = self._http.get(
                discovery.userinfo_endpoint,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise OidcProviderError("userinfo request failed") from exc
        if response.status_code != 200:
            raise OidcProviderError("userinfo request failed")
        try:
            payload = response.json()
        except ValueError as exc:
            raise OidcProviderError("userinfo request failed") from exc
        if not isinstance(payload, dict):
            raise OidcProviderError("userinfo response invalid")
        return payload


class OidcClientCreator:
    def create(self) -> HttpOidcClient:
        return HttpOidcClient(timeout=settings.OIDC_HTTP_TIMEOUT)


OidcClientFactory = OidcClientCreator()

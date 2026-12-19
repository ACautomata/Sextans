from __future__ import annotations

import jwt
from fastmcp.server.auth import AccessToken, TokenVerifier

from sextans_common.tokens import InternalToken


class InternalJwtVerifier(TokenVerifier):
    """Verifies short-lived internal JWTs issued by the agent runtime."""

    def __init__(self, secret: str, required_scope: str = "mcp:compound") -> None:
        super().__init__()
        self._secret = secret
        self._required_scope = required_scope

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = InternalToken.verify(
                token, secret=self._secret, required_scope=self._required_scope
            )
        except jwt.InvalidTokenError:
            return None
        return AccessToken(
            token=token,
            client_id=str(claims.get("user_id", "internal")),
            scopes=[self._required_scope],
            claims=dict(claims),
        )

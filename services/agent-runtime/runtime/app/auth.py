from __future__ import annotations

import jwt
from fastapi import HTTPException, status
from sextans.common import InternalToken


class InternalTokenVerifier:
    """Verifies a short-lived internal JWT against an injected secret and scope."""

    def __init__(self, secret: str, required_scope: str = "runtime:run") -> None:
        self._secret = secret
        self._required_scope = required_scope

    def __call__(self, authorization: str | None) -> dict:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="missing token"
            )
        token = authorization.removeprefix("Bearer ").strip()
        try:
            return InternalToken.verify(
                token,
                secret=self._secret,
                required_scope=self._required_scope,
            )
        except jwt.InvalidTokenError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
            ) from exc

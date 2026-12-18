from __future__ import annotations

import jwt
from fastapi import Header, HTTPException, status
from sextans_common import InternalToken

from runtime_app.config import Settings


class InternalTokenVerifier:
    def __call__(self, authorization: str | None = Header(default=None)) -> dict:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="missing token"
            )
        token = authorization.removeprefix("Bearer ").strip()
        try:
            return InternalToken.verify(
                token,
                secret=Settings.from_env().internal_jwt_secret,
                required_scope="runtime:run",
            )
        except jwt.InvalidTokenError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
            ) from exc


internal_token_verifier = InternalTokenVerifier()

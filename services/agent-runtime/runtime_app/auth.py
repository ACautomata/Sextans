from __future__ import annotations

import jwt
from fastapi import Header, HTTPException, status
from sextans_common import InternalToken

from runtime_app.config import Settings


class InternalTokenVerifier:
    def __init__(self, required_scope: str = "runtime:run") -> None:
        self._required_scope = required_scope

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
                required_scope=self._required_scope,
            )
        except jwt.InvalidTokenError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token"
            ) from exc


internal_token_verifier = InternalTokenVerifier()
resume_token_verifier = InternalTokenVerifier("runtime:resume")
cancel_token_verifier = InternalTokenVerifier("runtime:cancel")
handoff_token_verifier = InternalTokenVerifier("runtime:handoff_draft")

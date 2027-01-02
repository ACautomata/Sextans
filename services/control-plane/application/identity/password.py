from __future__ import annotations

import unicodedata
from collections.abc import Iterable

from application.identity.blocked_passwords import BLOCKED_PASSWORDS
from application.identity.model import InvalidIdentityInput

DEFAULT_BLOCKED_PASSWORDS = frozenset(password.casefold() for password in BLOCKED_PASSWORDS)


class PasswordPolicy:
    """Password rules for locally created accounts.

    The thresholds follow NIST SP 800-63B-4 Sec. 3.1.1.2 (single-factor passwords:
    minimum 15 code points, accept printable ASCII/space/Unicode, no composition
    rules, compare the entire password against a blocklist of common or compromised
    passwords) and the OWASP Authentication Cheat Sheet.
    """

    def __init__(
        self,
        *,
        min_length: int = 15,
        max_length: int = 1024,
        blocked_passwords: Iterable[str] = (),
    ) -> None:
        self._min_length = min_length
        self._max_length = max_length
        self._blocked_passwords = DEFAULT_BLOCKED_PASSWORDS | frozenset(
            password.casefold() for password in blocked_passwords
        )

    def validate(
        self,
        password: str,
        *,
        username: str,
        tenant_slug: str = "",
        tenant_name: str = "",
    ) -> None:
        if not isinstance(password, str):
            raise InvalidIdentityInput("password must be a string")
        if not password.strip():
            raise InvalidIdentityInput("password must not be blank")
        if any(unicodedata.category(character) in ("Cc", "Cs") for character in password):
            raise InvalidIdentityInput("password must not contain control characters")
        if len(password) < self._min_length:
            raise InvalidIdentityInput(
                f"password must be at least {self._min_length} characters"
            )
        if len(password) > self._max_length:
            raise InvalidIdentityInput(
                f"password must be at most {self._max_length} characters"
            )
        normalized = password.casefold()
        context_terms = (
            username.strip().casefold(),
            tenant_slug.strip().casefold(),
            tenant_name.strip().casefold(),
        )
        if normalized in context_terms:
            raise InvalidIdentityInput(
                "password must not match the username or tenant identifiers"
            )
        if normalized in self._blocked_passwords:
            raise InvalidIdentityInput(
                "password is too common or has appeared in a data breach; "
                "choose a different password"
            )

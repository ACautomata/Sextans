from __future__ import annotations

import json
from unittest.mock import patch
from uuid import uuid4

from adapter.web.views import LoginView
from application.identity.model import User
from django.test import RequestFactory

CSRF_TOKEN = "a" * 32


class FakeSession:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.cycled = False

    def cycle_key(self) -> None:
        self.cycled = True

    def __setitem__(self, key: str, value: str) -> None:
        self.values[key] = value


class TestHttpCsrf:
    def make_login_request(self, origin: str, csrf_token: str | None = None):
        factory = RequestFactory()
        headers: dict[str, str] = {"HTTP_HOST": "localhost:8080", "HTTP_ORIGIN": origin}
        if csrf_token is not None:
            headers["HTTP_COOKIE"] = f"csrftoken={csrf_token}"
            headers["HTTP_X_CSRFTOKEN"] = csrf_token
        request = factory.post(
            "/api/auth/login",
            data=json.dumps({"username": "demo", "password": "demo1234"}),
            content_type="application/json",
            **headers,
        )
        request.session = FakeSession()
        return request

    def test_cross_site_login_without_csrf_token_is_rejected(self) -> None:
        response = LoginView.as_view()(self.make_login_request("http://evil.example"))
        assert response.status_code == 403

    def test_same_origin_login_with_csrf_token_succeeds_and_rotates_token(self) -> None:
        user = User(
            id=uuid4(),
            tenant_id=uuid4(),
            username="demo",
            role="member",
            password_hash="hash",
        )
        request = self.make_login_request("http://localhost:8080", CSRF_TOKEN)
        with patch("adapter.web.views.AuthenticateUser") as use_case:
            use_case.return_value.execute.return_value = user
            response = LoginView.as_view()(request)

        assert response.status_code == 200
        assert request.session.cycled
        assert request.session.values["user_id"] == str(user.id)
        assert request.META["CSRF_COOKIE"] != CSRF_TOKEN

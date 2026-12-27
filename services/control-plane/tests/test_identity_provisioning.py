from __future__ import annotations

import json
import sys
from io import StringIO
from uuid import uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from django.contrib.auth.hashers import check_password, make_password
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client


class NonInteractiveInput:
    def isatty(self) -> bool:
        return False


class TestIdentityProvisioning:
    def tenant_admin_args(self,
        *,
        tenant_name: str = "艾克米材料",
        tenant_slug: str | None = None,
        username: str | None = None,
        email: str = "admin@acme.test",
        display_name: str = "初始管理员",
        password: str | None = "S3cure-pass!",
    ) -> list[str]:
        suffix = uuid4().hex[:8]
        args = [
            "--tenant-name",
            tenant_name,
            "--tenant-slug",
            tenant_slug if tenant_slug is not None else f"acme-{suffix}",
            "--username",
            username if username is not None else f"admin-{suffix}",
            "--email",
            email,
            "--display-name",
            display_name,
        ]
        if password is not None:
            args.extend(["--password", password])
        return args

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_creates_active_tenant_and_login_ready_admin(self) -> None:
        slug = f"acme-{uuid4().hex[:8]}"
        username = f"admin-{uuid4().hex[:8]}"
        stdout = StringIO()

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(tenant_slug=slug, username=username),
            stdout=stdout,
        )

        tenant = TenantRow.objects.using("default").get(slug=slug)
        assert tenant.name == "艾克米材料"
        assert tenant.status == "active"
        user = UserRow.objects.using("default").get(username=username)
        assert user.tenant_id == tenant.id
        assert user.role == "admin"
        assert user.email == "admin@acme.test"
        assert user.display_name == "初始管理员"
        assert user.is_active is True
        assert user.password_hash != "S3cure-pass!"
        assert check_password("S3cure-pass!", user.password_hash)
        assert slug in stdout.getvalue()
        assert username in stdout.getvalue()

        response = Client().post(
            "/api/auth/login",
            data=json.dumps({"username": username, "password": "S3cure-pass!"}),
            content_type="application/json",
            REMOTE_ADDR="10.2.0.1",
        )
        assert response.status_code == 200
        assert response.json()["user"]["role"] == "admin"
        assert response.json()["user"]["tenant_id"] == str(tenant.id)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_reads_password_from_environment(self, monkeypatch) -> None:
        monkeypatch.setenv("SEXTANS_ADMIN_PASSWORD", "Env-s3cret!")
        slug = f"env-{uuid4().hex[:8]}"
        username = f"env-admin-{uuid4().hex[:8]}"

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(tenant_slug=slug, username=username, password=None),
        )

        user = UserRow.objects.using("default").get(username=username)
        assert check_password("Env-s3cret!", user.password_hash)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_rejects_existing_tenant_slug(self) -> None:
        slug = f"taken-{uuid4().hex[:8]}"
        TenantRow.objects.using("default").create(name="已有租户", slug=slug)
        username = f"new-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(tenant_slug=slug, username=username),
            )

        assert TenantRow.objects.using("default").filter(slug=slug).count() == 1
        assert not UserRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_rejects_existing_username_case_insensitively(self) -> None:
        other = TenantRow.objects.using("default").create(
            name="其他租户", slug=f"other-{uuid4().hex[:8]}"
        )
        UserRow.objects.using("default").create(
            tenant=other,
            username="Occupied",
            role="member",
            password_hash=make_password("demo1234"),
        )
        slug = f"new-{uuid4().hex[:8]}"

        with pytest.raises(CommandError):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(tenant_slug=slug, username="occupied"),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize(
        ("flag", "value"),
        [
            ("--tenant-name", "  "),
            ("--tenant-slug", ""),
            ("--username", " "),
            ("--password", ""),
        ],
    )
    def test_create_tenant_admin_rejects_blank_required_fields(self,
        monkeypatch, flag: str, value: str
    ) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        slug = f"blank-{uuid4().hex[:8]}"
        username = f"blank-admin-{uuid4().hex[:8]}"
        args = self.tenant_admin_args(tenant_slug=slug, username=username)
        args[args.index(flag) + 1] = value

        with pytest.raises(CommandError):
            call_command("create_tenant_admin", *args)

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()
        assert not UserRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_requires_password_when_non_interactive(self, monkeypatch) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sys, "stdin", NonInteractiveInput())
        slug = f"nopass-{uuid4().hex[:8]}"
        username = f"nopass-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(tenant_slug=slug, username=username, password=None),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()

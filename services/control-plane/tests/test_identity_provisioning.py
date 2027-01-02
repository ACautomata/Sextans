from __future__ import annotations

import getpass
import io
import json
import sys
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from adapter.db.identity.models import AdminAccount as AdminAccountRow
from adapter.db.identity.models import Tenant as TenantRow
from django.contrib.auth.hashers import check_password, make_password
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client

ADMIN_PASSWORD = "Sextans-Admin-Pass-2026"
ENV_PASSWORD = "Env-Sextans-Admin-2026"
STDIN_PASSWORD = "Stdin-Sextans-Admin-2026"
PROMPT_PASSWORD = "Prompt-Sextans-Admin-2026"


class NonInteractiveInput:
    def isatty(self) -> bool:
        return False


class TerminalInput:
    def isatty(self) -> bool:
        return True

    def readline(self) -> str:
        raise AssertionError("interactive password resolution must not read stdin")


class ScriptedPrompt:
    def __init__(self, answers: list[str]) -> None:
        self._answers = answers
        self.prompts: list[str] = []

    def __call__(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        if not self._answers:
            raise AssertionError("unexpected extra password prompt")
        return self._answers.pop(0)


class TestIdentityProvisioning:
    def tenant_admin_args(
        self,
        *,
        tenant_name: str = "艾克米材料",
        tenant_slug: str | None = None,
        username: str | None = None,
        email: str = "admin@acme.test",
        display_name: str = "初始管理员",
        password: str | None = ADMIN_PASSWORD,
        password_stdin: bool = False,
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
        if password_stdin:
            args.append("--password-stdin")
        return args

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_creates_active_tenant_and_login_ready_admin(self) -> None:
        # The command provisions a tenant and an administrator account for the
        # management portal; the workbench no longer has an admin role.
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
        admin = AdminAccountRow.objects.using("default").get(username=username)
        assert admin.email == "admin@acme.test"
        assert admin.display_name == "初始管理员"
        assert admin.is_active is True
        assert admin.password_hash != ADMIN_PASSWORD
        assert admin.password_hash.startswith("argon2$argon2id$")
        assert check_password(ADMIN_PASSWORD, admin.password_hash)
        assert slug in stdout.getvalue()
        assert username in stdout.getvalue()
        assert ADMIN_PASSWORD not in stdout.getvalue()

        client = Client()
        me = client.get("/api/admin/me")
        assert me.status_code == 200 and me.json()["admin"] is None
        response = client.post(
            "/api/admin/login",
            data=json.dumps({"username": username, "password": ADMIN_PASSWORD}),
            content_type="application/json",
            REMOTE_ADDR="10.2.0.1",
        )
        assert response.status_code == 200
        assert response.json()["admin"]["username"] == username
        assert "admin_sessionid" in response.cookies

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_reads_password_from_environment(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("SEXTANS_ADMIN_PASSWORD", ENV_PASSWORD)
        slug = f"env-{uuid4().hex[:8]}"
        username = f"env-admin-{uuid4().hex[:8]}"

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(tenant_slug=slug, username=username, password=None),
        )

        admin = AdminAccountRow.objects.using("default").get(username=username)
        assert check_password(ENV_PASSWORD, admin.password_hash)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_reads_password_from_stdin(
        self, monkeypatch
    ) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD_BLOCKLIST_FILE", raising=False)
        monkeypatch.setattr(sys, "stdin", io.StringIO(f"{STDIN_PASSWORD}\n"))
        slug = f"stdin-{uuid4().hex[:8]}"
        username = f"stdin-admin-{uuid4().hex[:8]}"
        stdout = StringIO()

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(
                tenant_slug=slug, username=username, password=None, password_stdin=True
            ),
            stdout=stdout,
        )

        admin = AdminAccountRow.objects.using("default").get(username=username)
        assert check_password(STDIN_PASSWORD, admin.password_hash)
        assert STDIN_PASSWORD not in stdout.getvalue()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_password_stdin_takes_precedence_over_environment(self, monkeypatch) -> None:
        monkeypatch.setenv("SEXTANS_ADMIN_PASSWORD", ENV_PASSWORD)
        monkeypatch.setattr(sys, "stdin", io.StringIO(f"{STDIN_PASSWORD}\n"))
        slug = f"stdin-env-{uuid4().hex[:8]}"
        username = f"stdin-env-admin-{uuid4().hex[:8]}"

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(
                tenant_slug=slug, username=username, password=None, password_stdin=True
            ),
        )

        admin = AdminAccountRow.objects.using("default").get(username=username)
        assert check_password(STDIN_PASSWORD, admin.password_hash)
        assert not check_password(ENV_PASSWORD, admin.password_hash)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_explicit_password_takes_precedence_over_environment(self, monkeypatch) -> None:
        monkeypatch.setenv("SEXTANS_ADMIN_PASSWORD", ENV_PASSWORD)
        slug = f"explicit-{uuid4().hex[:8]}"
        username = f"explicit-admin-{uuid4().hex[:8]}"

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(tenant_slug=slug, username=username),
        )

        admin = AdminAccountRow.objects.using("default").get(username=username)
        assert check_password(ADMIN_PASSWORD, admin.password_hash)
        assert not check_password(ENV_PASSWORD, admin.password_hash)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_password_stdin_preserves_spaces_around_password(self, monkeypatch) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        padded = "  Padded Admin Passphrase 2026  "
        monkeypatch.setattr(sys, "stdin", io.StringIO(f"{padded}\n"))
        slug = f"padded-{uuid4().hex[:8]}"
        username = f"padded-admin-{uuid4().hex[:8]}"

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(
                tenant_slug=slug, username=username, password=None, password_stdin=True
            ),
        )

        admin = AdminAccountRow.objects.using("default").get(username=username)
        assert check_password(padded, admin.password_hash)
        assert not check_password(padded.strip(), admin.password_hash)

    @pytest.mark.django_db(databases=["default", "session"])
    def test_password_stdin_rejects_terminal_input(self, monkeypatch) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sys, "stdin", TerminalInput())
        slug = f"stdin-tty-{uuid4().hex[:8]}"
        username = f"stdin-tty-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError, match="piped"):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(
                    tenant_slug=slug, username=username, password=None, password_stdin=True
                ),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()
        assert not AdminAccountRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("stdin_text", ["", "\n", "   \n"])
    def test_password_stdin_rejects_empty_or_blank_input(
        self, monkeypatch, stdin_text: str
    ) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
        slug = f"stdin-empty-{uuid4().hex[:8]}"
        username = f"stdin-empty-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(
                    tenant_slug=slug, username=username, password=None, password_stdin=True
                ),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()
        assert not AdminAccountRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_password_and_password_stdin_are_mutually_exclusive(self, monkeypatch) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sys, "stdin", io.StringIO(f"{STDIN_PASSWORD}\n"))
        slug = f"both-{uuid4().hex[:8]}"
        username = f"both-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError, match="not both"):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(
                    tenant_slug=slug, username=username, password=ADMIN_PASSWORD,
                    password_stdin=True,
                ),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_interactive_prompt_uses_hidden_input_with_confirmation(self, monkeypatch) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sys, "stdin", TerminalInput())
        prompt = ScriptedPrompt([PROMPT_PASSWORD, PROMPT_PASSWORD])
        monkeypatch.setattr(getpass, "getpass", prompt)
        slug = f"prompt-{uuid4().hex[:8]}"
        username = f"prompt-admin-{uuid4().hex[:8]}"

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(tenant_slug=slug, username=username, password=None),
        )

        admin = AdminAccountRow.objects.using("default").get(username=username)
        assert check_password(PROMPT_PASSWORD, admin.password_hash)
        assert len(prompt.prompts) == 2
        assert "Admin password" in prompt.prompts[0]
        assert "Confirm" in prompt.prompts[1]

    @pytest.mark.django_db(databases=["default", "session"])
    def test_interactive_prompt_rejects_mismatched_confirmation(self, monkeypatch) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sys, "stdin", TerminalInput())
        prompt = ScriptedPrompt([PROMPT_PASSWORD, "Different-Admin-Pass-2026"])
        monkeypatch.setattr(getpass, "getpass", prompt)
        slug = f"mismatch-{uuid4().hex[:8]}"
        username = f"mismatch-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError, match="do not match"):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(tenant_slug=slug, username=username, password=None),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()
        assert not AdminAccountRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_environment_password_takes_precedence_over_interactive_prompt(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv("SEXTANS_ADMIN_PASSWORD", ENV_PASSWORD)
        monkeypatch.setattr(sys, "stdin", TerminalInput())
        prompt = ScriptedPrompt([])
        monkeypatch.setattr(getpass, "getpass", prompt)
        slug = f"env-prompt-{uuid4().hex[:8]}"
        username = f"env-prompt-admin-{uuid4().hex[:8]}"

        call_command(
            "create_tenant_admin",
            *self.tenant_admin_args(tenant_slug=slug, username=username, password=None),
        )

        admin = AdminAccountRow.objects.using("default").get(username=username)
        assert check_password(ENV_PASSWORD, admin.password_hash)
        assert prompt.prompts == []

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
        assert not AdminAccountRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_rejects_existing_username_case_insensitively(self) -> None:
        AdminAccountRow.objects.using("default").create(
            username="Occupied",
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
        assert not AdminAccountRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize(
        "password",
        ["Short-pass-14!", "   ", "Demon1Q2W3E4R5T"],
    )
    def test_create_tenant_admin_rejects_weak_password_without_partial_tenant(
        self, monkeypatch, password: str
    ) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        slug = f"weak-{uuid4().hex[:8]}"
        username = f"weak-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError) as failure:
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(tenant_slug=slug, username=username, password=password),
            )

        assert "password" in str(failure.value)
        assert not TenantRow.objects.using("default").filter(slug=slug).exists()
        assert not AdminAccountRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_loads_extra_blocklist_file(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        blocked = "Custom-Blocked-Admin-Pass-2026"
        blocklist = tmp_path / "blocklist.txt"
        blocklist.write_text(f"{blocked}\n", encoding="utf-8")
        monkeypatch.setenv("SEXTANS_ADMIN_PASSWORD_BLOCKLIST_FILE", str(blocklist))
        slug = f"blocklist-{uuid4().hex[:8]}"
        username = f"blocklist-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError, match="common or has appeared"):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(
                    tenant_slug=slug, username=username, password=blocked
                ),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()
        assert not AdminAccountRow.objects.using("default").filter(username=username).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_rejects_unreadable_blocklist_file(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        missing = tmp_path / "missing-blocklist.txt"
        monkeypatch.setenv("SEXTANS_ADMIN_PASSWORD_BLOCKLIST_FILE", str(missing))
        slug = f"missing-blocklist-{uuid4().hex[:8]}"
        username = f"missing-blocklist-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError, match="SEXTANS_ADMIN_PASSWORD_BLOCKLIST_FILE"):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(tenant_slug=slug, username=username),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()

    @pytest.mark.django_db(databases=["default", "session"])
    def test_create_tenant_admin_requires_password_when_non_interactive(
        self, monkeypatch
    ) -> None:
        monkeypatch.delenv("SEXTANS_ADMIN_PASSWORD", raising=False)
        monkeypatch.setattr(sys, "stdin", NonInteractiveInput())
        slug = f"nopass-{uuid4().hex[:8]}"
        username = f"nopass-admin-{uuid4().hex[:8]}"

        with pytest.raises(CommandError, match="--password-stdin"):
            call_command(
                "create_tenant_admin",
                *self.tenant_admin_args(tenant_slug=slug, username=username, password=None),
            )

        assert not TenantRow.objects.using("default").filter(slug=slug).exists()

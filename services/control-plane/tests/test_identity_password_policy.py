from __future__ import annotations

import pytest
from application.admin_identity.model import AdminAccount
from application.admin_identity.use_case import CreateTenantAdmin
from application.identity.model import InvalidIdentityInput, Tenant
from application.identity.password import PasswordPolicy


class RecordingTenantProvisioningRepository:
    def __init__(self) -> None:
        self.created: list[tuple[Tenant, AdminAccount]] = []

    def find_tenant_by_slug(self, slug: str) -> Tenant | None:
        return None

    def find_by_username(self, username: str) -> AdminAccount | None:
        return None

    def create_tenant_admin(self, tenant: Tenant, admin: AdminAccount) -> None:
        self.created.append((tenant, admin))


class RecordingPasswordHasher:
    def __init__(self) -> None:
        self.hashed_inputs: list[str] = []

    def hash(self, raw_password: str) -> str:
        self.hashed_inputs.append(raw_password)
        return f"encoded-password-{len(self.hashed_inputs)}"

    def verify(self, raw_password: str, encoded: str) -> bool:
        return False


class TestCreateTenantAdminPasswordPolicy:
    def execute(
        self,
        password: str,
        *,
        username: str = "admin-user-001",
        tenant_slug: str = "acme-materials-co",
        tenant_name: str = "艾克米材料",
        policy: PasswordPolicy | None = None,
    ) -> tuple[
        RecordingTenantProvisioningRepository, RecordingPasswordHasher, Tenant, AdminAccount
    ]:
        repository = RecordingTenantProvisioningRepository()
        hasher = RecordingPasswordHasher()
        use_case = CreateTenantAdmin(repository, hasher, policy=policy)
        tenant, admin = use_case.execute(
            tenant_name=tenant_name,
            tenant_slug=tenant_slug,
            username=username,
            password=password,
        )
        return repository, hasher, tenant, admin

    def rejected(
        self,
        password: str,
        *,
        username: str = "admin-user-001",
        tenant_slug: str = "acme-materials-co",
        tenant_name: str = "艾克米材料",
        policy: PasswordPolicy | None = None,
    ) -> str:
        repository = RecordingTenantProvisioningRepository()
        hasher = RecordingPasswordHasher()
        use_case = CreateTenantAdmin(repository, hasher, policy=policy)
        with pytest.raises(InvalidIdentityInput) as failure:
            use_case.execute(
                tenant_name=tenant_name,
                tenant_slug=tenant_slug,
                username=username,
                password=password,
            )
        assert repository.created == []
        assert hasher.hashed_inputs == []
        return str(failure.value)

    def test_valid_passphrase_creates_admin_with_hashed_password(self) -> None:
        password = "Correct Horse Battery Staple 2026"
        repository, hasher, tenant, admin = self.execute(password)

        assert len(repository.created) == 1
        assert repository.created[0] == (tenant, admin)
        assert admin.username == "admin-user-001"
        assert admin.email is None
        assert hasher.hashed_inputs == [password]
        assert admin.password_hash == "encoded-password-1"
        assert admin.password_hash != password

    def test_accepts_minimum_fifteen_code_points_and_unicode(self) -> None:
        for password in ("Fifteen-chars!!", "一二三四五六七八九十甲乙丙丁戊"):
            repository, _, _, _ = self.execute(password)
            assert len(repository.created) == 1

    def test_accepts_sixty_four_character_passphrase(self) -> None:
        password = "A long passphrase with spaces and symbols! " * 2
        password = password[:64]
        repository, _, _, _ = self.execute(password)
        assert len(repository.created) == 1

    @pytest.mark.parametrize("password", ["Short-pass-14!", "一二三四五六七八九十甲乙丙丁"])
    def test_rejects_password_below_fifteen_code_points(self, password: str) -> None:
        message = self.rejected(password)
        assert "15" in message

    @pytest.mark.parametrize(
        "password",
        ["", "               ", "Valid-passphrase\n2026", "Valid\tpassphrase-2026"],
    )
    def test_rejects_blank_whitespace_only_and_control_characters(self, password: str) -> None:
        message = self.rejected(password)
        assert "password" in message

    def test_rejects_password_matching_username_or_tenant_identifiers(self) -> None:
        message = self.rejected("Administrator-001", username="administrator-001")
        assert "username" in message or "tenant" in message
        self.rejected("acme-materials-co", tenant_slug="acme-materials-co")
        self.rejected("Acme Materials Co", tenant_name="Acme Materials Co")
        tenant_term = "艾克米材料材料材料材料材料材料"
        message = self.rejected(tenant_term, tenant_name=tenant_term)
        assert "username" in message or "tenant" in message

    def test_rejects_common_or_breached_password_case_insensitively(self) -> None:
        message = self.rejected("Demon1Q2W3E4R5T")
        assert "common" in message or "breach" in message

    def test_rejects_passwords_above_maximum_length(self) -> None:
        policy = PasswordPolicy(blocked_passwords=())
        message = self.rejected("A1-" + "x" * 1023, policy=policy)
        assert "1024" in message

    def test_policy_accepts_extra_blocked_passwords(self) -> None:
        policy = PasswordPolicy(blocked_passwords={"Custom-Blocked-Password-2026"})
        message = self.rejected("Custom-Blocked-Password-2026", policy=policy)
        assert "common" in message or "breach" in message

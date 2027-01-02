"""Database boundary guard: every MCP service owns its own database and role.

Scans MCP migrations, deploy SQL and connection configuration for cross-schema
views, GRANTs, foreign keys or schema-qualified SQL, and for MCP connection
configuration that points at another service's database.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SHARED_DATABASE = "sextans"
SHARED_SCHEMAS = ("identity", "session", "runtime_checkpoint", "runtime_memory")
SHARED_ROLES = ("control_plane", "agent_runtime")
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")
LEGACY_MCP_ROLES = ("mcp_memory", "mcp_planning_read")
MCP_OWNERSHIP = {
    "compound-library": ("mcp_compound", "sextans_mcp_compound"),
    "molecule-properties": ("mcp_properties", "sextans_mcp_properties"),
    "knowledge": ("mcp_knowledge", "sextans_mcp_knowledge"),
    "formulation-rules": ("mcp_formulation", "sextans_mcp_formulation"),
    "experiment-templates": ("mcp_templates", "sextans_mcp_templates"),
    "numerics": ("mcp_numerics", "sextans_mcp_numerics"),
    "planning": ("mcp_planning", "sextans_mcp_planning"),
}
MCP_SERVICE_ALIASES = {"knowledge-ingest": "knowledge"}
MCP_ROLE_DATABASE = {role: database for role, database in MCP_OWNERSHIP.values()}
MCP_DATABASE_ROLE = {database: role for role, database in MCP_OWNERSHIP.values()}
MCP_ROLES = frozenset(MCP_ROLE_DATABASE) | frozenset(LEGACY_MCP_ROLES)
ALL_MCP_SCHEMAS = MCP_ROLES | frozenset(MCP_DATABASE_ROLE)

FOREIGN_SCHEMA_ALTERNATION = "|".join(
    sorted(
        set(SHARED_SCHEMAS) | set(MCP_ROLES) | set(MCP_DATABASE_ROLE),
        key=len,
        reverse=True,
    )
)
FOREIGN_REFERENCE_PATTERN = re.compile(
    r'(?<![A-Za-z0-9_.])"?(?:' + FOREIGN_SCHEMA_ALTERNATION + r')"?\s*\.\s*"?[A-Za-z_][A-Za-z0-9_]*'
)
SCHEMA_REFERENCE_PATTERN = re.compile(
    r'(?<![A-Za-z0-9_.])"?([A-Za-z_][A-Za-z0-9_]*)"?\s*\.\s*"?[A-Za-z_][A-Za-z0-9_]*'
)
GRANT_STATEMENT_PATTERN = re.compile(r"\b(?P<action>GRANT|REVOKE)\b(?P<body>.*)$", re.IGNORECASE)
GRANT_BODY_PATTERN = re.compile(
    r"\bON\s+(?P<target>.*?)\s+(?P<verb>TO|FROM)\s+(?P<grantees>.*)$", re.IGNORECASE
)
CONNECT_PATTERN = re.compile(r'^\s*\\connect\s+"?([A-Za-z0-9_]+)"?\s*$')
DATABASE_URL_PATTERN = re.compile(r"postgresql(?:\+[a-z0-9]+)?://[^\s'\"`]+", re.IGNORECASE)
COMPOSE_SERVICE_PATTERN = re.compile(r"^  ([A-Za-z0-9][A-Za-z0-9_-]*):\s*$")
SERVICES_HEADER_PATTERN = re.compile(r"^services:\s*$")


@dataclass(frozen=True)
class DatabaseBoundaryViolation:
    path: str
    line: int
    message: str

    def format(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


class CommentStripper:
    """Returns source lines with comments removed while keeping line numbers."""

    def lines(self, path: Path) -> list[tuple[int, str]]:
        marker = "--" if path.suffix.lower() == ".sql" else "#"
        stripped: list[tuple[int, str]] = []
        in_block = False
        for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw
            if in_block:
                end = line.find("*/")
                if end == -1:
                    continue
                line = line[end + 2 :]
                in_block = False
            while "/*" in line:
                start = line.find("/*")
                end = line.find("*/", start + 2)
                if end == -1:
                    line = line[:start]
                    in_block = True
                    break
                line = line[:start] + line[end + 2 :]
            position = line.find(marker)
            if position != -1:
                line = line[:position]
            stripped.append((number, line))
        return stripped


class DatabaseBoundaryScanner:
    """Collects database boundary violations for MCP services under a root."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._stripper = CommentStripper()

    def scan(self) -> list[DatabaseBoundaryViolation]:
        violations: list[DatabaseBoundaryViolation] = []
        self._scan_migrations(violations)
        self._scan_deploy_sql(violations)
        self._scan_compose(violations)
        self._scan_mcp_configuration(violations)
        return violations

    def _relative(self, path: Path) -> str:
        return path.relative_to(self._root).as_posix()

    def _migration_sources(self, service_dir: Path) -> list[Path]:
        migrations = service_dir / "migrations"
        if not migrations.is_dir():
            return []
        return sorted(
            path
            for path in migrations.rglob("*.py")
            if path.is_file() and "__pycache__" not in path.relative_to(migrations).parts
        )

    def _scan_migrations(self, violations: list[DatabaseBoundaryViolation]) -> None:
        mcp_root = self._root / "services" / "mcp"
        if not mcp_root.is_dir():
            return
        for service_dir in sorted(mcp_root.iterdir()):
            if not service_dir.is_dir():
                continue
            sources = self._migration_sources(service_dir)
            if not sources:
                continue
            service = service_dir.name
            ownership = MCP_OWNERSHIP.get(service)
            if ownership is None:
                violations.append(
                    DatabaseBoundaryViolation(
                        path=self._relative(service_dir),
                        line=1,
                        message=(
                            f"MCP service {service!r} has migrations "
                            "without a declared database"
                        ),
                    )
                )
                continue
            role = ownership[0]
            foreign_roles = (MCP_ROLES - {role}) | frozenset(SHARED_ROLES)
            for path in sources:
                for number, line in self._stripper.lines(path):
                    self._scan_migration_line(path, number, line, foreign_roles, violations)

    def _scan_migration_line(
        self,
        path: Path,
        number: int,
        line: str,
        foreign_roles: frozenset[str],
        violations: list[DatabaseBoundaryViolation],
    ) -> None:
        for match in FOREIGN_REFERENCE_PATTERN.finditer(line):
            violations.append(
                DatabaseBoundaryViolation(
                    path=self._relative(path),
                    line=number,
                    message=f"MCP migration references foreign schema in {match.group(0)!r}",
                )
            )
        for statement in line.split(";"):
            grant = GRANT_STATEMENT_PATTERN.search(statement)
            if grant is None:
                continue
            body = GRANT_BODY_PATTERN.search(grant.group("body"))
            if body is None:
                continue
            for grantee in self._grantees(body.group("grantees")):
                if grantee in foreign_roles:
                    violations.append(
                        DatabaseBoundaryViolation(
                            path=self._relative(path),
                            line=number,
                            message=f"MCP migration grants to foreign role {grantee!r}",
                        )
                    )

    def _scan_deploy_sql(self, violations: list[DatabaseBoundaryViolation]) -> None:
        deploy = self._root / "deploy"
        if not deploy.is_dir():
            return
        for path in sorted(deploy.rglob("*.sql")):
            database = SHARED_DATABASE
            for number, line in self._stripper.lines(path):
                connect = CONNECT_PATTERN.match(line)
                if connect is not None:
                    database = connect.group(1)
                    continue
                self._scan_deploy_line(path, number, line, database, violations)

    def _scan_deploy_line(
        self,
        path: Path,
        number: int,
        line: str,
        database: str,
        violations: list[DatabaseBoundaryViolation],
    ) -> None:
        allowed = self._allowed_schemas(database)
        for match in SCHEMA_REFERENCE_PATTERN.finditer(line):
            schema = match.group(1).lower()
            if schema not in allowed:
                violations.append(
                    DatabaseBoundaryViolation(
                        path=self._relative(path),
                        line=number,
                        message=(
                            f"deploy SQL references foreign schema {schema!r} in {database!r} "
                            "database"
                        ),
                    )
                )
        for statement in line.split(";"):
            grant = GRANT_STATEMENT_PATTERN.search(statement)
            if grant is None:
                continue
            body = GRANT_BODY_PATTERN.search(grant.group("body"))
            if body is None:
                continue
            kind, targets = self._parse_grant_target(body.group("target"))
            action = grant.group("action").upper()
            for grantee in self._grantees(body.group("grantees")):
                self._check_deploy_grant(
                    path, number, database, action, kind, targets, grantee, violations
                )

    def _allowed_schemas(self, database: str) -> frozenset[str]:
        base = frozenset({"public"}) | frozenset(SYSTEM_SCHEMAS)
        if database in MCP_DATABASE_ROLE:
            return base
        return base | frozenset(SHARED_SCHEMAS)

    def _parse_grant_target(self, target_text: str) -> tuple[str, list[str]]:
        text = target_text.strip()
        if text.upper().startswith("ALL TABLES IN SCHEMA "):
            remainder = text[len("ALL TABLES IN SCHEMA ") :]
            return "SCHEMA", [remainder.strip().strip('"')]
        parts = text.split(None, 1)
        kinds = {"DATABASE", "SCHEMA", "TABLE", "FUNCTION", "SEQUENCE", "TYPE"}
        if len(parts) == 2 and parts[0].upper() in kinds:
            kind = parts[0].upper()
            remainder = parts[1]
        else:
            kind = "OBJECT"
            remainder = text
        names = [item.strip().strip('"') for item in remainder.split(",") if item.strip()]
        return kind, names

    def _schema_of(self, name: str) -> str:
        cleaned = name.split("(", 1)[0].strip().strip('"')
        if "." in cleaned:
            return cleaned.split(".", 1)[0].strip('"')
        return "public"

    def _grantees(self, grantee_text: str) -> list[str]:
        roles: list[str] = []
        for item in grantee_text.strip().rstrip(";").split(","):
            token = item.strip().replace('"', "").replace("'", "")
            if token.startswith(":"):
                token = token[1:]
            words = token.split()
            if not words:
                continue
            token = words[0]
            if token.lower() == "public":
                token = "public"
            elif token.endswith("_user"):
                token = token[: -len("_user")]
            roles.append(token)
        return roles

    def _check_deploy_grant(
        self,
        path: Path,
        number: int,
        database: str,
        action: str,
        kind: str,
        targets: list[str],
        grantee: str,
        violations: list[DatabaseBoundaryViolation],
    ) -> None:
        def add(message: str) -> None:
            violations.append(
                DatabaseBoundaryViolation(path=self._relative(path), line=number, message=message)
            )

        if grantee in LEGACY_MCP_ROLES:
            add(f"retired MCP role {grantee!r} must not appear in deploy SQL")
            return
        if kind == "DATABASE":
            for target in targets:
                name = target.strip('"')
                if grantee in MCP_ROLE_DATABASE:
                    expected = MCP_ROLE_DATABASE[grantee]
                    if name != expected:
                        add(
                            f"MCP role {grantee!r} may only be granted on its own database "
                            f"{expected!r}, found {name!r}"
                        )
                elif name in MCP_DATABASE_ROLE:
                    owner = MCP_DATABASE_ROLE[name]
                    if grantee == "public":
                        if action == "GRANT":
                            add(f"MCP database {name!r} must not grant privileges to PUBLIC")
                    elif grantee != owner:
                        add(
                            f"database {name!r} is owned by {owner!r}; foreign role "
                            f"{grantee!r} must not receive privileges"
                        )
            return
        owner = MCP_DATABASE_ROLE.get(database)
        for target in targets:
            schema = target if kind == "SCHEMA" else self._schema_of(target)
            schema = schema.strip('"')
            if grantee in MCP_ROLE_DATABASE:
                own = MCP_ROLE_DATABASE[grantee]
                if database != own:
                    add(
                        f"MCP role {grantee!r} must not receive privileges in {database!r} database"
                    )
                elif schema != "public":
                    add(f"MCP role {grantee!r} granted on foreign schema {schema!r}")
            elif grantee == "public":
                if owner is not None and action == "GRANT":
                    add(f"MCP database {database!r} must not grant privileges to PUBLIC")
            elif owner is not None:
                add(f"role {grantee!r} is not the owner of MCP database {database!r}")
            elif schema in ALL_MCP_SCHEMAS:
                add(f"shared database {database!r} must not reference MCP schema {schema!r}")

    def _scan_compose(self, violations: list[DatabaseBoundaryViolation]) -> None:
        compose_files: list[Path] = []
        root_compose = self._root / "docker-compose.yml"
        if root_compose.is_file():
            compose_files.append(root_compose)
        deploy = self._root / "deploy"
        if deploy.is_dir():
            for pattern in ("*.yml", "*.yaml"):
                for path in sorted(deploy.rglob(pattern)):
                    if "tests" not in path.parts:
                        compose_files.append(path)
        for path in compose_files:
            self._scan_compose_file(path, violations)

    def _scan_compose_file(
        self, path: Path, violations: list[DatabaseBoundaryViolation]
    ) -> None:
        in_services = False
        service: str | None = None
        for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw.split("#", 1)[0]
            if SERVICES_HEADER_PATTERN.match(line):
                in_services = True
                service = None
                continue
            if in_services and line and not line.startswith(" "):
                in_services = False
                service = None
            if in_services:
                service_match = COMPOSE_SERVICE_PATTERN.match(line)
                if service_match is not None:
                    service = service_match.group(1)
                    continue
            if "DATABASE_URL" not in line:
                continue
            for url_match in DATABASE_URL_PATTERN.finditer(line):
                self._scan_database_url(path, number, url_match.group(0), service, violations)

    def _scan_mcp_configuration(self, violations: list[DatabaseBoundaryViolation]) -> None:
        mcp_root = self._root / "services" / "mcp"
        if mcp_root.is_dir():
            for service_dir in sorted(mcp_root.iterdir()):
                for path in sorted(service_dir.glob("src/*/config.py")):
                    for number, raw in enumerate(
                        path.read_text(encoding="utf-8").splitlines(), start=1
                    ):
                        for url_match in DATABASE_URL_PATTERN.finditer(raw):
                            self._scan_database_url(
                                path, number, url_match.group(0), service_dir.name, violations
                            )
        extra_files: list[Path] = []
        env_example = self._root / ".env.example"
        if env_example.is_file():
            extra_files.append(env_example)
        deploy = self._root / "deploy"
        if deploy.is_dir():
            extra_files.extend(sorted(deploy.rglob("*.sh")))
        for path in extra_files:
            for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                for url_match in DATABASE_URL_PATTERN.finditer(raw):
                    self._scan_database_url(path, number, url_match.group(0), None, violations)

    def _parse_database_url(self, url: str) -> tuple[str, str]:
        rest = url.split("://", 1)[1]
        host_path = rest.rsplit("@", 1)[-1]
        database = host_path.split("/", 1)[1].split("?", 1)[0] if "/" in host_path else ""
        userinfo = rest.rsplit("@", 1)[0] if "@" in rest else ""
        if userinfo.startswith("${"):
            end = userinfo.find("}")
            role_source = userinfo[: end + 1] if end != -1 else userinfo
        else:
            role_source = userinfo.split(":", 1)[0]
        role = role_source
        if role.startswith("${") and role.endswith("}"):
            inner = role[2:-1]
            if ":-" in inner:
                role = inner.split(":-", 1)[1]
            else:
                role = inner.removesuffix("_DB_USER").lower()
        return role, database

    def _scan_database_url(
        self,
        path: Path,
        number: int,
        url: str,
        service: str | None,
        violations: list[DatabaseBoundaryViolation],
    ) -> None:
        def add(message: str) -> None:
            violations.append(
                DatabaseBoundaryViolation(path=self._relative(path), line=number, message=message)
            )

        role, database = self._parse_database_url(url)
        if role in LEGACY_MCP_ROLES:
            add(f"retired MCP role {role!r} must not appear in connection configuration")
        elif role in MCP_ROLE_DATABASE:
            expected = MCP_ROLE_DATABASE[role]
            if database != expected:
                add(
                    f"MCP role {role!r} must connect to its own database {expected!r}, "
                    f"found {database!r}"
                )
        if database in MCP_DATABASE_ROLE and role != MCP_DATABASE_ROLE[database]:
            add(
                f"database {database!r} is owned by {MCP_DATABASE_ROLE[database]!r}; "
                f"found connection role {role!r}"
            )
        ownership_key = MCP_SERVICE_ALIASES.get(service or "", service)
        if ownership_key in MCP_OWNERSHIP:
            expected_role, expected_database = MCP_OWNERSHIP[ownership_key]
            if (role, database) != (expected_role, expected_database):
                add(
                    f"MCP service {ownership_key!r} must connect to its own database "
                    f"{expected_database!r} as {expected_role!r}, found {role!r}@{database!r}"
                )


class FixtureRepository:
    """Writes a minimal repository tree with one clean MCP database topology."""

    CLEAN_FILES = {
        "services/mcp/planning/migrations/versions/0001_clean.py": (
            '"""Clean planning migration."""\n\n'
            "from alembic import op\n\n\n"
            "class CleanPlanningRevision:\n"
            "    def upgrade(self) -> None:\n"
            '        op.execute("CREATE TABLE IF NOT EXISTS report_submission '
            '(id uuid PRIMARY KEY)")\n\n\n'
            "clean_planning_revision = CleanPlanningRevision()\n"
            "upgrade = clean_planning_revision.upgrade\n"
        ),
        "services/mcp/compound-library/migrations/versions/0001_clean.py": (
            '"""Clean compound migration."""\n\n'
            "from alembic import op\n\n\n"
            "class CleanCompoundRevision:\n"
            "    def upgrade(self) -> None:\n"
            '        op.execute("CREATE TABLE IF NOT EXISTS compound (id uuid PRIMARY KEY)")\n\n\n'
            "clean_compound_revision = CleanCompoundRevision()\n"
            "upgrade = clean_compound_revision.upgrade\n"
        ),
        "deploy/compose/initdb/01-schemas.sql": (
            "-- Shared database setup.\n"
            "\\connect sextans\n"
            "CREATE SCHEMA identity AUTHORIZATION control_plane;\n"
            "CREATE SCHEMA session AUTHORIZATION control_plane;\n"
            "GRANT USAGE ON SCHEMA session TO agent_runtime;\n"
            "GRANT SELECT ON session.session TO agent_runtime;\n"
        ),
        "deploy/compose/initdb/04-mcp-databases.sql": (
            "\\connect sextans\n"
            'GRANT CONNECT ON DATABASE sextans TO :"control_plane_user", :"agent_runtime_user";\n'
            "REVOKE ALL ON DATABASE sextans_mcp_planning FROM PUBLIC;\n"
            'GRANT CONNECT ON DATABASE sextans_mcp_planning TO :"mcp_planning_user";\n'
            "\\connect sextans_mcp_planning\n"
            "CREATE TABLE public.report_cache (id uuid PRIMARY KEY);\n"
        ),
        "docker-compose.yml": (
            "services:\n"
            "  planning:\n"
            "    environment:\n"
            "      DATABASE_URL: postgresql://${MCP_PLANNING_DB_USER:-mcp_planning}:"
            "${MCP_PLANNING_DB_PASSWORD:-mcp_planning}@postgres:5432/sextans_mcp_planning\n"
            "  agent-runtime:\n"
            "    environment:\n"
            "      DATABASE_URL: postgresql://${AGENT_RUNTIME_DB_USER:-agent_runtime}:"
            "${AGENT_RUNTIME_DB_PASSWORD:-agent_runtime}@postgres:5432/sextans\n"
        ),
        "services/mcp/planning/src/planning/config.py": (
            'DEFAULT_DATABASE_URL = "postgresql://mcp_planning:mcp_planning@localhost:5432/'
            'sextans_mcp_planning"\n'
        ),
    }

    def __init__(self, root: Path) -> None:
        self.root = root

    def populate(self) -> None:
        for relative, content in self.CLEAN_FILES.items():
            self.write(relative, content)

    def write(self, relative: str, content: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def append(self, relative: str, content: str) -> None:
        path = self.root / relative
        current = path.read_text(encoding="utf-8")
        path.write_text(current + content, encoding="utf-8")


class DatabaseBoundaryGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repository = FixtureRepository(self.root)
        self.repository.populate()
        self.scanner = DatabaseBoundaryScanner(self.root)

    def messages(self) -> list[str]:
        return [violation.format() for violation in self.scanner.scan()]

    def test_clean_fixture_has_no_violations(self) -> None:
        self.assertEqual([], self.messages())

    def test_cross_schema_migration_constructs_fail_with_path(self) -> None:
        relative = "services/mcp/planning/migrations/versions/0001_clean.py"
        cases = {
            "cross-schema grant": 'SQL = "GRANT SELECT ON session.tool_call TO mcp_planning"\n',
            "cross-schema view": (
                'SQL = "CREATE VIEW canonical AS SELECT * FROM session.raw_archive_record"\n'
            ),
            "cross-schema foreign key": (
                'SQL = "ALTER TABLE report_submission ADD COLUMN record_id uuid '
                'REFERENCES session.source_record (id)"\n'
            ),
            "schema-qualified read": 'SQL = "SELECT count(*) FROM identity.user"\n',
        }
        for name, addition in cases.items():
            with self.subTest(case=name):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                repository = FixtureRepository(root)
                repository.populate()
                repository.append(relative, "\n" + addition)
                messages = [
                    violation.format() for violation in DatabaseBoundaryScanner(root).scan()
                ]
                self.assertTrue(
                    any(message.startswith(f"{relative}:") for message in messages), messages
                )

    def test_cross_schema_deploy_sql_fails_with_path(self) -> None:
        relative = "deploy/compose/initdb/04-mcp-databases.sql"
        cases = {
            "shared schema grant to mcp role": (
                '\n\\connect sextans\nGRANT USAGE ON SCHEMA session TO :"mcp_planning_user";\n'
            ),
            "mcp database reads shared schema": (
                "\n\\connect sextans_mcp_planning\n"
                'GRANT SELECT ON session.tool_call TO :"mcp_planning_user";\n'
            ),
            "mcp database cross-schema view": (
                "\n\\connect sextans_mcp_planning\n"
                "CREATE VIEW public.canonical AS SELECT * FROM session.raw_archive_record;\n"
            ),
            "mcp database cross-schema foreign key": (
                "\n\\connect sextans_mcp_planning\n"
                "CREATE TABLE cache (id uuid REFERENCES session.session (id));\n"
            ),
            "foreign role in mcp database": (
                "\n\\connect sextans_mcp_planning\n"
                "GRANT SELECT ON public.report_cache TO agent_runtime;\n"
            ),
            "mcp schema in shared database": (
                "\n\\connect sextans\nGRANT USAGE ON SCHEMA mcp_planning TO agent_runtime;\n"
            ),
        }
        for name, addition in cases.items():
            with self.subTest(case=name):
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                repository = FixtureRepository(root)
                repository.populate()
                repository.append(relative, addition)
                messages = [
                    violation.format() for violation in DatabaseBoundaryScanner(root).scan()
                ]
                self.assertTrue(
                    any(message.startswith(f"{relative}:") for message in messages), messages
                )

    def test_connection_config_pointing_at_foreign_database_fails_with_path(self) -> None:
        compose_relative = "docker-compose.yml"
        config_relative = "services/mcp/planning/src/planning/config.py"
        compose_path = self.root / compose_relative
        config_path = self.root / config_relative
        clean_compose = compose_path.read_text(encoding="utf-8")
        clean_config = config_path.read_text(encoding="utf-8")
        cases = {
            "compose points planning at shared database": (
                compose_relative,
                compose_path,
                clean_compose.replace("sextans_mcp_planning", "sextans"),
            ),
            "compose points planning at another mcp database": (
                compose_relative,
                compose_path,
                clean_compose.replace("sextans_mcp_planning", "sextans_mcp_numerics"),
            ),
            "compose uses another mcp role for planning": (
                compose_relative,
                compose_path,
                clean_compose.replace(":-mcp_planning}", ":-mcp_numerics}"),
            ),
            "config default points planning at shared database": (
                config_relative,
                config_path,
                clean_config.replace("sextans_mcp_planning", "sextans"),
            ),
        }
        try:
            for name, (relative, path, content) in cases.items():
                with self.subTest(case=name):
                    path.write_text(content, encoding="utf-8")
                    messages = self.messages()
                    self.assertTrue(
                        any(message.startswith(f"{relative}:") for message in messages), messages
                    )
                    path.write_text(
                        clean_compose if relative == compose_relative else clean_config,
                        encoding="utf-8",
                    )
        finally:
            compose_path.write_text(clean_compose, encoding="utf-8")
            config_path.write_text(clean_config, encoding="utf-8")

    def test_mcp_service_without_declared_database_is_reported(self) -> None:
        self.repository.write(
            "services/mcp/mystery/migrations/versions/0001_mystery.py",
            "revision = '0001_mystery'\n",
        )
        messages = self.messages()
        self.assertTrue(any("mystery" in message for message in messages), messages)

    def test_ignored_artifacts_under_migrations_do_not_report_violations(self) -> None:
        cases = {
            "pycache leftover in undeclared service": (
                "services/mcp/memory/migrations/versions/__pycache__/0001_memory.pyc",
                b"\x00\x00\x00\x00",
            ),
            "compiled bytecode beside sources in undeclared service": (
                "services/mcp/retired/migrations/versions/0001_retired.pyc",
                b"\x00\x00\x00\x00",
            ),
            "python file inside pycache in declared service": (
                "services/mcp/planning/migrations/versions/__pycache__/0002_cached.py",
                b'SQL = "SELECT count(*) FROM identity.user"\n',
            ),
            "empty migrations directory": (
                "services/mcp/unconfigured/migrations/versions/.gitkeep",
                b"",
            ),
        }
        for name, (relative, payload) in cases.items():
            with self.subTest(case=name):
                path = self.root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
        self.assertEqual([], self.messages())

    def test_repository_has_no_database_boundary_violations(self) -> None:
        messages = [violation.format() for violation in DatabaseBoundaryScanner(ROOT).scan()]
        self.assertEqual([], messages)


if __name__ == "__main__":
    unittest.main()

# Each MCP service owns its PostgreSQL database and login role

---
status: accepted
extends: ADR-0002, ADR-0007
supersedes: ADR-0001 only for the single shared database with one schema per MCP service, ADR-0017 only for the `mcp_planning_read` role and its `session.tool_call` grant
related: ADR-0021, ADR-0023
---

ADR-0001 put every service in one PostgreSQL database with one schema per owning service and
allowed cross-schema GRANTs to bridge reads. In practice the MCP servers accumulated views and
grants into `session` / `identity`, the memory server kept the cross-schema view
`raw_archive_canonical_scoped`, the planning server read `session.tool_call` through a
`mcp_planning_read` group role, and the control plane and agent runtime read `mcp_memory.*`.
That breaks the ADR-0002 rule that cross-service reads go through APIs or MCP tools only and
prevents each MCP service from owning its data and migrating independently. The product has not
launched, so databases are rebuilt instead of migrated.

## Decision

- **One database and one login role per database-owning MCP service.** On the same PostgreSQL
  instance, `knowledge`, `compound-library`, `molecule-properties`, `formulation-rules`,
  `experiment-templates`, `numerics` and `planning` each own `sextans_mcp_<name>`, owned by the
  login role `mcp_<name>`; their Alembic migrations run as the owner role and create tables in
  that database's `public` schema. `mcp_numerics` and `mcp_planning` remain `NOINHERIT`.
- **The shared `sextans` database is reserved for the control plane and the agent runtime.**
  `control_plane` owns `identity` / `session`; `agent_runtime` owns `runtime_checkpoint` /
  `runtime_memory`. The two still share `sextans` with schema isolation; splitting them is out
  of scope. No MCP schema, table, view or grant exists in `sextans`.
- **No cross-service schema objects.** Cross-schema views, foreign keys, schema-qualified SQL
  and GRANTs between service boundaries are removed: `mcp_planning_read` and its
  `session.tool_call` grant (ADR-0017 / ADR-0023), the removed memory MCP schema and role, its
  `raw_archive_canonical_scoped` view and every `mcp_memory` grant (ADR-0021). The planning
  service no longer reads `session.tool_call`; the control plane and runtime no longer read
  `mcp_memory.*`.
- **Runtime least privilege inside `sextans`.** `agent_runtime` keeps only grants with real
  readers: `SELECT` on `session.session` (research-task ownership checks), `SELECT, INSERT` on
  `session.raw_archive_record` and `session.raw_archive_search_entry`, `EXECUTE` on
  `session.complete_raw_archive_record(uuid)`, and `USAGE` on schema `session` with no
  update/delete/truncate/trigger rights. The `session.tool_call` and `session.artifact` SELECT
  grants are dropped: after the numerical evidence gate removal (ADR-0023) no runtime code
  reads those tables.
- **Connections and provisioning point only at the owning database.** `docker-compose.yml`
  builds each MCP service's `DATABASE_URL` against its own `sextans_mcp_*` database with its
  own role, and each service's configuration falls back to that same database.
  `deploy/compose/initdb/01-schemas.sql`, `03-existing-database-provisioning.sql` and
  `04-mcp-databases.sql` provision roles and databases idempotently; each MCP database revokes
  `PUBLIC` and grants `CONNECT` only to its owner role, and `sextans` revokes `PUBLIC` and
  grants `CONNECT` only to `control_plane` / `agent_runtime`. `vector` is created only in
  `sextans_mcp_knowledge`, `pg_trgm` in `sextans`. Install, upgrade and restore replay `03` /
  `04` before each MCP's `alembic upgrade head`, then re-apply
  `02-runtime-least-privilege.sql`.
- **Cross-service access stays API/tool-only.** Internal HTTP APIs with internal JWTs and MCP
  tools are the only cross-service reads; MCP servers never call each other (ADR-0007
  unchanged).
- **Architecture guard.** `tests/test_database_boundary_guard.py` (run by `make test-agent`)
  scans every MCP service's migrations, deploy SQL and compose/connection configuration for
  cross-schema views, GRANTs, foreign keys or schema-qualified references and for MCP
  connection configuration pointing at a non-owned database, failing with the offending path
  and line. `deploy/offline/tests/test_mcp_owned_databases.py` verifies the same topology
  behaviorally on a fresh cluster (ownership, connectivity, least privilege, owner-run
  migrations).

## Considered Options

- **Keep one schema per MCP service in the shared `sextans` database (ADR-0001):** rejected;
  schema separation did not prevent cross-schema grants/views, and every cross-service read had
  to be policed one GRANT at a time.
- **One PostgreSQL instance per MCP service:** rejected for now as an operations burden;
  separate databases on the same instance give ownership and migration independence while
  allowing a later split onto separate instances without changing service boundaries.
- **PostgreSQL row-level security or per-service views for cross reads:** rejected;
  cross-service reads go through APIs or MCP tools only.
- **Keep `mcp_planning_read` for run-log verification:** rejected; the numerical evidence gate
  was removed entirely (ADR-0023), so no reader remains.

## Consequences

- Backup/PITR and restore must cover the shared `sextans` database and the seven MCP databases;
  `install.sh` / `upgrade.sh` / `restore.sh` run each MCP's migrations with its own owner role.
- A new database-owning MCP service must add its ownership to initdb provisioning, compose
  connection configuration and the guard's ownership table; the guard fails otherwise.
- The control plane and agent runtime still share `sextans`; their schema-level grants inside
  that database are out of scope for this boundary.
- ADR-0001 remains the decision that PostgreSQL is the single primary database engine; only
  its shared-database/one-schema-per-MCP-service part is superseded.

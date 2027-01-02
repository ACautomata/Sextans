# Domain tools as MCP microservices with deterministic computation

> **数据库说明（2027-01-02，ADR-0020）**：MCP 服务之间不互相调用、每个服务通过内部 JWT 的
> Streamable HTTP 暴露工具这两点不变；每个有数据库的 MCP 服务各自拥有独立 database 与 login
> role（`sextans_mcp_*` / `mcp_*`），不再共享库或跨 schema 读取其他服务的表。

All domain tools are exposed as five MCP server microservices (`knowledge`, `compound-library`, `molecule-properties`, `formulation-rules`, `experiment-templates`) over MCP Streamable HTTP with internal JWTs, built on FastMCP. Each server exposes one to three coarse task-oriented tools and returns structured JSON plus a human-readable summary; numerical calculation, rule validation and retrieval are always deterministic tools, and the LLM only understands intent, orchestrates tools, explains results and writes documents. Servers never call each other — composition is the agent's job — and the first version is read-only. Tool schemas, the `ArtifactCard` envelope, the error-code enum and the SSE event envelope live in a shared contracts package with `schema_version`.

## Considered Options

- In-process tools inside the runtime: rejected because it couples domain data, heavy dependencies (e.g. RDKit, document parsing) and ingestion workers to the runtime, and prevents customers from swapping a data source behind a stable interface.
- One monolithic tool service: rejected because the servers have independent dependencies, scaling profiles and data ownership (the knowledge server also runs an ingest worker).
- Letting the LLM compute properties or validate rules: rejected because chemistry results must be reproducible and auditable.

## Consequences

- Customer systems (LIMS/ELN, compound databases) integrate by replacing a server's internal data-source adapter; the MCP interface does not change.
- `molecule-properties` is stateless and horizontally scalable; stateful servers run a single replica in the first version.
- Knowledge retrieval is three-step (`list_corpora` → `search_knowledge` → `fetch_passage`) and returns evidence cards; when recall is unreliable the knowledge server falls back internally to agentic search, invisible to the agent.

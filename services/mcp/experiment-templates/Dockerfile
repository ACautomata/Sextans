FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9.15 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY packages ./packages
COPY services/mcp/experiment-templates ./services/mcp/experiment-templates
COPY services/control-plane/pyproject.toml ./services/control-plane/pyproject.toml
COPY services/agent-runtime/pyproject.toml ./services/agent-runtime/pyproject.toml
COPY services/mcp/compound-library/pyproject.toml ./services/mcp/compound-library/pyproject.toml
COPY services/mcp/molecule-properties/pyproject.toml ./services/mcp/molecule-properties/pyproject.toml
COPY services/mcp/knowledge/pyproject.toml ./services/mcp/knowledge/pyproject.toml
COPY services/mcp/formulation-rules/pyproject.toml ./services/mcp/formulation-rules/pyproject.toml
COPY packages/contracts/pyproject.toml ./packages/contracts/pyproject.toml
COPY packages/common/pyproject.toml ./packages/common/pyproject.toml
COPY packages/llm-provider/pyproject.toml ./packages/llm-provider/pyproject.toml
COPY packages/evals/pyproject.toml ./packages/evals/pyproject.toml
COPY services/mcp/memory/pyproject.toml ./services/mcp/memory/pyproject.toml
COPY services/mcp/collaboration/pyproject.toml ./services/mcp/collaboration/pyproject.toml
COPY services/mcp/numerics/pyproject.toml ./services/mcp/numerics/pyproject.toml
COPY services/mcp/planning/pyproject.toml ./services/mcp/planning/pyproject.toml
COPY deploy/compose/entrypoint-experiment-templates.sh /usr/local/bin/entrypoint-experiment-templates.sh

RUN uv sync --frozen --no-dev --package sextans-mcp-experiment-templates \
    && chmod +x /usr/local/bin/entrypoint-experiment-templates.sh \
    && useradd --create-home --uid 10001 app \
    && chown -R app:app /app

USER app

ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app/services/mcp/experiment-templates

EXPOSE 8006
ENTRYPOINT ["/usr/local/bin/entrypoint-experiment-templates.sh"]
CMD ["uvicorn", "templates.main:app", "--host", "0.0.0.0", "--port", "8006"]

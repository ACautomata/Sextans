# sextans-llm-provider

Shared LLM provider abstraction for `agent-runtime` and the knowledge MCP (agentic search + embeddings).

## Why a separate workspace package

`packages/common` is deliberately thin (internal JWT, UUIDv7, event-stream key convention, log redaction).
The provider layer is cross-cutting infrastructure shared by two deployables, owns its own `httpx`
dependency, and must stay free of LangChain and vendor SDKs, so it lives in its own workspace package
`packages/llm-provider` (`sextans.llm.provider`). `agent-runtime` adapts it to LangChain with
`runtime.app.llm.LangChainChatModel`; the knowledge MCP can call `LLMProvider.chat_model(...)` and
`LLMProvider.embedding_model()` directly.

## Interface

- `ChatProvider` / `EmbeddingProvider` protocols: the seam every implementation satisfies.
- `OpenAICompatibleChatProvider` / `OpenAICompatibleEmbeddingProvider`: plain HTTP (`httpx`) against
  OpenAI-compatible endpoints (`/v1/chat/completions`, `/v1/embeddings`, `/v1/models`). No vendor SDK.
- `ScriptedChatProvider` / `ScriptedEmbeddingProvider`: deterministic fakes implementing the same
  protocols, used by the walking skeleton and tests.
- `LLMProvider`: resolves a `ModelPurpose` to a bound `ChatModel` / `EmbeddingModel`, runs startup
  connectivity validation (`validate_startup`) and readiness checks (`check_connectivity`).

## Configuration

Environment variables (highest precedence) and an optional JSON file pointed to by `LLM_CONFIG_FILE`
(environment overrides file values):

| Purpose | Model env | Endpoint env |
| --- | --- | --- |
| agent main model | `AGENT_MAIN_MODEL` (falls back to `MODEL_NAME`) | `AGENT_MAIN_BASE_URL` (falls back to `VLLM_BASE_URL`) |
| auto-review classifier | `AUTO_REVIEW_MODEL` (falls back to `MODEL_NAME`) | `AUTO_REVIEW_BASE_URL` (falls back to `VLLM_BASE_URL`) |
| knowledge agentic search | `KNOWLEDGE_SEARCH_MODEL` (falls back to `MODEL_NAME`) | `KNOWLEDGE_SEARCH_BASE_URL` (falls back to `VLLM_BASE_URL`) |
| embedding | `EMBEDDING_MODEL` (default `bge-m3`) | `EMBEDDING_BASE_URL` (falls back to `VLLM_BASE_URL`) |

Shared settings: `LLM_PROVIDER` (`openai_compatible` or `scripted`), `VLLM_BASE_URL`
(default `http://localhost:8000/v1`), `MODEL_NAME` (default `Qwen/Qwen2.5-72B-Instruct`), `API_KEY`
(optional, per-purpose `<PURPOSE>_API_KEY` overrides), `LLM_TIMEOUT_SECONDS`
(per HTTP request, default 60s), `LLM_CONNECTIVITY_TIMEOUT_SECONDS`,
`LLM_MAX_OUTPUT_TOKENS` (output reservation sent as `max_tokens` in every chat
completion request, default 8000; config file field `max_output_tokens`),
`FAKE_LLM_DELAY_SECONDS`. The whole-run time budget is a separate agent-runtime
setting (`RUN_TIMEOUT_SECONDS`, default 300s) and is not configured here.

When `LLM_PROVIDER` is unset, dev defaults (`ALLOW_DEV_DEFAULTS=true`) select `scripted` so the walking
skeleton runs without a model server; otherwise the default is `openai_compatible` pointing at the
internal vLLM endpoint. Base URLs without a `/v1` suffix are normalized to include it, so embeddings
always hit `/v1/embeddings`.

Example `LLM_CONFIG_FILE`:

```json
{
  "provider": "openai_compatible",
  "base_url": "http://vllm:8000/v1",
  "api_key": null,
  "models": {
    "agent_main": {"model": "Qwen/Qwen2.5-72B-Instruct"},
    "auto_review": {"model": "Qwen/Qwen2.5-7B-Instruct"},
    "knowledge_search": {"model": "Qwen/Qwen2.5-32B-Instruct"},
    "embedding": {"model": "bge-m3", "base_url": "http://tei:80/v1"}
  }
}
```

## Startup validation

`LLMProvider.validate_startup()` probes every configured purpose (chat purposes via `GET /v1/models`
including a check that the configured model is served; embedding via a real `POST /v1/embeddings`
probe). Failures raise `ProviderStartupError` listing each purpose, model, base URL and cause.
`agent-runtime` calls this during lifespan startup and reports `llm` / `embedding` in `/readyz`.

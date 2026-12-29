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
- `OpenAIResponsesChatProvider`: OpenAI Responses API (`/v1/responses`, `/v1/models`) with the same
  provider protocol (streaming text, tool calls, usage and error mapping).
- `AnthropicChatProvider`: Anthropic Messages API (`/v1/messages`, `/v1/models`) with `x-api-key` and
  `anthropic-version` headers, streaming text, tool calls, usage and error mapping.
- `ScriptedChatProvider` / `ScriptedEmbeddingProvider`: deterministic fakes implementing the same
  protocols, used by the walking skeleton and tests.
- `LLMProvider`: resolves a `ModelPurpose` to a bound `ChatModel` / `EmbeddingModel`, routing each
  purpose to the protocol configured for it, runs startup connectivity validation
  (`validate_startup`) and readiness checks (`check_connectivity`).

Shared protocol support lives in `sse.py` (SSE frame iteration and JSON event decoding), `tool_calls.py` (tool-call fragment accumulation and argument conversion), `completion.py` (observed non-streaming completion flow and stream filtering), `headers.py` (bearer and Anthropic auth headers), `usage.py` (token usage fields), and `connectivity.py` (model listing probe). `OpenAICompatibleHttpClient` remains a public compatibility alias for `ModelHttpClient`.

All network protocols share `ModelHttpClient`: per-request timeouts (`LLM_TIMEOUT_SECONDS`, overridable
per purpose with `<PURPOSE>_TIMEOUT_SECONDS`), network/timeout/HTTP >= 400 failures map to
`ProviderUnavailableError`, and malformed JSON/SSE payloads map to `ProviderResponseError`. Streaming
normalizes text deltas, assembled tool calls, token usage and finish reasons (`stop`, `tool_calls`,
`length`) to the same `ChatChunk` contract.

## Configuration

Environment variables (highest precedence) and an optional JSON file pointed to by `LLM_CONFIG_FILE`
(environment overrides file values):

### Protocols

`LLM_PROVIDER` selects the default protocol for every model purpose:

| `LLM_PROVIDER` | Protocol | Global base URL env (default) | Global API key env | Global model env (default) | Auth header |
| --- | --- | --- | --- | --- | --- |
| `openai_compatible` | OpenAI chat completions (`/v1/chat/completions`) | `VLLM_BASE_URL` (`http://localhost:8000/v1`) | `API_KEY` | `MODEL_NAME` (`Qwen/Qwen2.5-72B-Instruct`) | `Authorization: Bearer` when key set |
| `openai_responses` (alias `responses`) | OpenAI Responses (`/v1/responses`) | `OPENAI_BASE_URL` (`https://api.openai.com/v1`) | `OPENAI_API_KEY` | `OPENAI_MODEL` (`gpt-5`) | `Authorization: Bearer` when key set |
| `anthropic` | Anthropic Messages (`/v1/messages`) | `ANTHROPIC_BASE_URL` (`https://api.anthropic.com`) | `ANTHROPIC_API_KEY` | `ANTHROPIC_MODEL` (`claude-sonnet-4-5`) | `x-api-key` + `anthropic-version: 2023-06-01` |
| `scripted` | Deterministic fake | — | — | — | — |

When `LLM_PROVIDER` is unset, dev defaults (`ALLOW_DEV_DEFAULTS=true`) select `scripted`; otherwise the
default is `openai_compatible` pointing at the internal vLLM endpoint. Base URLs without a `/v1`
suffix are normalized to include it, so every protocol always hits `/v1/...`.

Protocol-specific global env names only apply to endpoints using that protocol (a `VLLM_BASE_URL` does
not leak into an `anthropic` endpoint, and an `ANTHROPIC_API_KEY` does not leak into an
`openai_compatible` embedding endpoint).

### Per-purpose overrides

Every purpose accepts `provider`, `base_url`, `api_key` and `model` independently, either through
environment variables or `models.<purpose>` in `LLM_CONFIG_FILE`:

| Purpose | Provider | Base URL | API key | Model (default) |
| --- | --- | --- | --- | --- |
| agent main model | `AGENT_MAIN_PROVIDER` | `AGENT_MAIN_BASE_URL` | `AGENT_MAIN_API_KEY` | `AGENT_MAIN_MODEL` (protocol model) |
| auto-review classifier | `AUTO_REVIEW_PROVIDER` | `AUTO_REVIEW_BASE_URL` | `AUTO_REVIEW_API_KEY` | `AUTO_REVIEW_MODEL` (protocol model) |
| presentation classifier | `PRESENTATION_REVIEW_PROVIDER` | `PRESENTATION_REVIEW_BASE_URL` | `PRESENTATION_REVIEW_API_KEY` | `PRESENTATION_REVIEW_MODEL` (protocol model) |
| knowledge agentic search | `KNOWLEDGE_SEARCH_PROVIDER` | `KNOWLEDGE_SEARCH_BASE_URL` | `KNOWLEDGE_SEARCH_API_KEY` | `KNOWLEDGE_SEARCH_MODEL` (protocol model) |
| embedding | `EMBEDDING_PROVIDER` | `EMBEDDING_BASE_URL` | `EMBEDDING_API_KEY` | `EMBEDDING_MODEL` (`bge-m3`) |

Precedence for each purpose: `<PURPOSE>_*` environment variable, then the `models.<purpose>` entry in
the JSON file, then the protocol-level global environment variable, then the protocol default. Top-level
`base_url`, `api_key` and `model` in the JSON file belong to the resolved global `provider` (they apply
only to purposes using that same protocol). Embeddings always use the OpenAI-compatible
`/v1/embeddings` protocol; when the global protocol is `openai_responses` or `anthropic`, the embedding
purpose defaults to `openai_compatible` unless `EMBEDDING_PROVIDER` selects `scripted`. Explicitly
setting another protocol for embedding raises a configuration error.

Shared settings: `LLM_PROVIDER`, `LLM_TIMEOUT_SECONDS` (per HTTP request, default 60s),
`LLM_CONNECTIVITY_TIMEOUT_SECONDS` (default 5s), `LLM_MAX_OUTPUT_TOKENS` (output reservation
sent as `max_tokens` in OpenAI-compatible chat completion requests, default 8000; config file
field `max_output_tokens`), `FAKE_LLM_DELAY_SECONDS`. The whole-run time budget
is a separate agent-runtime setting (`RUN_TIMEOUT_SECONDS`, default 300s) and is not configured here.

Example `LLM_CONFIG_FILE` mixing protocols per purpose:

```json
{
  "provider": "openai_compatible",
  "base_url": "http://vllm:8000/v1",
  "api_key": null,
  "models": {
    "agent_main": {
      "provider": "anthropic",
      "base_url": "https://api.anthropic.com",
      "api_key": "sk-ant-...",
      "model": "claude-sonnet-4-5"
    },
    "auto_review": {
      "provider": "openai_responses",
      "base_url": "https://api.openai.com/v1",
      "api_key": "sk-...",
      "model": "gpt-5-mini"
    },
    "presentation_review": {
      "provider": "openai_compatible",
      "base_url": "http://vllm:8000/v1",
      "model": "Qwen/Qwen2.5-32B-Instruct"
    },
    "knowledge_search": {"model": "Qwen/Qwen2.5-32B-Instruct"},
    "embedding": {"model": "bge-m3", "base_url": "http://tei:80/v1"}
  }
}
```

The same selection with environment variables:

```bash
LLM_PROVIDER=openai_compatible
VLLM_BASE_URL=http://vllm:8000/v1
AGENT_MAIN_PROVIDER=anthropic
AGENT_MAIN_API_KEY=sk-ant-...
AGENT_MAIN_MODEL=claude-sonnet-4-5
AUTO_REVIEW_PROVIDER=openai_responses
AUTO_REVIEW_API_KEY=sk-...
AUTO_REVIEW_MODEL=gpt-5-mini
PRESENTATION_REVIEW_MODEL=Qwen/Qwen2.5-32B-Instruct
EMBEDDING_BASE_URL=http://tei:80/v1
```

## Startup validation

`LLMProvider.validate_startup()` probes every configured purpose. Chat purposes issue
`GET <base>/v1/models` with the protocol's auth headers and check that the configured model is served;
embedding issues a real `POST <base>/v1/embeddings` probe. Failures raise `ProviderStartupError`
listing each purpose, model, base URL and cause. `agent-runtime` calls this during lifespan startup and
reports `llm` / `embedding` in `/readyz`.

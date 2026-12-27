from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class RecordedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: Any


@dataclass
class ScriptedOpenAIServer:
    """A local OpenAI-compatible HTTP server scripted for provider tests."""

    models: list[str] = field(default_factory=lambda: ["Qwen/Qwen2.5-72B-Instruct"])
    chat_chunks: list[str] = field(default_factory=lambda: ["你", "好"])
    chat_reply: str = "你好"
    chat_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_argument_fragments: int = 2
    embedding_dimension: int = 4
    error_status: int | None = None
    error_body: str = "upstream overloaded"
    malformed_chat_body: bool = False
    embedding_count_override: int | None = None
    requests: list[RecordedRequest] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), ScriptedOpenAIHandler)
        self._server.state = self
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.05), daemon=True
        )

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    @property
    def root_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> ScriptedOpenAIServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class ScriptedOpenAIHandler(BaseHTTPRequestHandler):
    server: ThreadingHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return None

    @property
    def state(self) -> ScriptedOpenAIServer:
        return self.server.state  # type: ignore[attr-defined]

    def _record(self, body: Any) -> None:
        self.state.requests.append(
            RecordedRequest(
                method=self.command,
                path=self.path,
                headers={key.lower(): value for key, value in self.headers.items()},
                body=body,
            )
        )

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def do_GET(self) -> None:
        self._record(None)
        if self.state.error_status is not None:
            self._send(self.state.error_status, self.state.error_body.encode(), "text/plain")
            return
        if self.path == "/v1/models":
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [{"id": model, "object": "model"} for model in self.state.models],
                },
            )
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        self._record(body)
        if self.state.error_status is not None:
            self._send(self.state.error_status, self.state.error_body.encode(), "text/plain")
            return
        if self.path == "/v1/chat/completions":
            self._handle_chat(body)
            return
        if self.path == "/v1/embeddings":
            self._handle_embeddings(body)
            return
        if self.path == "/v1/responses":
            self._handle_responses(body)
            return
        if self.path == "/v1/messages":
            self._handle_messages(body)
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def _fragments(self, text: str) -> list[str]:
        count = max(1, self.state.tool_argument_fragments)
        size = max(1, len(text) // count)
        pieces = [text[index : index + size] for index in range(0, len(text), size)]
        return pieces or [""]

    def _stream_tool_chunks(self, model: str) -> list[str]:
        lines: list[str] = []
        for index, call in enumerate(self.state.chat_tool_calls):
            function = call.get("function") or {}
            for piece_index, piece in enumerate(self._fragments(function.get("arguments") or "")):
                delta_call: dict[str, Any] = {
                    "index": index,
                    "type": "function",
                    "function": {"arguments": piece},
                }
                if piece_index == 0:
                    if call.get("id"):
                        delta_call["id"] = call["id"]
                    delta_call["function"]["name"] = function.get("name")
                chunk = {
                    "id": "chatcmpl-1",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [
                        {"index": 0, "delta": {"tool_calls": [delta_call]}, "finish_reason": None}
                    ],
                }
                lines.append(f"data: {json.dumps(chunk)}\n\n")
        return lines

    def _handle_chat(self, body: dict[str, Any]) -> None:
        if self.state.malformed_chat_body:
            self._send(200, b"not-json", "application/json")
            return
        model = body["model"]
        has_tool_calls = bool(self.state.chat_tool_calls)
        finish_reason = "tool_calls" if has_tool_calls else "stop"
        if body.get("stream"):
            lines: list[str] = []
            if has_tool_calls:
                lines.extend(self._stream_tool_chunks(model))
            else:
                for piece in self.state.chat_chunks:
                    chunk = {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                        ],
                    }
                    lines.append(f"data: {json.dumps(chunk)}\n\n")
            final = {
                "id": "chatcmpl-1",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }
            lines.append(f"data: {json.dumps(final)}\n\n")
            lines.append("data: [DONE]\n\n")
            self._send(200, "".join(lines).encode("utf-8"), "text/event-stream")
            return
        content: str | None = self.state.chat_reply
        if has_tool_calls and not content:
            content = None
        message: dict[str, Any] = {"role": "assistant", "content": content}
        if has_tool_calls:
            message["tool_calls"] = self.state.chat_tool_calls
        self._send_json(
            200,
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    def _handle_responses(self, body: dict[str, Any]) -> None:
        self._send_json(
            200,
            {
                "id": "resp-1",
                "object": "response",
                "model": body["model"],
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": self.state.chat_reply}],
                    }
                ],
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
        )

    def _handle_messages(self, body: dict[str, Any]) -> None:
        self._send_json(
            200,
            {
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": self.state.chat_reply}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
        )

    def _handle_embeddings(self, body: dict[str, Any]) -> None:
        inputs = body["input"]
        if isinstance(inputs, str):
            inputs = [inputs]
        count = self.state.embedding_count_override
        if count is None:
            count = len(inputs)
        data = [
            {
                "object": "embedding",
                "index": index,
                "embedding": [
                    float(index + 1) + offset * 0.1
                    for offset in range(self.state.embedding_dimension)
                ],
            }
            for index in range(count)
        ]
        self._send_json(
            200,
            {
                "object": "list",
                "data": data,
                "model": body["model"],
                "usage": {"prompt_tokens": len(inputs), "total_tokens": len(inputs)},
            },
        )

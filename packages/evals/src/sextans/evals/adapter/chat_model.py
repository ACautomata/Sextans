from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import PrivateAttr
from runtime.app.llm import LangChainChatModel
from runtime.app.review.model import REVIEW_CLASSIFIER_MARKER
from runtime.app.skills.catalog import ToolCatalog
from sextans.evals.application.protocol import ToolProtocol
from sextans.llm.provider import ChatMessage, ChatModel

FENCED_JSON_PATTERN = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
HANDOFF_PROMPT_MARKER = "交接文档草稿"
BUILTIN_TOOLS = (
    {
        "name": "activate_skill",
        "description": "启用一项能力",
        "input_schema": {
            "type": "object",
            "properties": {"skill_id": {"type": "string"}},
            "required": ["skill_id"],
        },
    },
    {
        "name": "deactivate_skill",
        "description": "停用一项能力",
        "input_schema": {
            "type": "object",
            "properties": {"skill_id": {"type": "string"}},
            "required": ["skill_id"],
        },
    },
)


class EvalChatModel(BaseChatModel):
    """LangChain chat model for offline evaluation over the shared LLM provider.

    With ``ToolProtocol.LEGACY_JSON`` evaluation keeps its own small JSON tool-calling
    protocol so recorded datasets and replay fixtures stay comparable: the model replies
    with ``{"tool_calls": [{"name": ..., "args": {...}}], "content": "..."}`` when it wants
    to call tools, and with plain prose when it is done. Review-classifier and
    handoff-draft prompts are passed through unchanged because they already ask for their
    own JSON.

    With ``ToolProtocol.NATIVE`` the model delegates to the production
    ``LangChainChatModel``: ``bind_tools`` converts and sends the real tool schemas, and
    native ``tool_calls`` / streamed tool-call chunks are parsed back into LangChain
    messages exactly as the agent runtime does.
    """

    _chat_model: ChatModel = PrivateAttr()
    _catalog: ToolCatalog = PrivateAttr()
    _protocol: ToolProtocol = PrivateAttr()
    _native_model: Any = PrivateAttr()

    def __init__(
        self,
        chat_model: ChatModel,
        catalog: ToolCatalog,
        *,
        protocol: ToolProtocol | str = ToolProtocol.LEGACY_JSON,
        native_model: Any | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._chat_model = chat_model
        self._catalog = catalog
        self._protocol = ToolProtocol.parse(protocol)
        self._native_model = (
            native_model if native_model is not None else LangChainChatModel(chat_model)
        )

    @property
    def _llm_type(self) -> str:
        return "sextans-eval"

    def bind_tools(self, tools: Any, **kwargs: Any) -> EvalChatModel:
        if self._protocol is not ToolProtocol.NATIVE:
            return self
        bound = LangChainChatModel(self._chat_model).bind_tools(tools, **kwargs)
        return EvalChatModel(
            self._chat_model,
            self._catalog,
            protocol=self._protocol,
            native_model=bound,
        )

    @staticmethod
    def _text_of(message: BaseMessage) -> str:
        content = message.content
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        return str(content)

    @staticmethod
    def _is_passthrough(messages: list[BaseMessage]) -> bool:
        for message in messages:
            if isinstance(message, SystemMessage):
                text = EvalChatModel._text_of(message)
                if REVIEW_CLASSIFIER_MARKER in text or HANDOFF_PROMPT_MARKER in text:
                    return True
        return False

    def _protocol_prompt(self) -> str:
        tools = [
            {
                "name": tool.name,
                "description": f"领域工具 {tool.name}",
                "input_schema": tool.args_schema,
            }
            for name in sorted(self._catalog.names())
            if (tool := self._catalog.get(name)) is not None
        ] + list(BUILTIN_TOOLS)
        rendered = json.dumps(tools, ensure_ascii=False, indent=2)
        return (
            "\n\n## 工具调用协议（离线评测适配器）\n"
            "需要调用工具时，只输出一个 JSON 对象："
            '{"tool_calls": [{"name": "<工具名>", "args": {...}}], "content": ""}。\n'
            "不需要调用工具时，直接输出给用户的最终回复文本（不要包在 JSON 中）。\n"
            "可用工具及其参数 JSON Schema：\n"
            f"{rendered}"
        )

    def _to_provider_messages(self, messages: list[BaseMessage]) -> list[ChatMessage]:
        converted: list[ChatMessage] = []
        for message in messages:
            text = self._text_of(message)
            if isinstance(message, SystemMessage):
                converted.append(ChatMessage(role="system", content=text))
            elif isinstance(message, HumanMessage):
                converted.append(ChatMessage(role="user", content=text))
            elif isinstance(message, AIMessage):
                if message.tool_calls:
                    calls = [
                        {"name": call["name"], "args": call.get("args") or {}}
                        for call in message.tool_calls
                    ]
                    text = json.dumps({"tool_calls": calls, "content": text}, ensure_ascii=False)
                converted.append(ChatMessage(role="assistant", content=text))
            elif isinstance(message, ToolMessage):
                name = message.name or "tool"
                converted.append(ChatMessage(role="user", content=f"工具 {name} 返回结果：{text}"))
            else:
                converted.append(ChatMessage(role="user", content=text))
        return converted

    def _with_protocol(self, messages: list[BaseMessage]) -> list[ChatMessage]:
        converted = self._to_provider_messages(messages)
        protocol = self._protocol_prompt()
        if converted and converted[0].role == "system":
            converted[0] = ChatMessage(role="system", content=converted[0].content + protocol)
        else:
            converted.insert(0, ChatMessage(role="system", content=protocol.lstrip()))
        return converted

    def _parse_reply(self, raw: str, *, first_call_index: int = 1) -> AIMessage:
        stripped = raw.strip()
        fenced = FENCED_JSON_PATTERN.search(stripped)
        candidate = fenced.group(1).strip() if fenced else stripped
        data: Any = None
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            start = candidate.find("{")
            end = candidate.rfind("}")
            if start >= 0 and end > start:
                try:
                    data = json.loads(candidate[start : end + 1])
                except (ValueError, TypeError):
                    data = None
        if isinstance(data, dict) and isinstance(data.get("tool_calls"), list):
            calls: list[dict[str, Any]] = []
            for index, item in enumerate(data["tool_calls"]):
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    continue
                args = item.get("args")
                calls.append(
                    {
                        "name": item["name"],
                        "args": args if isinstance(args, dict) else {},
                        "id": f"call-{first_call_index + index}",
                    }
                )
            content = data.get("content")
            return AIMessage(
                content=content if isinstance(content, str) else "",
                tool_calls=calls,
            )
        return AIMessage(content=raw)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise RuntimeError("EvalChatModel only supports async invocation")

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self._protocol is ToolProtocol.NATIVE:
            response = await self._native_model.ainvoke(messages)
            return ChatResult(generations=[ChatGeneration(message=response)])
        passthrough = self._is_passthrough(messages)
        provider_messages = (
            self._to_provider_messages(messages) if passthrough else self._with_protocol(messages)
        )
        response = await self._chat_model.complete(provider_messages)
        message = (
            AIMessage(content=response.content)
            if passthrough
            else self._parse_reply(
                response.content,
                first_call_index=1
                + sum(
                    len(message.tool_calls)
                    for message in messages
                    if isinstance(message, AIMessage)
                ),
            )
        )
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        if self._protocol is ToolProtocol.NATIVE:
            async for chunk in self._native_model.astream(messages):
                if isinstance(chunk, AIMessageChunk):
                    yield ChatGenerationChunk(message=chunk)
                else:
                    yield ChatGenerationChunk(
                        message=AIMessageChunk(content=self._text_of(chunk))
                    )
            return
        result = await self._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        message = result.generations[0].message
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=self._text_of(message),
                tool_call_chunks=[
                    {
                        "name": call["name"],
                        "args": json.dumps(call.get("args") or {}, ensure_ascii=False),
                        "id": call.get("id"),
                        "index": index,
                        "type": "tool_call_chunk",
                    }
                    for index, call in enumerate(getattr(message, "tool_calls", []) or [])
                ],
            )
        )

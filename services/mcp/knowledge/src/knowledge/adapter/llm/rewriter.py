from __future__ import annotations

import json
import re

from sextans_llm_provider import ChatMessage, ChatModel

JSON_ARRAY = re.compile(r"\[[^\]]*\]", re.DOTALL)


class LlmQueryRewriter:
    """Rewrites a query into alternative phrasings via the shared chat provider."""

    def __init__(self, chat_model: ChatModel, max_queries: int = 3) -> None:
        self._chat_model = chat_model
        self._max_queries = max_queries

    async def rewrite(self, query: str, round_index: int) -> list[str]:
        messages = [
            ChatMessage(
                role="system",
                content=(
                    "你是电池化工领域的文献检索助手。请把用户问题改写为最多 3 条更易检索的"
                    "中文或英文查询词，仅输出 JSON 字符串数组，不要输出解释。"
                ),
            ),
            ChatMessage(
                role="user",
                content=f"第 {round_index + 1} 轮改写，原问题：{query}",
            ),
        ]
        response = await self._chat_model.complete(messages)
        return self._parse(response.content, query)

    def _parse(self, content: str, original: str) -> list[str]:
        match = JSON_ARRAY.search(content)
        if match is None:
            return []
        try:
            parsed = json.loads(match.group(0))
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        queries: list[str] = []
        for item in parsed:
            if not isinstance(item, str):
                continue
            cleaned = item.strip()
            if cleaned and cleaned != original and cleaned not in queries:
                queries.append(cleaned)
            if len(queries) >= self._max_queries:
                break
        return queries

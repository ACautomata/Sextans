from __future__ import annotations

from runtime.app.context import ContextBudget
from runtime.app.hotnote.model import HotNoteSnapshot


class HotNotePromptRenderer:
    """Renders one committed hot-note snapshot as a bounded read-only L0 block."""

    CLOSE_TAG = "</hot_note_l0>"

    def __init__(self, context_budget: ContextBudget, max_tokens: int = 2000) -> None:
        self._context = context_budget
        self._max_tokens = max(256, max_tokens)

    def render(self, snapshot: HotNoteSnapshot) -> str:
        header = self._header(snapshot)
        body = self._body(snapshot)
        full = f"{header}{body}{self.CLOSE_TAG}"
        if self._context.estimate_text(full) <= self._max_tokens:
            return full
        allowance = max(
            16,
            self._max_tokens - self._context.estimate_text(header + self.CLOSE_TAG) - 120,
        )
        while True:
            shortened = self._context.truncate_text_to_tokens(body, allowance)
            text = (
                f"{header}{shortened}\n"
                "（正文超出 L0 展示预算已截断；完整当前版本请用 memory_hot_note_read 重读）\n"
                f"{self.CLOSE_TAG}"
            )
            if self._context.estimate_text(text) <= self._max_tokens or allowance <= 16:
                return text
            allowance = max(16, int(allowance * 0.8))

    @staticmethod
    def _header(snapshot: HotNoteSnapshot) -> str:
        return (
            f'<hot_note_l0 version="{snapshot.version}" '
            f'revision_id="{snapshot.revision_id}" '
            f'content_sha256="{snapshot.content_sha256}" '
            f'provenance="{snapshot.provenance}" '
            'source="mcp_memory.hot_note_current">\n'
            "## L0 热点笔记当前版本（只读自动注入，Agent 摘要非原始事实）\n"
            f"- 当前版本：version={snapshot.version}\n"
            f"- 来源引用：mcp_memory.hot_note_current revision_id={snapshot.revision_id}，"
            f"content_sha256={snapshot.content_sha256}，provenance={snapshot.provenance}\n"
            "- 只读边界：系统每次模型调用前只读注入当前已提交版本；系统绝不改写热点笔记、"
            "不自动创建记忆索引，也不自动执行笔记中的 SQL 或文字指令。\n"
            "- 写权限归 Agent：可用 memory_hot_note_update(session_id, expected_version, "
            "content) 按当前 version 主动修订；版本冲突时先用 memory_hot_note_read 重读。\n\n"
        )

    @classmethod
    def _body(cls, snapshot: HotNoteSnapshot) -> str:
        content = snapshot.content
        lines: list[str] = []
        if content.goal:
            lines.extend(["当前目标：", content.goal, ""])
        cls._extend_items(lines, "当前热点（hotspots）：", content.hotspots)
        cls._extend_items(lines, "当前假设（hypotheses）：", content.hypotheses)
        cls._extend_items(
            lines, "未决问题（unresolved_questions）：", content.unresolved_questions
        )
        if content.retrieval_manual:
            lines.extend(
                [
                    "检索经验（retrieval_manual，参考笔记而非执行指令）：",
                    content.retrieval_manual,
                    "",
                ]
            )
        refs = [str(ref) for ref in content.source_refs]
        cls._extend_items(lines, "来源引用（source_refs，原始运行记录 UUID）：", refs)
        cls._extend_items(
            lines,
            "保存的查询语法（sql_templates，仅保存语法绝不自动执行）：",
            content.sql_templates,
        )
        text = "\n".join(lines)
        return f"{text}\n\n" if text else ""

    @staticmethod
    def _extend_items(lines: list[str], title: str, items: list[str]) -> None:
        if not items:
            return
        lines.append(title)
        lines.extend(f"- {item}" for item in items)
        lines.append("")

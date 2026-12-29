from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from langchain_core.messages import HumanMessage, ToolMessage

from runtime.app.compaction.model import (
    CanonicalRecordFilter,
    CoveredSource,
    EvidenceEntry,
    LedgerEntry,
    ProjectionBuildInput,
)
from runtime.app.compaction.ports import CompactionBudget
from runtime.app.conversation import MessageText


class SourceResolver:
    """Resolves covered checkpoint positions to canonical archive content records."""

    def __init__(self) -> None:
        self._filter = CanonicalRecordFilter()

    def resolve(self, data: ProjectionBuildInput) -> tuple[CoveredSource, ...]:
        by_id: dict[UUID, Any] = {}
        tools_by_call: dict[str, list[Any]] = {}
        for record in data.archive_records:
            if not self._filter.is_content_record(
                record, data.scope.actor_kind, data.scope.actor_id
            ):
                continue
            by_id[record.id] = record
            if record.kind == "tool.result":
                call_id = self._filter.tool_call_id(record)
                if call_id:
                    tools_by_call.setdefault(call_id, []).append(record)
        for records in tools_by_call.values():
            records.sort(key=lambda item: (item.sequence, str(item.id)))

        resolved: list[CoveredSource] = []
        seen_ids: set[UUID] = set()
        for index, message in enumerate(data.covered_messages):
            rid = data.position_record_ids.get(index)
            if isinstance(message, ToolMessage):
                record = by_id.get(rid) if rid is not None else None
                if record is not None and record.kind != "tool.result":
                    record = None
                if record is None:
                    candidates = [
                        item
                        for item in tools_by_call.get(str(message.tool_call_id or ""), [])
                        if item.sequence <= data.to_seq
                    ]
                    record = candidates[-1] if candidates else None
                origin = "tool"
            elif isinstance(message, HumanMessage):
                record = by_id.get(rid) if rid is not None else None
                origin = "user"
            else:
                record = by_id.get(rid) if rid is not None else None
                origin = "assistant"
            if record is None or record.id in seen_ids:
                continue
            seen_ids.add(record.id)
            resolved.append(CoveredSource(record=record, origin=origin))
        resolved.sort(key=lambda item: (item.record.sequence, str(item.record.id)))
        return tuple(resolved)


class LedgerExtractor:
    """Versioned, generic-slot extraction of user constraints, decisions and goals."""

    RULES_VERSION = "ledger-rules-v1"
    MAX_BODY_CHARS = 240

    GOAL_RE = re.compile(
        r"研发目标|任务目标|目标状态|总体目标|最终目标|当前目标|目标是|目标为|"
        r"预期目标|旨在|objective|goal",
        re.IGNORECASE,
    )
    DECISION_RE = re.compile(
        r"已确认|确认结论|确认[:：]|我们确认|确认采用|确认使用|确认无误|一致确认|一致同意|决定采用|决定[:：]|"
        r"决定使用|决定了|最终决定|最终结论|结论为|结论[:：]|拍板|商定|敲定|"
        r"确定为|定为|选定|核验通过|验证通过|检查通过|评审通过|"
        r"confirmed|decided|decision|agreed",
        re.IGNORECASE,
    )
    CONSTRAINT_RE = re.compile(
        r"必须|不得|不能|禁止|严禁|不可|只允许|只采用|仅采用|只用|只能|仅限|限于|务必|要求|约束|"
        r"限制|上限|下限|不超过|不低于|至少|至多|最大|最小|控制在|保持在|"
        r"限定|不要超过|不要|切勿|避免|以内|以上|以下|"
        r"\bmust\b|\bmust not\b|\bnever\b|\bat most\b|\bat least\b|\bonly\b",
        re.IGNORECASE,
    )
    PREFIX_RE = re.compile(
        r"^(?:已确认结论|确认结论|已确认|确认|结论|研发目标|目标状态|任务目标|"
        r"约束条件|硬性约束|约束)\s*[:：是]?\s*"
    )
    SPLIT_RE = re.compile(
        r"不得超过|不能超过|不超过|不高于|不得低于|不能低于|不低于|保持在|"
        r"控制在|限定在|限制在|范围为|范围是|必须|不得|不能|禁止|严禁|只可|"
        r"只能|只允许|只采用|仅限|至少|至多|最多|最少|上限|下限|最大值|最小值|最大|"
        r"最小|调整|修改|改为|设定为|设为|定为|设定|为|是|[:：=]"
    )
    LEADING_MODAL_RE = re.compile(
        r"^(?:必须|不得|不能|禁止|严禁|不要|请勿|避免|请|务必|只可|只能|只允许|只采用|仅限)+"
    )
    LEADING_VERB_RE = re.compile(
        r"^(?:修改|更改|改变|使用|采用|允许|保持|控制)+"
    )
    MAX_BOUND_RE = re.compile(
        r"不得超过|不能超过|不超过|不高于|上限|最大|至多|最多|不要超过"
    )
    MIN_BOUND_RE = re.compile(
        r"不得低于|不能低于|不低于|下限|最小|至少|最少"
    )
    NUMERIC_RE = re.compile(r"\d+(?:\.\d+)?")
    NOISE_RE = re.compile(r"[\s，,。；;、（）()\[\]\"'“”‘’]+")
    NUMBERING_RE = re.compile(r"^\s*(?:\d+[\.、\)）]\s*|[-*•]\s*)+")
    CATEGORY_LABELS = {
        "user_constraint": "用户约束",
        "confirmed_decision": "已确认结论",
        "goal_state": "目标状态",
    }

    def extract(
        self,
        sources: Sequence[CoveredSource],
        *,
        max_tokens: int,
        budget: CompactionBudget,
    ) -> tuple[tuple[LedgerEntry, ...], set[str]]:
        latest: dict[str, LedgerEntry] = {}
        captured_segments: set[str] = set()
        for source in sorted(
            sources, key=lambda item: (item.record.sequence, str(item.record.id))
        ):
            if source.origin == "tool":
                # Ledger slots cover goals, decisions and user constraints only;
                # tool records never yield ledger entries (category_of -> None).
                continue
            text = self.source_text(source)
            for segment in self._segments(text):
                category = self.category_of(segment, source.origin)
                if category is None:
                    continue
                captured_segments.add(self.NOISE_RE.sub("", segment))
                slot_key, label = self._slot_identity(segment, category)
                entry = LedgerEntry(
                    slot_key=slot_key,
                    category=category,
                    label=label,
                    body=self._clean_body(segment),
                    raw_record_id=source.record.id,
                    sequence=source.record.sequence,
                )
                latest[slot_key] = entry

        ordered = sorted(
            latest.values(), key=lambda item: (item.sequence, item.slot_key)
        )
        chosen: list[LedgerEntry] = []
        used = 0
        for entry in reversed(ordered):
            line = self._line(entry)
            cost = budget.estimate_text(line)
            if used + cost > max_tokens:
                continue
            chosen.append(entry)
            used += cost
        chosen.sort(key=lambda item: (item.sequence, item.slot_key))
        return tuple(chosen), captured_segments

    @staticmethod
    def source_text(source: CoveredSource) -> str:
        payload = source.record.payload
        if not isinstance(payload, dict):
            return source.record.payload_text
        content: Any = None
        if isinstance(payload.get("message"), dict) and "content" in payload["message"]:
            content = payload["message"]["content"]
        elif "content" in payload:
            content = payload["content"]
        elif "text" in payload:
            content = payload["text"]
        if content is None:
            return ""
        return MessageText(content).value

    def category_of(self, segment: str, origin: str) -> str | None:
        if origin == "tool":
            return None
        if self.GOAL_RE.search(segment):
            return "goal_state"
        if self.DECISION_RE.search(segment):
            return "confirmed_decision"
        if origin == "user" and self.CONSTRAINT_RE.search(segment):
            return "user_constraint"
        return None

    def render(self, entries: Sequence[LedgerEntry]) -> str:
        return "\n".join(self._line(entry) for entry in entries)

    def _line(self, entry: LedgerEntry) -> str:
        category_label = self.CATEGORY_LABELS[entry.category]
        return (
            f"- [{category_label}] {entry.label}：{entry.body}"
            f"（raw_record_id={entry.raw_record_id}, sequence={entry.sequence}）"
        )

    def _segments(self, text: str) -> list[str]:
        found: list[str] = []
        for raw in re.split(r"[\n。；;！!]+", text):
            segment = self.NUMBERING_RE.sub("", raw).strip().strip(",，")
            if 4 <= len(segment) <= 600:
                found.append(segment)
        return found

    def _clean_body(self, segment: str) -> str:
        body = segment.strip()
        if len(body) > self.MAX_BODY_CHARS:
            body = body[: self.MAX_BODY_CHARS - 1] + "…"
        return body

    def _slot_identity(self, segment: str, category: str) -> tuple[str, str]:
        core = self.PREFIX_RE.sub("", segment).strip() or segment
        match = self.SPLIT_RE.search(core)
        if match is not None and match.start() >= 2:
            raw_label = core[: match.start()]
        elif match is not None:
            remainder = self.LEADING_MODAL_RE.sub("", core)
            remainder = self.LEADING_VERB_RE.sub("", remainder).strip()
            raw_label = remainder or core
        else:
            raw_label = core
        label = self.NOISE_RE.sub("", raw_label).strip("的")[:24]
        label = label.replace("时长", "时间")
        if len(label) < 2:
            digest = hashlib.sha256(segment.encode("utf-8")).hexdigest()[:12]
            label = digest
        slot_base = self.NUMERIC_RE.sub("", label).strip("的") or "item"
        bound = ""
        if category == "user_constraint":
            if self.MAX_BOUND_RE.search(segment):
                bound = ":max"
            elif self.MIN_BOUND_RE.search(segment):
                bound = ":min"
        return f"{category}:{slot_base}{bound}", label


@dataclass(frozen=True)
class EvidenceCandidate:
    excerpt: str
    score: int
    position: int


class EvidenceExtractor:
    """Extracts cited evidence excerpts from full tool outputs and messages."""

    RULES_VERSION = "evidence-rules-v1"
    MAX_EXCERPT_CHARS = 240
    MAX_RECORD_CHARS = 400_000
    MAX_CANDIDATES_PER_SOURCE = 12
    MAX_LEAF_ITEMS = 2000

    STRONG_RE = re.compile(
        r"实测|测得|检测记录|检测结果|测试记录|测试结果|测定值|实测值|标定|"
        r"读数为|报告显示|数据表明|实测结果|检测[:：]|测试[:：]"
    )
    UNIT_RE = re.compile(
        r"\d+(?:\.\d+)?\s*(?:%|°C|℃|K|Pa|kPa|MPa|GPa|bar|psi|mPa·s|Pa·s|cp|mg|kg|g|t|"
        r"μg|ng|mL|ml|L|μL|mol|mmol|μmol|mM|μM|Hz|kHz|MHz|GHz|mV|kV|V|mA|μA|A|"
        r"kW|MW|W|kJ|J|kWh|Wh|mAh|S/cm|mS/cm|mΩ|Ω|ohm|nm|μm|um|mm|cm|km|m|"
        r"ms|min|h|s|ppm|ppb|wt%|vol%|天|小时|分钟|秒|次|万元|元)"
    )
    DECIMAL_RE = re.compile(r"\d+\.\d+|\d+\s*%")
    KV_RE = re.compile(
        r"[A-Za-z_一-鿿][\w一-鿿\-]{0,24}\s*[:=：]\s*[^\s,，;；]{1,40}"
    )
    ID_RE = re.compile(r"[A-Za-z]{1,8}[-_]\d+[A-Za-z0-9-]*")
    FACT_RE = re.compile(
        r"结果|显示|表明|参数|数值|误差|偏差|浓度|纯度|收率|产率|强度|粘度|"
        r"密度|含水率|保持率|含量|温度|压力|配比|比例|批次|编号|合格率|通过率|"
        r"光泽|拉伸|粘结|剪切|电阻|电导|粒径|溶出|迁移率|导热|膨胀|收缩"
    )
    EDGE_STRIP_RE = re.compile(r'^[\s{}\[\]",:：]+|[\s{}\[\]",]+$')
    NOISE_RE = LedgerExtractor.NOISE_RE
    ORIGIN_LABELS = {"tool": "工具结果", "message": "消息"}
    _SENTENCE_RE = re.compile(r"[^。\n；;！!]+[。；;！!]?")
    _ANCHOR_RE = re.compile(STRONG_RE.pattern + "|" + UNIT_RE.pattern)
    _SOURCE_CACHE_MAX_ITEMS = 256
    _SOURCE_CACHE_MAX_CANDIDATES = 4096

    def __init__(self) -> None:
        self._source_cache: OrderedDict[
            tuple[str, str, int, str],
            tuple[tuple[str, EvidenceCandidate], ...],
        ] = OrderedDict()

    def extract(
        self,
        sources: Sequence[CoveredSource],
        *,
        max_tokens: int,
        budget: CompactionBudget,
        excluded_segments: set[str] | None = None,
    ) -> tuple[EvidenceEntry, ...]:
        excluded = excluded_segments or set()
        queues: list[tuple[CoveredSource, list[EvidenceCandidate]]] = []
        for source in sorted(
            sources, key=lambda item: (item.record.sequence, str(item.record.id))
        ):
            candidates = self._candidates(source, excluded)
            if candidates:
                queues.append((source, candidates))

        chosen: list[EvidenceEntry] = []
        chosen_norms: list[str] = []
        used = 0
        indices = [0] * len(queues)
        progressed = True
        while progressed:
            progressed = False
            for queue_index, (source, candidates) in enumerate(queues):
                cursor = indices[queue_index]
                if cursor >= len(candidates):
                    continue
                progressed = True
                indices[queue_index] = cursor + 1
                candidate = candidates[cursor]
                excerpt = candidate.excerpt
                norm = self.NOISE_RE.sub("", excerpt)
                if any(
                    norm in existing or existing in norm
                    for existing in chosen_norms
                    if existing
                ):
                    continue
                entry = EvidenceEntry(
                    excerpt=excerpt,
                    origin="tool" if source.origin == "tool" else "message",
                    raw_record_id=source.record.id,
                    sequence=source.record.sequence,
                )
                cost = budget.estimate_text(self._line(entry))
                if used + cost > max_tokens:
                    if used >= int(max_tokens * 0.7):
                        return tuple(
                            sorted(
                                chosen,
                                key=lambda item: (item.sequence, item.excerpt),
                            )
                        )
                    continue
                chosen.append(entry)
                chosen_norms.append(norm)
                used += cost
        chosen.sort(key=lambda item: (item.sequence, item.excerpt))
        return tuple(chosen)

    def render(self, entries: Sequence[EvidenceEntry]) -> str:
        return "\n".join(self._line(entry) for entry in entries)

    def _line(self, entry: EvidenceEntry) -> str:
        origin_label = self.ORIGIN_LABELS[entry.origin]
        return (
            f"- {entry.excerpt}（{origin_label}，raw_record_id={entry.raw_record_id}, "
            f"sequence={entry.sequence}）"
        )

    def _candidates(
        self, source: CoveredSource, excluded: set[str]
    ) -> list[EvidenceCandidate]:
        cached = self._source_candidates(source)
        return [
            candidate
            for norm, candidate in cached
            if norm not in excluded
        ][: self.MAX_CANDIDATES_PER_SOURCE]

    def _source_candidates(
        self, source: CoveredSource
    ) -> tuple[tuple[str, EvidenceCandidate], ...]:
        key = (
            source.origin,
            str(source.record.id),
            source.record.sequence,
            source.record.sha256,
        )
        cached = self._source_cache.get(key)
        if cached is not None:
            self._source_cache.move_to_end(key)
            return cached
        extracted = tuple(self._extract_source_candidates(source))
        self._source_cache[key] = extracted
        while len(self._source_cache) > self._SOURCE_CACHE_MAX_ITEMS:
            self._source_cache.popitem(last=False)
        return extracted

    def _extract_source_candidates(
        self, source: CoveredSource
    ) -> list[tuple[str, EvidenceCandidate]]:
        # Candidate scores, normalized dedup and positions depend only on the
        # immutable source content, not on cross-source excluded ledger segments.
        blocks = self._text_blocks(source)
        best_by_norm: dict[str, EvidenceCandidate] = {}
        position_cursor = 0
        for block in blocks:
            for piece in self._pieces(block):
                position_cursor += 1
                excerpt = self.EDGE_STRIP_RE.sub("", piece).strip()
                if not (8 <= len(excerpt) <= self.MAX_EXCERPT_CHARS):
                    continue
                score = self._score(excerpt)
                if score < 3 or self._is_repetitive_noise(excerpt):
                    continue
                norm = self.NOISE_RE.sub("", excerpt)
                if len(norm) < 6:
                    continue
                existing = best_by_norm.get(norm)
                if existing is None or score > existing.score:
                    best_by_norm[norm] = EvidenceCandidate(
                        excerpt=excerpt,
                        score=score,
                        position=position_cursor,
                    )
        ordered = sorted(
            best_by_norm.items(),
            key=lambda item: (-item[1].score, item[1].position),
        )
        return ordered[: self._SOURCE_CACHE_MAX_CANDIDATES]

    @staticmethod
    def _is_repetitive_noise(text: str) -> bool:
        compact = re.sub(r"\s+", "", text)
        if len(compact) < 16:
            return False
        sample = compact[:8]
        return compact.count(sample) >= 6

    def _score(self, text: str) -> int:
        score = 0
        if self.STRONG_RE.search(text):
            score += 4
        if self.UNIT_RE.search(text):
            score += 2
        if self.DECIMAL_RE.search(text):
            score += 1
        if self.KV_RE.search(text):
            score += 2
        if self.ID_RE.search(text):
            score += 1
        if self.FACT_RE.search(text):
            score += 2
        return score

    def _pieces(self, block: str) -> Iterator[str]:
        for match in self._SENTENCE_RE.finditer(block):
            chunk = match.group(0)
            if len(chunk) <= self.MAX_EXCERPT_CHARS:
                yield chunk
                continue
            anchors = [m.start() for m in self._ANCHOR_RE.finditer(chunk)]
            if not anchors:
                continue
            last_start = -self.MAX_EXCERPT_CHARS
            emitted = 0
            for anchor in anchors:
                if anchor - last_start < 120:
                    continue
                start = max(0, anchor - 20)
                end = min(len(chunk), start + self.MAX_EXCERPT_CHARS)
                yield chunk[start:end]
                last_start = start
                emitted += 1
                if emitted >= self.MAX_CANDIDATES_PER_SOURCE:
                    break

    def _text_blocks(self, source: CoveredSource) -> list[str]:
        if source.origin != "tool":
            text = LedgerExtractor.source_text(source)
            return [text[: self.MAX_RECORD_CHARS]] if text else []
        payload = source.record.payload
        blocks: list[str] = []
        budget_chars = self.MAX_RECORD_CHARS
        if isinstance(payload, dict) and "output" in payload:
            blocks = self._flatten(payload["output"], budget_chars)
        else:
            fallback = LedgerExtractor.source_text(source)
            if fallback:
                blocks = [fallback[:budget_chars]]
        return blocks

    def _flatten(self, value: Any, budget_chars: int) -> list[str]:
        blocks: list[str] = []
        state = [0, 0]
        self._flatten_into(value, "", 0, budget_chars, state, blocks)
        return blocks

    def _flatten_into(
        self,
        node: Any,
        path: str,
        depth: int,
        budget_chars: int,
        state: list[int],
        blocks: list[str],
    ) -> None:
        if (
            state[0] >= budget_chars
            or state[1] >= self.MAX_LEAF_ITEMS
            or depth > 12
        ):
            return
        if isinstance(node, dict):
            for key in sorted(node, key=str):
                child_path = f"{path}.{key}" if path else str(key)
                self._flatten_into(
                    node[key], child_path, depth + 1, budget_chars, state, blocks
                )
            return
        if isinstance(node, list):
            for index, item in enumerate(node):
                self._flatten_into(
                    item,
                    f"{path}[{index}]",
                    depth + 1,
                    budget_chars,
                    state,
                    blocks,
                )
            return
        state[1] += 1
        if isinstance(node, str):
            remaining = budget_chars - state[0]
            piece = node[: max(0, remaining)]
            state[0] += len(piece)
            stripped = piece.lstrip()
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    parsed = json.loads(piece)
                except ValueError:
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    self._flatten_into(
                        parsed, path, depth + 1, budget_chars, state, blocks
                    )
                    return
            blocks.append(piece)
            return
        if isinstance(node, (int, float)) and not isinstance(node, bool):
            item = f"{path} = {node}"
        else:
            item = f"{path}: {node}"
        state[0] += len(item)
        blocks.append(item)

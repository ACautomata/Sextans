from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from numerics.application.solving.model import canonical_codec


@dataclass(frozen=True)
class ResultInspection:
    ok: bool
    result: Any = None
    metrics: dict[str, float] | None = None
    error_kind: str | None = None
    error_message: str | None = None
    result_sha256: str | None = None
    result_truncated: bool = False


class SolverResultParser:
    """Parses result.json enforcing size, schema and finiteness rules."""

    def __init__(self, result_max_bytes: int = 1_048_576) -> None:
        self.result_max_bytes = max(1024, int(result_max_bytes))

    def parse_file(self, path: Path) -> ResultInspection:
        if not path.exists() or not path.is_file():
            return ResultInspection(
                ok=False,
                error_kind="missing_result",
                error_message="正式脚本未产出 result.json 结果文件",
            )
        try:
            size = path.stat().st_size
        except OSError:
            return ResultInspection(
                ok=False,
                error_kind="invalid_result",
                error_message="无法读取 result.json 结果文件",
            )
        if size > self.result_max_bytes:
            return ResultInspection(
                ok=False,
                error_kind="invalid_result",
                error_message="result.json 结果文件超过允许的最大字节数",
            )
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return ResultInspection(
                ok=False,
                error_kind="invalid_result",
                error_message="result.json 编码无效，必须为 UTF-8 JSON",
            )
        if not text.strip():
            return ResultInspection(
                ok=False,
                error_kind="invalid_result",
                error_message="result.json 内容为空",
            )
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return ResultInspection(
                ok=False,
                error_kind="invalid_result",
                error_message="result.json 不是合法的 JSON 格式",
            )
        if not isinstance(parsed, dict):
            return ResultInspection(
                ok=False,
                error_kind="invalid_result",
                error_message="result.json 顶层必须为 JSON 对象",
            )
        metrics = parsed.get("metrics")
        if not isinstance(metrics, dict):
            return ResultInspection(
                ok=False,
                error_kind="invalid_result",
                error_message="result.json 必须包含 metrics 数值对象",
            )
        if not self._all_finite(parsed):
            return ResultInspection(
                ok=False,
                error_kind="non_finite_value",
                error_message="result.json 包含 NaN 或 Infinity 非有限数值",
            )
        for value in metrics.values():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return ResultInspection(
                    ok=False,
                    error_kind="invalid_result",
                    error_message="metrics 中每个指标值都必须是有限数值",
                )
        try:
            canonical_sha = hashlib.sha256(
                canonical_codec.encode(parsed).encode("utf-8")
            ).hexdigest()
        except (TypeError, ValueError):
            return ResultInspection(
                ok=False,
                error_kind="invalid_result",
                error_message="result.json 结果无法规范化为 JSON",
            )
        return ResultInspection(
            ok=True,
            result=parsed,
            metrics=dict(metrics),
            result_sha256=canonical_sha,
            result_truncated=False,
        )

    def _all_finite(self, value: Any) -> bool:
        if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
            return True
        if isinstance(value, float):
            return math.isfinite(value)
        if isinstance(value, list):
            return all(self._all_finite(item) for item in value)
        if isinstance(value, Mapping):
            return all(self._all_finite(item) for item in value.values())
        return True

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import ValidationError
from sextans_contracts import FormulationComponentInput, RuleSeverity

from formulation.application.formulation.model import (
    Formulation,
    FormulationRule,
    InvalidRuleExpression,
    RuleExpressionFactory,
)
from formulation.application.formulation.repository import FormulationRepository

RULE_NAMESPACE = "sextans:formulation:rule"
FORMULATION_NAMESPACE = "sextans:formulation"


class InvalidSeedData(ValueError):
    """Raised when bundled seed data is malformed."""


@dataclass(frozen=True)
class SeedOutput:
    imported_rules: int
    imported_formulations: int
    summary: str


class SeedDataLoader:
    """Loads and validates bundled formulation rules and historical formulations."""

    @classmethod
    def load_rules(cls, path: Path, tenant_id: UUID) -> list[FormulationRule]:
        entries = cls._read_json_list(path)
        now = datetime.now(UTC)
        rules: list[FormulationRule] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise InvalidSeedData(f"{path} 中的规则必须是对象")
            rule_key = entry.get("rule_key")
            description = entry.get("description")
            expression = entry.get("expression")
            severity = entry.get("severity")
            active = entry.get("active", True)
            if not isinstance(rule_key, str) or not rule_key.strip():
                raise InvalidSeedData("规则缺少 rule_key")
            if rule_key in seen:
                raise InvalidSeedData(f"规则 key 重复：{rule_key}")
            seen.add(rule_key)
            if not isinstance(description, str) or not description.strip():
                raise InvalidSeedData(f"规则 {rule_key} 缺少 description")
            if not isinstance(expression, dict):
                raise InvalidSeedData(f"规则 {rule_key} 的 expression 必须是对象")
            try:
                RuleExpressionFactory.parse(expression)
            except InvalidRuleExpression as exc:
                raise InvalidSeedData(f"规则 {rule_key} 的表达式无效：{exc}") from exc
            try:
                parsed_severity = RuleSeverity(severity)
            except ValueError as exc:
                raise InvalidSeedData(f"规则 {rule_key} 的 severity 无效：{severity}") from exc
            if not isinstance(active, bool):
                raise InvalidSeedData(f"规则 {rule_key} 的 active 必须是布尔值")
            rules.append(
                FormulationRule(
                    id=uuid5(NAMESPACE_URL, f"{RULE_NAMESPACE}:{tenant_id}:{rule_key}"),
                    tenant_id=tenant_id,
                    rule_key=rule_key.strip(),
                    description=description.strip(),
                    expression=expression,
                    severity=parsed_severity,
                    active=active,
                    created_at=now,
                )
            )
        return rules

    @classmethod
    def load_formulations(cls, path: Path, tenant_id: UUID) -> list[Formulation]:
        entries = cls._read_json_list(path)
        now = datetime.now(UTC)
        formulations: list[Formulation] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise InvalidSeedData(f"{path} 中的配方必须是对象")
            name = entry.get("name")
            if not isinstance(name, str) or not name.strip():
                raise InvalidSeedData("配方缺少 name")
            name = name.strip()
            if name in seen:
                raise InvalidSeedData(f"配方名称重复：{name}")
            seen.add(name)
            raw_components = entry.get("components")
            if not isinstance(raw_components, list) or not raw_components:
                raise InvalidSeedData(f"配方 {name} 缺少 components")
            try:
                components = tuple(
                    FormulationComponentInput.model_validate(item) for item in raw_components
                )
            except ValidationError as exc:
                raise InvalidSeedData(f"配方 {name} 的组分无效：{exc}") from exc
            spec = entry.get("spec", {})
            if not isinstance(spec, dict):
                raise InvalidSeedData(f"配方 {name} 的 spec 必须是对象")
            process_params = spec.get("process_params", {})
            if not isinstance(process_params, dict):
                raise InvalidSeedData(f"配方 {name} 的 process_params 必须是对象")
            source = entry.get("source")
            if source is not None and not isinstance(source, str):
                raise InvalidSeedData(f"配方 {name} 的 source 必须是字符串")
            formulations.append(
                Formulation(
                    id=uuid5(NAMESPACE_URL, f"{FORMULATION_NAMESPACE}:{tenant_id}:{name}"),
                    tenant_id=tenant_id,
                    name=name,
                    components=components,
                    spec=dict(spec),
                    source=source,
                    created_at=now,
                )
            )
        return formulations

    @staticmethod
    def _read_json_list(path: Path) -> list[Any]:
        if not path.is_file():
            raise InvalidSeedData(f"种子文件不存在：{path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InvalidSeedData(f"无法读取种子文件 {path}：{exc}") from exc
        if not isinstance(data, list):
            raise InvalidSeedData(f"种子文件 {path} 的顶层必须是列表")
        return data


class SeedFormulation:
    """Loads bundled rules and historical formulations into a tenant (idempotent)."""

    def __init__(self, repository: FormulationRepository) -> None:
        self._repository = repository

    async def execute(
        self, tenant_id: UUID, rules_path: Path, formulations_path: Path
    ) -> SeedOutput:
        rules = SeedDataLoader.load_rules(rules_path, tenant_id)
        formulations = SeedDataLoader.load_formulations(formulations_path, tenant_id)
        imported_rules = await self._repository.upsert_rules(tenant_id, rules)
        imported_formulations = await self._repository.upsert_formulations(
            tenant_id, formulations
        )
        return SeedOutput(
            imported_rules=imported_rules,
            imported_formulations=imported_formulations,
            summary=(
                f"已加载 {imported_rules} 条配方规则与 {imported_formulations} 个历史配方"
            ),
        )

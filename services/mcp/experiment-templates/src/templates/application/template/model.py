from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sextans.contracts import (
    DURATION_MIN_FLOOR,
    ArtifactCard,
    ArtifactPayloadRules,
    ArtifactType,
    ExperimentPlanPayload,
    MCPErrorCode,
    RenderExperimentPlanInput,
    TemplateParameter,
    TemplateSummary,
)

PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*([A-Za-z0-9_.]+)\s*\}\}")
COMPONENT_PREFIX = "{{ component."
DEFAULT_FORMULATION_NAME = "候选配方"
DEFAULT_UNIT = "g"
ROLE_LABELS: dict[str, str] = {
    "solvent": "溶剂",
    "co_solvent": "共溶剂",
    "additive": "添加剂",
    "lithium_salt": "锂盐",
    "electrolyte_salt": "电解质盐",
    "binder": "粘结剂",
    "conductive_agent": "导电剂",
    "active_material": "活性材料",
}
PARAMETER_TYPES = frozenset({"string", "number", "integer", "boolean"})


class InvalidTemplateQuery(ValueError):
    """Raised when tool input violates the experiment template contract."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.code = MCPErrorCode.INVALID_INPUT


class TemplateNotFound(LookupError):
    """Raised when no active template matches the requested id/version."""

    def __init__(self, template_id: str) -> None:
        super().__init__(f"未找到实验模板：{template_id}")
        self.template_id = template_id


class InvalidTemplateBody(ValueError):
    """Raised when a stored template body cannot be interpreted deterministically."""


@dataclass(frozen=True)
class TemplateRef:
    """A parsed template_id: ``name`` or ``name@version``."""

    name: str
    version: int | None = None

    @classmethod
    def parse(cls, template_id: Any) -> TemplateRef:
        if not isinstance(template_id, str) or not template_id.strip():
            raise InvalidTemplateQuery("模板标识不能为空")
        raw = template_id.strip()
        if "@" not in raw:
            return cls(name=raw)
        name, version_text = raw.rsplit("@", 1)
        if not name.strip() or not version_text.isdigit() or int(version_text) < 1:
            raise InvalidTemplateQuery(f"模板标识格式无效：{template_id}")
        return cls(name=name.strip(), version=int(version_text))

    def label(self) -> str:
        return f"{self.name}@{self.version}" if self.version is not None else self.name


@dataclass(frozen=True)
class SectionSpec:
    title: str
    content: str


@dataclass(frozen=True)
class StepSpec:
    title: str
    description: str
    duration_min: int | None = None


@dataclass(frozen=True)
class BomSpec:
    name: str
    role: str = ""
    ratio: str = ""
    amount: str = ""
    unit: str = DEFAULT_UNIT
    note: str = ""

    @property
    def expands_per_component(self) -> bool:
        return any(
            COMPONENT_PREFIX in value
            for value in (self.name, self.role, self.ratio, self.amount, self.unit, self.note)
        )


class TemplateValueFormatter:
    """Deterministic text formatting for template placeholders."""

    def text(self, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, bool):
            return "是" if value else "否"
        if isinstance(value, float):
            return f"{value:g}"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, str):
            return value
        return str(value)

    def percent(self, ratio: Any) -> str:
        if isinstance(ratio, bool) or not isinstance(ratio, int | float):
            return self.text(ratio)
        rounded = round(float(ratio) * 1000) / 10
        return f"{rounded:g}%"

    def number(self, value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.strip())
            except ValueError:
                return None
        return None


ValueFormatter = TemplateValueFormatter()


class TemplatePlaceholderResolver:
    """Replaces ``{{ name }}`` placeholders from a flat context mapping."""

    def render(self, template: str, context: Mapping[str, Any]) -> str:
        def replace(match: re.Match[str]) -> str:
            return ValueFormatter.text(self.lookup(context, match.group(1)))

        return PLACEHOLDER_PATTERN.sub(replace, template)

    def lookup(self, context: Mapping[str, Any], path: str) -> Any:
        if path in context:
            return context[path]
        current: Any = context
        for part in path.split("."):
            if not isinstance(current, Mapping) or part not in current:
                return None
            current = current[part]
        return current


PlaceholderResolver = TemplatePlaceholderResolver()


class TemplateBody:
    """Validated template body: parameters, sections, steps and bill of materials."""

    def __init__(
        self,
        *,
        title: str,
        parameters: tuple[TemplateParameter, ...],
        sections: tuple[SectionSpec, ...],
        steps: tuple[StepSpec, ...],
        bill_of_materials: tuple[BomSpec, ...],
    ) -> None:
        self.title = title
        self.parameters = parameters
        self.sections = sections
        self.steps = steps
        self.bill_of_materials = bill_of_materials

    @classmethod
    def from_json(cls, raw: Any) -> TemplateBody:
        if not isinstance(raw, Mapping):
            raise InvalidTemplateBody("模板 body 必须是对象")
        title = cls._required_text(raw.get("title"), "title")
        parameters = tuple(
            cls._parameter(item) for item in cls._list(raw.get("parameters"), "parameters")
        )
        sections = tuple(
            cls._section(item) for item in cls._list(raw.get("sections"), "sections")
        )
        if not sections:
            raise InvalidTemplateBody("模板至少需要一个章节")
        steps = tuple(cls._step(item) for item in cls._list(raw.get("steps"), "steps"))
        bill = tuple(
            cls._bom(item)
            for item in cls._list(raw.get("bill_of_materials"), "bill_of_materials")
        )
        names = [parameter.name for parameter in parameters]
        if len(names) != len(set(names)):
            raise InvalidTemplateBody("模板参数名称重复")
        return cls(
            title=title,
            parameters=parameters,
            sections=sections,
            steps=steps,
            bill_of_materials=bill,
        )

    @staticmethod
    def _list(value: Any, field: str) -> list[Any]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise InvalidTemplateBody(f"模板字段 {field} 必须是列表")
        return value

    @staticmethod
    def _required_text(value: Any, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise InvalidTemplateBody(f"模板字段 {field} 必须是非空字符串")
        return value.strip()

    @staticmethod
    def _optional_text(value: Any, field: str) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise InvalidTemplateBody(f"模板字段 {field} 必须是字符串")
        return value

    @classmethod
    def _parameter(cls, raw: Any) -> TemplateParameter:
        if not isinstance(raw, Mapping):
            raise InvalidTemplateBody("模板参数必须是对象")
        name = cls._required_text(raw.get("name"), "parameters.name")
        kind = raw.get("type", "string")
        if kind not in PARAMETER_TYPES:
            raise InvalidTemplateBody(f"模板参数 {name} 的类型无效：{kind}")
        required = raw.get("required", False)
        if not isinstance(required, bool):
            raise InvalidTemplateBody(f"模板参数 {name} 的 required 必须是布尔值")
        return TemplateParameter(
            name=name,
            label=cls._optional_text(raw.get("label"), f"parameters.{name}.label") or name,
            type=kind,
            required=required,
            default=raw.get("default"),
            description=cls._optional_text(
                raw.get("description"), f"parameters.{name}.description"
            ),
        )

    @classmethod
    def _section(cls, raw: Any) -> SectionSpec:
        if not isinstance(raw, Mapping):
            raise InvalidTemplateBody("模板章节必须是对象")
        return SectionSpec(
            title=cls._required_text(raw.get("title"), "sections.title"),
            content=cls._optional_text(raw.get("content"), "sections.content"),
        )

    @classmethod
    def _step(cls, raw: Any) -> StepSpec:
        if not isinstance(raw, Mapping):
            raise InvalidTemplateBody("模板步骤必须是对象")
        duration = raw.get("duration_min")
        if duration is not None and (
            isinstance(duration, bool)
            or not isinstance(duration, int)
            or duration < DURATION_MIN_FLOOR
        ):
            raise InvalidTemplateBody("模板步骤的 duration_min 必须是非负整数")
        return StepSpec(
            title=cls._required_text(raw.get("title"), "steps.title"),
            description=cls._optional_text(raw.get("description"), "steps.description"),
            duration_min=duration,
        )

    @classmethod
    def _bom(cls, raw: Any) -> BomSpec:
        if not isinstance(raw, Mapping):
            raise InvalidTemplateBody("物料清单条目必须是对象")
        return BomSpec(
            name=cls._required_text(raw.get("name"), "bill_of_materials.name"),
            role=cls._optional_text(raw.get("role"), "bill_of_materials.role"),
            ratio=cls._optional_text(raw.get("ratio"), "bill_of_materials.ratio"),
            amount=cls._optional_text(raw.get("amount"), "bill_of_materials.amount"),
            unit=cls._optional_text(raw.get("unit"), "bill_of_materials.unit") or DEFAULT_UNIT,
            note=cls._optional_text(raw.get("note"), "bill_of_materials.note"),
        )

    def resolve_params(self, params: Mapping[str, Any]) -> dict[str, Any]:
        resolved = dict(params)
        missing: list[str] = []
        for parameter in self.parameters:
            value = resolved.get(parameter.name)
            if value is None:
                if parameter.default is not None:
                    resolved[parameter.name] = parameter.default
                    continue
                if parameter.required:
                    missing.append(parameter.label or parameter.name)
                continue
            self._validate_parameter(parameter, value)
        if missing:
            raise InvalidTemplateQuery(f"缺少必填参数：{'、'.join(missing)}")
        return resolved

    @staticmethod
    def _validate_parameter(parameter: TemplateParameter, value: Any) -> None:
        label = parameter.label or parameter.name
        if parameter.type == "string" and not isinstance(value, str):
            raise InvalidTemplateQuery(f"参数 {label} 应为字符串")
        if parameter.type == "number" and (
            isinstance(value, bool) or not isinstance(value, int | float)
        ):
            raise InvalidTemplateQuery(f"参数 {label} 应为数值")
        if parameter.type == "integer" and (
            isinstance(value, bool) or not isinstance(value, int)
        ):
            raise InvalidTemplateQuery(f"参数 {label} 应为整数")
        if parameter.type == "boolean" and not isinstance(value, bool):
            raise InvalidTemplateQuery(f"参数 {label} 应为布尔值")


class PlanRenderer:
    """Renders a validated template body and params into an experiment plan payload."""

    def __init__(self, body: TemplateBody) -> None:
        self._body = body

    def render(
        self,
        *,
        template_id: str,
        template_name: str,
        template_version: int,
        params: Mapping[str, Any],
    ) -> ExperimentPlanPayload:
        resolved = self._body.resolve_params(params)
        context = self._context(resolved)
        sections = [
            {
                "title": PlaceholderResolver.render(section.title, context),
                "content": PlaceholderResolver.render(section.content, context),
            }
            for section in self._body.sections
        ]
        steps = [
            {
                "order": index,
                "title": PlaceholderResolver.render(step.title, context),
                "description": PlaceholderResolver.render(step.description, context),
                "duration_min": step.duration_min,
            }
            for index, step in enumerate(self._body.steps, start=1)
        ]
        formulation_name = ValueFormatter.text(context.get("formulation_name"))
        display_name = formulation_name or self._body.title
        draft = {
            "template_id": template_id,
            "template_name": self._body.title,
            "template_version": template_version,
            "title": f"实验方案：{display_name}",
            "objective": ValueFormatter.text(resolved.get("objective")),
            "sections": sections,
            "steps": steps,
            "bill_of_materials": self._bill_of_materials(context),
            "params": dict(resolved),
            "evidence_refs": self._evidence_refs(resolved),
        }
        ArtifactPayloadRules().validate(ArtifactType.EXPERIMENT_PLAN.value, draft)
        return ExperimentPlanPayload.model_validate(draft)

    def _context(self, resolved: Mapping[str, Any]) -> dict[str, Any]:
        context: dict[str, Any] = dict(resolved)
        formulation = self._mapping(resolved.get("formulation"))
        components = self._components(resolved, formulation)
        process_params = self._mapping(
            resolved.get("process_params") or formulation.get("process_params")
        )
        formulation_name = (
            resolved.get("formulation_name")
            or resolved.get("name")
            or formulation.get("name")
            or DEFAULT_FORMULATION_NAME
        )
        context["formulation_name"] = formulation_name
        context["formulation_summary"] = self._formulation_summary(components)
        context["process_params_summary"] = self._process_params_summary(process_params)
        for key, value in process_params.items():
            context.setdefault(str(key), value)
        context["component_count"] = len(components)
        return context

    @staticmethod
    def _mapping(value: Any) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    @staticmethod
    def _components(
        resolved: Mapping[str, Any], formulation: Mapping[str, Any]
    ) -> list[Mapping[str, Any]]:
        raw = resolved.get("components")
        if raw is None:
            raw = formulation.get("components")
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, Mapping)]

    @staticmethod
    def _formulation_summary(components: Sequence[Mapping[str, Any]]) -> str:
        if not components:
            return "（未提供配方组成）"
        parts: list[str] = []
        for component in components:
            name = ValueFormatter.text(component.get("name")) or "组分"
            role = ValueFormatter.text(component.get("role"))
            role_label = ROLE_LABELS.get(role, role)
            ratio = ValueFormatter.percent(component.get("ratio"))
            detail = "，".join(part for part in (role_label, ratio) if part)
            parts.append(f"{name}（{detail}）" if detail else name)
        return "；".join(parts)

    @staticmethod
    def _process_params_summary(process_params: Mapping[str, Any]) -> str:
        if not process_params:
            return "（未提供工艺参数）"
        return "；".join(
            f"{key}：{ValueFormatter.text(value)}" for key, value in process_params.items()
        )

    def _bill_of_materials(self, context: Mapping[str, Any]) -> list[dict[str, Any]]:
        components = self._components(
            context, self._mapping(context.get("formulation"))
        )
        batch_size = ValueFormatter.number(context.get("batch_size_g"))
        items: list[dict[str, Any]] = []
        for spec in self._body.bill_of_materials:
            if spec.expands_per_component:
                for component in components:
                    component_context = self._component_context(context, component, batch_size)
                    items.append(self._bom_item(spec, component_context))
            else:
                items.append(self._bom_item(spec, context))
        return items

    @staticmethod
    def _component_context(
        base: Mapping[str, Any], component: Mapping[str, Any], batch_size: float | None
    ) -> dict[str, Any]:
        context = dict(base)
        ratio_value = ValueFormatter.number(component.get("ratio"))
        amount: float | None = None
        if ratio_value is not None and batch_size is not None:
            amount = round(ratio_value * batch_size, 2)
        role = ValueFormatter.text(component.get("role"))
        context["component"] = {
            "name": ValueFormatter.text(component.get("name")),
            "role": role,
            "role_label": ROLE_LABELS.get(role, role),
            "ratio": ValueFormatter.text(ratio_value),
            "ratio_percent": ValueFormatter.percent(ratio_value),
            "amount": ValueFormatter.text(amount),
            "unit": DEFAULT_UNIT,
        }
        return context

    @staticmethod
    def _bom_item(spec: BomSpec, context: Mapping[str, Any]) -> dict[str, Any]:
        rendered_ratio = PlaceholderResolver.render(spec.ratio, context)
        rendered_amount = PlaceholderResolver.render(spec.amount, context)
        return {
            "name": PlaceholderResolver.render(spec.name, context),
            "role": PlaceholderResolver.render(spec.role, context),
            "ratio": ValueFormatter.number(rendered_ratio),
            "amount": ValueFormatter.number(rendered_amount),
            "unit": PlaceholderResolver.render(spec.unit, context) or DEFAULT_UNIT,
            "note": PlaceholderResolver.render(spec.note, context),
        }

    @staticmethod
    def _evidence_refs(resolved: Mapping[str, Any]) -> list[str]:
        raw = resolved.get("evidence_refs")
        if not isinstance(raw, list):
            return []
        return [str(item) for item in raw if str(item).strip()]


@dataclass(frozen=True)
class ExperimentTemplate:
    """A versioned, tenant-scoped experiment template; owns its rendering rules."""

    id: UUID
    tenant_id: UUID
    name: str
    description: str
    body: dict[str, Any]
    version: int
    active: bool
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> ExperimentTemplate:
        return cls(
            id=row["id"],
            tenant_id=row["tenant_id"],
            name=row["name"],
            description=row["description"],
            body=dict(row["body"] or {}),
            version=int(row["version"]),
            active=bool(row["active"]),
            created_at=row["created_at"],
        )

    def parsed_body(self) -> TemplateBody:
        return TemplateBody.from_json(self.body)

    def display_name(self) -> str:
        title = self.body.get("title")
        return title.strip() if isinstance(title, str) and title.strip() else self.name

    def to_summary(self) -> TemplateSummary:
        body = self.parsed_body()
        return TemplateSummary(
            template_id=self.name,
            name=body.title,
            description=self.description,
            version=self.version,
            parameters=list(body.parameters),
        )

    def render(self, params: Mapping[str, Any]) -> ExperimentPlanPayload:
        return PlanRenderer(self.parsed_body()).render(
            template_id=self.name,
            template_name=self.display_name(),
            template_version=self.version,
            params=params,
        )

    def to_artifact_card(self, payload: ExperimentPlanPayload) -> ArtifactCard:
        summary = (
            f"{payload.template_name}（v{payload.template_version}），"
            f"含 {len(payload.sections)} 个章节、{len(payload.steps)} 个步骤、"
            f"{len(payload.bill_of_materials)} 项物料"
        )
        return ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLAN,
            title=payload.title,
            summary=summary,
            payload=payload.model_dump(mode="json"),
        )


@dataclass(frozen=True)
class RenderRequest:
    """Validated render_experiment_plan input."""

    ref: TemplateRef
    params: dict[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.ref, TemplateRef):
            raise InvalidTemplateQuery("模板标识不能为空")
        if not isinstance(self.params, dict):
            raise InvalidTemplateQuery("实验方案参数必须是对象")

    @classmethod
    def from_request(cls, template_id: Any, params: Any) -> RenderRequest:
        try:
            parsed = RenderExperimentPlanInput.model_validate(
                {"template_id": template_id, "params": params}
            )
        except ValidationError as exc:
            first = exc.errors()[0]
            location = ".".join(str(part) for part in first.get("loc", ())) or "参数"
            raise InvalidTemplateQuery(
                f"实验方案参数不符合要求：{location} {first.get('msg', '')}".strip()
            ) from exc
        return cls(ref=TemplateRef.parse(parsed.template_id), params=dict(parsed.params))

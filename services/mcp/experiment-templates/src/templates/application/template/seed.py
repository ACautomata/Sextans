from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import yaml

from templates.application.template.model import (
    ExperimentTemplate,
    InvalidTemplateBody,
    TemplateBody,
)

TEMPLATE_NAMESPACE = "sextans:template"
BODY_FIELDS = ("title", "parameters", "sections", "steps", "bill_of_materials")


class InvalidSeedData(ValueError):
    """Raised when bundled template files are malformed."""


@dataclass(frozen=True)
class SeedOutput:
    imported: int
    summary: str


class TemplateDirectoryLoader:
    """Loads versioned YAML template files shipped with the service."""

    def load(self, directory: Path, tenant_id: UUID) -> list[ExperimentTemplate]:
        if not directory.is_dir():
            raise InvalidSeedData(f"模板目录不存在：{directory}")
        files = sorted(directory.rglob("*.yaml")) + sorted(directory.rglob("*.yml"))
        if not files:
            raise InvalidSeedData(f"模板目录中没有模板文件：{directory}")
        now = datetime.now(UTC)
        templates: list[ExperimentTemplate] = []
        seen: set[tuple[str, int]] = set()
        for path in files:
            template = self._load_file(path, tenant_id, now)
            key = (template.name, template.version)
            if key in seen:
                raise InvalidSeedData(f"模板版本重复：{template.name} v{template.version}")
            seen.add(key)
            templates.append(template)
        return templates

    def _load_file(self, path: Path, tenant_id: UUID, now: datetime) -> ExperimentTemplate:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise InvalidSeedData(f"无法读取模板文件 {path}：{exc}") from exc
        if not isinstance(raw, dict):
            raise InvalidSeedData(f"模板文件 {path} 的顶层必须是映射")
        name = raw.get("template_id")
        if not isinstance(name, str) or not name.strip():
            raise InvalidSeedData(f"模板文件 {path} 缺少 template_id")
        name = name.strip()
        version = raw.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise InvalidSeedData(f"模板 {name} 的 version 必须是正整数")
        description = raw.get("description", "")
        if not isinstance(description, str):
            raise InvalidSeedData(f"模板 {name} 的 description 必须是字符串")
        active = raw.get("active", True)
        if not isinstance(active, bool):
            raise InvalidSeedData(f"模板 {name} 的 active 必须是布尔值")
        body: dict[str, Any] = {field: raw.get(field) for field in BODY_FIELDS}
        try:
            TemplateBody.from_json(body)
        except InvalidTemplateBody as exc:
            raise InvalidSeedData(f"模板 {name} v{version} 的 body 无效：{exc}") from exc
        return ExperimentTemplate(
            id=uuid5(NAMESPACE_URL, f"{TEMPLATE_NAMESPACE}:{tenant_id}:{name}:{version}"),
            tenant_id=tenant_id,
            name=name,
            description=description.strip(),
            body=body,
            version=version,
            active=active,
            created_at=now,
        )


TemplateSeedLoader = TemplateDirectoryLoader()


class SeedTemplates:
    """Loads bundled versioned templates into a tenant (idempotent)."""

    def __init__(self, repository: Any) -> None:
        self._repository = repository

    async def execute(self, tenant_id: UUID, directory: Path) -> SeedOutput:
        templates = TemplateSeedLoader.load(directory, tenant_id)
        imported = await self._repository.upsert_templates(tenant_id, templates)
        names = sorted({template.name for template in templates})
        return SeedOutput(
            imported=imported,
            summary=f"已加载 {imported} 个实验模板版本（{len(names)} 个模板：{'、'.join(names)}）",
        )

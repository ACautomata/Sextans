from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from uuid import UUID

from sextans.common import DatabaseUrl

from templates.adapter.db.postgres import PostgresTemplateRepository
from templates.application.template.seed import InvalidSeedData, SeedTemplates
from templates.config import Settings

SEED_DIR = Path(__file__).resolve().parents[1] / "seed" / "templates"


class SeedTemplatesCommand:
    """CLI: load bundled versioned experiment templates (idempotent)."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="加载实验模板库种子数据")
        parser.add_argument("--tenant-id", default=None, help="租户 UUID（默认演示租户）")
        parser.add_argument(
            "--templates-dir", default=str(SEED_DIR), help="版本化模板文件目录"
        )
        parser.add_argument("--database-url", default=None)
        args = parser.parse_args(self._argv)
        settings = Settings.from_env()
        database_url = args.database_url or settings.database_url
        tenant_id = UUID(args.tenant_id or settings.seed_tenant_id)
        try:
            output = asyncio.run(
                self._execute(
                    tenant_id,
                    Path(args.templates_dir),
                    DatabaseUrl.conninfo(database_url, "mcp_templates"),
                )
            )
        except (InvalidSeedData, ValueError) as exc:
            print(f"种子数据加载失败：{exc}")
            return 1
        print(output.summary)
        return 0

    @staticmethod
    async def _execute(tenant_id: UUID, directory: Path, conninfo: str) -> object:
        repository = await PostgresTemplateRepository.connect(conninfo)
        try:
            return await SeedTemplates(repository).execute(tenant_id, directory)
        finally:
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return SeedTemplatesCommand(argv).run()

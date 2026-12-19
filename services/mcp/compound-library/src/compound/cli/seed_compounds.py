from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from uuid import UUID

from sextans_common import DatabaseUrl

from compound.adapter.db.postgres import PostgresCompoundRepository
from compound.adapter.importers.source import FileCompoundReader
from compound.application.compound.source import InvalidCompoundSource
from compound.application.compound.use_case import ImportCompounds
from compound.config import Settings

SEED_FILE = Path(__file__).resolve().parents[1] / "seed" / "compounds.csv"


class SeedCompoundsCommand:
    """CLI: load the bundled seed compounds for a tenant (idempotent)."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="加载化合物库种子数据")
        parser.add_argument("--tenant-id", default=None, help="租户 UUID（默认演示租户）")
        parser.add_argument("--source", default=str(SEED_FILE), help="种子 CSV 文件路径")
        parser.add_argument("--database-url", default=None)
        args = parser.parse_args(self._argv)
        settings = Settings.from_env()
        database_url = args.database_url or settings.database_url
        tenant_id = UUID(args.tenant_id or settings.seed_tenant_id)
        try:
            conninfo = DatabaseUrl.conninfo(database_url, "mcp_compound")
            output = asyncio.run(self._execute(tenant_id, args.source, conninfo))
        except (InvalidCompoundSource, ValueError) as exc:
            print(f"种子数据加载失败：{exc}")
            return 1
        print(output.summary)
        return 0

    @staticmethod
    async def _execute(tenant_id: UUID, source: str, conninfo: str) -> object:
        repository = await PostgresCompoundRepository.connect(conninfo)
        try:
            return await ImportCompounds(repository, FileCompoundReader()).execute(
                tenant_id, source, "csv"
            )
        finally:
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return SeedCompoundsCommand(argv).run()

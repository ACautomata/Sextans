from __future__ import annotations

import argparse
import asyncio
from uuid import UUID

from sextans_common import DatabaseUrl

from compound.adapter.db.postgres import PostgresCompoundRepository
from compound.adapter.importers.source import FileCompoundReader
from compound.application.compound.source import InvalidCompoundSource
from compound.application.compound.use_case import ImportCompounds
from compound.config import Settings


class ImportCompoundsCommand:
    """CLI: import compounds from CSV/Excel into a tenant's compound library."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="导入化合物到化合物库")
        parser.add_argument("--tenant-id", required=True, help="租户 UUID")
        parser.add_argument("--source", required=True, help="CSV 或 Excel 文件路径")
        parser.add_argument("--format", choices=["csv", "xlsx"], default=None)
        parser.add_argument("--database-url", default=None)
        args = parser.parse_args(self._argv)
        settings = Settings.from_env()
        database_url = args.database_url or settings.database_url
        try:
            output = asyncio.run(
                self._execute(
                    UUID(args.tenant_id),
                    args.source,
                    args.format,
                    DatabaseUrl.conninfo(database_url, "mcp_compound"),
                )
            )
        except (InvalidCompoundSource, ValueError) as exc:
            print(f"导入失败：{exc}")
            return 1
        print(output.summary)
        return 0

    @staticmethod
    async def _execute(
        tenant_id: UUID, source: str, format: str | None, conninfo: str
    ) -> object:
        repository = await PostgresCompoundRepository.connect(conninfo)
        try:
            return await ImportCompounds(repository, FileCompoundReader()).execute(
                tenant_id, source, format
            )
        finally:
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return ImportCompoundsCommand(argv).run()

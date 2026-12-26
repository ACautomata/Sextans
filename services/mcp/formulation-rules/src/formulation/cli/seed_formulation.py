from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from uuid import UUID

from sextans.common import DatabaseUrl

from formulation.adapter.db.postgres import PostgresFormulationRepository
from formulation.application.formulation.seed import InvalidSeedData, SeedFormulation
from formulation.config import Settings

SEED_DIR = Path(__file__).resolve().parents[1] / "seed"
RULES_FILE = SEED_DIR / "rules.json"
FORMULATIONS_FILE = SEED_DIR / "formulations.json"


class SeedFormulationCommand:
    """CLI: load bundled formulation rules and historical formulations (idempotent)."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="加载配方规则库种子数据")
        parser.add_argument("--tenant-id", default=None, help="租户 UUID（默认演示租户）")
        parser.add_argument("--rules", default=str(RULES_FILE), help="规则种子 JSON 路径")
        parser.add_argument(
            "--formulations", default=str(FORMULATIONS_FILE), help="历史配方种子 JSON 路径"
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
                    Path(args.rules),
                    Path(args.formulations),
                    DatabaseUrl.conninfo(database_url, "mcp_formulation"),
                )
            )
        except (InvalidSeedData, ValueError) as exc:
            print(f"种子数据加载失败：{exc}")
            return 1
        print(output.summary)
        return 0

    @staticmethod
    async def _execute(
        tenant_id: UUID, rules_path: Path, formulations_path: Path, conninfo: str
    ) -> object:
        repository = await PostgresFormulationRepository.connect(conninfo)
        try:
            return await SeedFormulation(repository).execute(
                tenant_id, rules_path, formulations_path
            )
        finally:
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return SeedFormulationCommand(argv).run()

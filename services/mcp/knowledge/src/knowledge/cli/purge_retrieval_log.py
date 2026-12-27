from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime, timedelta

from sextans.common import DatabaseUrl

from knowledge.adapter.db.postgres import PostgresKnowledgeRepository
from knowledge.config import Settings


class PurgeRetrievalLogCommand:
    """CLI: delete retrieval_log rows older than the retention window (default 90 days)."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="清理过期的检索日志")
        parser.add_argument("--days", type=int, default=None, help="保留天数，默认 90")
        parser.add_argument("--database-url", default=None)
        args = parser.parse_args(self._argv)
        settings = Settings.from_env()
        days = (
            args.days
            if args.days is not None
            else settings.retrieval.retrieval_log_retention_days
        )
        database_url = args.database_url or settings.database_url
        conninfo = DatabaseUrl.conninfo(
            database_url, "mcp_knowledge", include_public=True
        )
        deleted = asyncio.run(self._execute(days, conninfo))
        print(f"已清理 {deleted} 条超过 {days} 天的检索日志")
        return 0

    @staticmethod
    async def _execute(days: int, conninfo: str) -> int:
        repository = await PostgresKnowledgeRepository.connect(conninfo)
        try:
            cutoff = datetime.now(UTC) - timedelta(days=days)
            return await repository.purge_retrieval_log(cutoff)
        finally:
            await repository.close()


def main(argv: list[str] | None = None) -> int:
    return PurgeRetrievalLogCommand(argv).run()

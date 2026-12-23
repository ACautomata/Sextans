from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine, pool


class MigrationEnvironment:
    @staticmethod
    def database_url() -> str:
        url = os.environ.get("MEMORY_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("MEMORY_DATABASE_URL or DATABASE_URL must be set")
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url.removeprefix("postgresql://")
        return url

    @staticmethod
    def run() -> None:
        engine = create_engine(MigrationEnvironment.database_url(), poolclass=pool.NullPool)
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS mcp_memory")
                connection.commit()
                context.configure(
                    connection=connection,
                    target_metadata=None,
                    version_table_schema="mcp_memory",
                )
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            engine.dispose()


MigrationEnvironment.run()

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine, pool


class MigrationEnvironment:
    """Alembic environment: runs migrations against the mcp_formulation schema."""

    @staticmethod
    def database_url() -> str:
        url = os.environ.get("FORMULATION_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError(
                "FORMULATION_DATABASE_URL or DATABASE_URL must be set for migrations"
            )
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url.removeprefix("postgresql://")
        return url

    @staticmethod
    def run() -> None:
        engine = create_engine(MigrationEnvironment.database_url(), poolclass=pool.NullPool)
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS mcp_formulation")
                connection.commit()
                context.configure(
                    connection=connection,
                    target_metadata=None,
                    version_table_schema="mcp_formulation",
                )
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            engine.dispose()


MigrationEnvironment.run()

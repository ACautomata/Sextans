from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine, pool


class MigrationEnvironment:
    def database_url(self) -> str:
        url = os.environ.get("NUMERICS_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("NUMERICS_DATABASE_URL or DATABASE_URL must be set")
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url.removeprefix("postgresql://")
        return url

    def run(self) -> None:
        engine = create_engine(self.database_url(), poolclass=pool.NullPool)
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS mcp_numerics")
                connection.commit()
                context.configure(
                    connection=connection,
                    target_metadata=None,
                    version_table_schema="mcp_numerics",
                )
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            engine.dispose()


MigrationEnvironment().run()

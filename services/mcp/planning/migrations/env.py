from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine, pool


class MigrationEnvironment:
    def database_url(self) -> str:
        url = os.environ.get("PLANNING_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("PLANNING_DATABASE_URL or DATABASE_URL must be set")
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url.removeprefix("postgresql://")
        return url

    def run(self) -> None:
        engine = create_engine(self.database_url(), poolclass=pool.NullPool)
        try:
            with engine.connect() as connection:
                context.configure(
                    connection=connection,
                    target_metadata=None,
                )
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            engine.dispose()


MigrationEnvironment().run()

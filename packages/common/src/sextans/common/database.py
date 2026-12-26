from __future__ import annotations

from urllib.parse import urlparse


class DatabaseUrlParser:
    """Converts a PostgreSQL URL into a libpq conninfo string scoped to one schema."""

    def conninfo(
        self, database_url: str, schema: str, *, include_public: bool = False
    ) -> str:
        parsed = urlparse(database_url)
        search_path = f"{schema},public" if include_public else schema
        return " ".join(
            [
                f"host={parsed.hostname or 'localhost'}",
                f"port={parsed.port or 5432}",
                f"dbname={parsed.path.lstrip('/')}",
                f"user={parsed.username or ''}",
                f"password={parsed.password or ''}",
                f"options='-c search_path={search_path}'",
            ]
        )


DatabaseUrl = DatabaseUrlParser()

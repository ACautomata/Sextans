from __future__ import annotations

import redis
import urllib3
from django.conf import settings
from django.db import connections
from minio import Minio


class ReadinessProbe:
    """Checks control-plane dependencies: PostgreSQL, Redis, and MinIO."""

    @staticmethod
    def checks() -> dict[str, str]:
        return {
            "postgres": ReadinessProbe.postgres_status(),
            "redis": ReadinessProbe.redis_status(),
            "minio": ReadinessProbe.minio_status(),
        }

    @staticmethod
    def postgres_status() -> str:
        try:
            for alias in ("default", "session"):
                with connections[alias].cursor() as cursor:
                    cursor.execute("SELECT 1")
        except Exception:
            return "error"
        return "ok"

    @staticmethod
    def redis_status() -> str:
        try:
            redis.Redis.from_url(settings.REDIS_URL, socket_timeout=2).ping()
        except Exception:
            return "error"
        return "ok"

    @staticmethod
    def minio_status() -> str:
        try:
            client = Minio(
                settings.MINIO_ENDPOINT,
                access_key=settings.MINIO_ACCESS_KEY,
                secret_key=settings.MINIO_SECRET_KEY,
                secure=settings.MINIO_SECURE,
                http_client=urllib3.PoolManager(
                    timeout=urllib3.Timeout(connect=1.0, read=2.0), retries=False
                ),
            )
            client.bucket_exists(settings.MINIO_ARTIFACTS_BUCKET)
        except Exception:
            return "error"
        return "ok"

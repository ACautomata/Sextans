from __future__ import annotations

import hashlib
import io
import logging
from typing import NoReturn

from application.archive.exceptions import RawArchiveUnavailable, RawRecordNotFound
from django.conf import settings
from minio import Minio
from minio.error import S3Error

logger = logging.getLogger(__name__)


class MinioRawArchiveStore:
    """Content-addressed object adapter; completion remains a database decision."""

    def __init__(self, client: Minio, bucket: str) -> None:
        self._client = client
        self._bucket = bucket
        self._ready = False

    @classmethod
    def from_settings(cls) -> MinioRawArchiveStore:
        return cls(
            Minio(
                settings.MINIO_ENDPOINT,
                access_key=settings.MINIO_ACCESS_KEY,
                secret_key=settings.MINIO_SECRET_KEY,
                secure=settings.MINIO_SECURE,
            ),
            settings.MINIO_RAW_ARCHIVE_BUCKET,
        )

    @staticmethod
    def _fail(exc: Exception) -> NoReturn:
        raise RawArchiveUnavailable("raw archive object storage unavailable") from exc

    def _ensure_bucket(self) -> None:
        if self._ready:
            return
        try:
            if not self._client.bucket_exists(self._bucket):
                self._client.make_bucket(self._bucket)
        except Exception as exc:
            self._fail(exc)
        self._ready = True

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self._ensure_bucket()
        try:
            self._client.put_object(
                self._bucket,
                key,
                io.BytesIO(data),
                length=len(data),
                content_type=content_type,
                metadata={"sha256": hashlib.sha256(data).hexdigest()},
            )
        except Exception as exc:
            self._fail(exc)

    def get(self, key: str) -> bytes:
        response = None
        try:
            response = self._client.get_object(self._bucket, key)
            return response.read()
        except S3Error as exc:
            if exc.code == "NoSuchKey":
                raise RawRecordNotFound(key) from exc
            self._fail(exc)
        except RawRecordNotFound:
            raise
        except Exception as exc:
            self._fail(exc)
        finally:
            if response is not None:
                response.close()
                response.release_conn()

    def promote(self, staging_key: str, final_key: str) -> None:
        data = self.get(staging_key)
        self.put(final_key, data, "application/json")

    def discard_staging(self, key: str) -> bool:
        """Remove only the staging copy after its final object and metadata are complete."""
        if not key.startswith("raw-staging/"):
            raise RawArchiveUnavailable("refusing to remove a non-staging archive object")
        try:
            self._client.remove_object(self._bucket, key)
        except Exception as exc:
            # The completed raw object and metadata remain intact; reconciliation
            # reports this staging residue rather than making it publicly visible.
            logger.warning("completed archive staging cleanup failed", exc_info=exc)
            return False
        return True

    def exists(self, key: str) -> bool:
        try:
            self._client.stat_object(self._bucket, key)
            return True
        except S3Error as exc:
            if exc.code == "NoSuchKey":
                return False
            self._fail(exc)
        except Exception as exc:
            self._fail(exc)

    def list_keys(self, prefix: str) -> list[str]:
        try:
            return [
                item.object_name
                for item in self._client.list_objects(self._bucket, prefix=prefix, recursive=True)
            ]
        except Exception as exc:
            self._fail(exc)


class InMemoryRawObjectStore:
    """Executable object-store boundary for interruption and fault tests."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_put = False
        self.fail_get = False

    def put(self, key: str, data: bytes, content_type: str) -> None:
        if self.fail_put:
            raise RawArchiveUnavailable("object upload interrupted")
        self.objects[key] = data

    def get(self, key: str) -> bytes:
        if self.fail_get:
            raise RawArchiveUnavailable("object download interrupted")
        if key not in self.objects:
            raise RawRecordNotFound(key)
        return self.objects[key]

    def promote(self, staging_key: str, final_key: str) -> None:
        if self.fail_put:
            raise RawArchiveUnavailable("object promotion interrupted")
        self.objects[final_key] = self.get(staging_key)

    def discard_staging(self, key: str) -> bool:
        if not key.startswith("raw-staging/"):
            raise RawArchiveUnavailable("refusing to remove a non-staging archive object")
        return self.objects.pop(key, None) is not None

    def exists(self, key: str) -> bool:
        return key in self.objects

    def list_keys(self, prefix: str) -> list[str]:
        return sorted(key for key in self.objects if key.startswith(prefix))

from __future__ import annotations

import io
from typing import NoReturn

from application.artifact.model import ExportNotFound, StorageUnavailable
from application.artifact.storage import ArtifactObjectStore
from django.conf import settings
from minio import Minio
from minio.error import S3Error


class MinioArtifactStore:
    """MinIO-backed object store for exported artifact files (artifacts bucket)."""

    def __init__(self, client: Minio, bucket: str) -> None:
        self._client = client
        self._bucket = bucket
        self._bucket_ready = False

    @classmethod
    def from_settings(cls) -> MinioArtifactStore:
        client = Minio(
            settings.MINIO_ENDPOINT,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            secure=settings.MINIO_SECURE,
        )
        return cls(client, settings.MINIO_ARTIFACTS_BUCKET)

    @property
    def bucket(self) -> str:
        return self._bucket

    def _raise_unavailable(self, exc: Exception) -> NoReturn:
        raise StorageUnavailable("artifact storage unavailable") from exc

    def _ensure_bucket(self) -> None:
        if self._bucket_ready:
            return
        try:
            if not self._client.bucket_exists(self._bucket):
                self._client.make_bucket(self._bucket)
        except Exception as exc:
            self._raise_unavailable(exc)
        self._bucket_ready = True

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self._ensure_bucket()
        try:
            self._client.put_object(
                self._bucket,
                key,
                io.BytesIO(data),
                length=len(data),
                content_type=content_type,
            )
        except Exception as exc:
            self._raise_unavailable(exc)

    def get(self, key: str) -> bytes:
        try:
            response = self._client.get_object(self._bucket, key)
        except S3Error as exc:
            if exc.code == "NoSuchKey":
                raise ExportNotFound(key) from exc
            self._raise_unavailable(exc)
        except Exception as exc:
            self._raise_unavailable(exc)
        try:
            return response.read()
        except Exception as exc:
            self._raise_unavailable(exc)
        finally:
            response.close()
            response.release_conn()

    def exists(self, key: str) -> bool:
        try:
            self._client.stat_object(self._bucket, key)
        except S3Error as exc:
            if exc.code == "NoSuchKey":
                return False
            self._raise_unavailable(exc)
        except Exception as exc:
            self._raise_unavailable(exc)
        return True


__all__ = ["ArtifactObjectStore", "MinioArtifactStore"]

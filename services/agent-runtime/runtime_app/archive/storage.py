from __future__ import annotations

import asyncio
import logging

from minio import Minio

from runtime_app.archive.model import ArchiveUnavailable

logger = logging.getLogger(__name__)


class MinioArchiveObjectStore:
    """S3-compatible staging and final objects; database completion controls visibility."""

    def __init__(self, client: Minio, bucket: str) -> None:
        self._client = client
        self._bucket = bucket
        self._ready = False

    def _ensure_bucket(self) -> None:
        if self._ready:
            return
        if not self._client.bucket_exists(self._bucket):
            self._client.make_bucket(self._bucket)
        self._ready = True

    def put_sync(self, key: str, data: bytes) -> None:
        self._put(key, data, "application/octet-stream")

    def get_sync(self, key: str) -> bytes:
        return self._get(key)

    def remove_sync(self, key: str) -> None:
        self._client.remove_object(self._bucket, key)

    def _put(self, key: str, data: bytes, content_type: str) -> None:
        self._ensure_bucket()
        self._client.put_object(
            self._bucket,
            key,
            __import__("io").BytesIO(data),
            length=len(data),
            content_type=content_type,
        )

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        try:
            await asyncio.to_thread(self._put, key, data, content_type)
        except Exception as exc:
            raise ArchiveUnavailable("archive object staging failed") from exc

    async def get(self, key: str) -> bytes:
        try:
            return await asyncio.to_thread(self._get, key)
        except Exception as exc:
            raise ArchiveUnavailable("archive object retrieval failed") from exc

    def _get(self, key: str) -> bytes:
        response = self._client.get_object(self._bucket, key)
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()

    async def promote(self, staging_key: str, final_key: str) -> None:
        try:
            await asyncio.to_thread(self._promote, staging_key, final_key)
        except Exception as exc:
            raise ArchiveUnavailable("archive object completion failed") from exc

    def _promote(self, staging_key: str, final_key: str) -> None:
        data = self._get(staging_key)
        self._put(final_key, data, "application/json")

    async def discard_staging(self, key: str) -> bool:
        """Remove only the staging copy after its final object and metadata are complete."""
        if not key.startswith("raw-staging/"):
            raise ArchiveUnavailable("refusing to remove a non-staging archive object")
        try:
            await asyncio.to_thread(self.remove_sync, key)
        except Exception as exc:
            # The completed raw object and metadata remain intact; reconciliation
            # reports this staging residue rather than making it publicly visible.
            logger.warning("completed archive staging cleanup failed", exc_info=exc)
            return False
        return True

    def used_bytes(self) -> int:
        return sum(
            item.size or 0
            for item in self._client.list_objects(self._bucket, prefix="raw/", recursive=True)
        )

    async def list_keys(self, prefix: str) -> list[str]:
        try:
            return await asyncio.to_thread(
                lambda: [
                    item.object_name
                    for item in self._client.list_objects(
                        self._bucket, prefix=prefix, recursive=True
                    )
                ]
            )
        except Exception as exc:
            raise ArchiveUnavailable("archive object reconciliation failed") from exc

from __future__ import annotations

import pytest
from adapter.storage.minio import MinioArtifactStore
from application.artifact.model import ExportNotFound, StorageUnavailable
from minio.error import S3Error


class StatFailingClient:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def stat_object(self, bucket: str, key: str):
        raise self._error


class PutFailingClient:
    def bucket_exists(self, bucket: str) -> bool:
        return True

    def put_object(self, *args, **kwargs):
        raise ConnectionError("connection refused")


class GetFailingClient:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def get_object(self, bucket: str, key: str):
        raise self._error


class TestArtifactStorage:
    def test_minio_store_exists_returns_false_only_for_no_such_key(self) -> None:
        missing = S3Error(
            response=None,
            code="NoSuchKey",
            message="Object does not exist",
            resource="/artifacts/key",
            request_id="req-1",
            host_id="host-1",
            bucket_name="artifacts",
            object_name="key",
        )
        store = MinioArtifactStore(StatFailingClient(missing), "artifacts")
        assert store.exists("key") is False

    def test_minio_store_exists_raises_storage_unavailable_on_s3_failure(self) -> None:
        denied = S3Error(
            response=None,
            code="AccessDenied",
            message="Access denied",
            resource="/artifacts/key",
            request_id="req-1",
            host_id="host-1",
            bucket_name="artifacts",
            object_name="key",
        )
        store = MinioArtifactStore(StatFailingClient(denied), "artifacts")
        with pytest.raises(StorageUnavailable):
            store.exists("key")

    def test_minio_store_exists_raises_storage_unavailable_on_connection_failure(self) -> None:
        store = MinioArtifactStore(
            StatFailingClient(ConnectionError("connection refused")), "artifacts"
        )
        with pytest.raises(StorageUnavailable):
            store.exists("key")

    def test_minio_store_put_raises_storage_unavailable_on_connection_failure(self) -> None:
        store = MinioArtifactStore(PutFailingClient(), "artifacts")
        with pytest.raises(StorageUnavailable):
            store.put("key", b"data", "application/pdf")

    def test_minio_store_get_raises_storage_unavailable_on_connection_failure(self) -> None:
        store = MinioArtifactStore(
            GetFailingClient(ConnectionError("connection refused")), "artifacts"
        )
        with pytest.raises(StorageUnavailable):
            store.get("key")

    def test_minio_store_get_maps_no_such_key_to_export_not_found(self) -> None:
        missing = S3Error(
            response=None,
            code="NoSuchKey",
            message="Key does not exist",
            resource="/artifacts/key",
            request_id="req-1",
            host_id="host-1",
            bucket_name="artifacts",
            object_name="key",
        )
        store = MinioArtifactStore(GetFailingClient(missing), "artifacts")
        with pytest.raises(ExportNotFound):
            store.get("key")

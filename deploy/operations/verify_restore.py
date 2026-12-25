"""Verify a sealed MinIO mirror after it has been copied into object storage."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import PurePosixPath

from minio import Minio


class RestoredObjectVerification:
    def __init__(self, client) -> None:
        self._client = client

    def verify(self, manifest: dict) -> dict[str, int]:
        count = 0
        total_bytes = 0
        for entry in manifest["objects"]:
            path = PurePosixPath(str(entry["path"]))
            if len(path.parts) < 3 or path.parts[0] != "minio" or ".." in path.parts:
                raise ValueError(f"invalid sealed object path: {path}")
            bucket, key = path.parts[1], PurePosixPath(*path.parts[2:]).as_posix()
            response = self._client.get_object(bucket, key)
            digest = hashlib.sha256()
            size = 0
            try:
                for chunk in response.stream(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
            finally:
                response.close()
                response.release_conn()
            if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
                raise ValueError(f"restored object differs from sealed manifest: {path}")
            count += 1
            total_bytes += size
        return {"verified_objects": count, "verified_bytes": total_bytes}


def main() -> int:
    with open("/backup/backup-manifest.json", encoding="utf-8") as handle:
        manifest = json.load(handle)
    client = Minio(
        os.environ.get("MINIO_ENDPOINT", "minio:9000"),
        access_key=os.environ["MINIO_ACCESS_KEY"],
        secret_key=os.environ["MINIO_SECRET_KEY"],
        secure=os.environ.get("MINIO_SECURE", "false").lower() == "true",
    )
    result = RestoredObjectVerification(client).verify(manifest)
    print(json.dumps({"status": "verified", **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

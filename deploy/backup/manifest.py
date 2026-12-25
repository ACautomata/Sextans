from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path


class BackupIntegrityError(ValueError):
    pass


class BackupObjectManifest:
    """Checksums every copied object and records the non-transactional DB/object boundary."""

    @classmethod
    def create(
        cls,
        backup_dir: Path,
        *,
        backup_id: str,
        postgres_stop: str,
        postgres_backup_label: str = "",
    ) -> dict[str, object]:
        root = Path(backup_dir)
        objects = []
        for path in sorted((root / "minio").rglob("*")):
            if path.is_file():
                objects.append(
                    {
                        "path": path.relative_to(root).as_posix(),
                        "size": path.stat().st_size,
                        "sha256": cls.digest(path),
                    }
                )
        return {
            "schema_version": "1",
            "backup_id": backup_id,
            "created_at": datetime.now(UTC).isoformat(),
            "postgres_backup_stop": postgres_stop,
            "postgres_backup_label": postgres_backup_label,
            "object_copy_completed_at": datetime.now(UTC).isoformat(),
            "consistency": {
                "postgresql": (
                    "pgBackRest physical backup with WAL archiving; one ACID database boundary"
                ),
                "objects": (
                    "crash-consistent mirror after the PostgreSQL backup stop, "
                    "not a distributed transaction"
                ),
                "boundary": (
                    "Objects accepted before the database stop can be newer than metadata. "
                    "This is not a distributed transaction. Pending/staging objects are "
                    "never complete records. Restore must verify public record hashes "
                    "and reconcile anomalies."
                ),
                "redis": (
                    "Transport is not backed up. Persistent inbox/outbox/operation state "
                    "is authoritative; replay is idempotent."
                ),
                "raw_mutation": (
                    "Backup and restore never update confirmed raw metadata "
                    "or rewrite raw object content."
                ),
            },
            "objects": objects,
        }

    @staticmethod
    def digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @classmethod
    def write(cls, backup_dir: Path, **metadata: str) -> dict[str, object]:
        manifest = cls.create(backup_dir, **metadata)
        (backup_dir / "backup-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return manifest

    @classmethod
    def verify(cls, backup_dir: Path) -> dict[str, object]:
        root = Path(backup_dir)
        path = root / "backup-manifest.json"
        if not path.is_file():
            raise BackupIntegrityError("backup-manifest.json is missing")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest.get("schema_version") != "1":
            raise BackupIntegrityError("unsupported backup manifest version")
        listed = set()
        for entry in manifest.get("objects", []):
            relative = str(entry["path"])
            target = (root / relative).resolve()
            if not target.is_relative_to(root.resolve()) or not target.is_file():
                raise BackupIntegrityError(f"missing backup object: {relative}")
            if target.stat().st_size != entry["size"] or cls.digest(target) != entry["sha256"]:
                raise BackupIntegrityError(f"backup object checksum mismatch: {relative}")
            listed.add(relative)
        actual = {
            item.relative_to(root).as_posix()
            for item in (root / "minio").rglob("*")
            if item.is_file()
        }
        if actual != listed:
            raise BackupIntegrityError("backup object inventory differs from its manifest")
        if not manifest.get("postgres_backup_stop"):
            raise BackupIntegrityError("manifest has no PostgreSQL consistency boundary")
        if not manifest.get("postgres_backup_label"):
            raise BackupIntegrityError("manifest has no exact PostgreSQL backup label")
        return manifest


class BackupManifestCommand:
    def run(self, argv: list[str] | None = None) -> int:
        parser = argparse.ArgumentParser(
            description="Create or verify an immutable Sextans backup manifest"
        )
        parser.add_argument("command", choices=("create", "verify", "show"))
        parser.add_argument("--backup-dir", required=True, type=Path)
        parser.add_argument("--backup-id", default="")
        parser.add_argument("--postgres-stop", default="")
        parser.add_argument("--postgres-backup-label", default="")
        args = parser.parse_args(argv)
        try:
            if args.command == "create":
                if not all(
                    (args.backup_id, args.postgres_stop, args.postgres_backup_label)
                ):
                    raise BackupIntegrityError(
                        "create requires backup id, stop boundary and exact PostgreSQL label"
                    )
                manifest = BackupObjectManifest.write(
                    args.backup_dir,
                    backup_id=args.backup_id,
                    postgres_stop=args.postgres_stop,
                    postgres_backup_label=args.postgres_backup_label,
                )
                print(f"backup manifest sealed with {len(manifest['objects'])} objects")
            else:
                manifest = BackupObjectManifest.verify(args.backup_dir)
                if args.command == "show":
                    print(json.dumps(manifest, ensure_ascii=False))
                else:
                    print(f"backup manifest verified: {manifest['backup_id']}")
            return 0
        except (BackupIntegrityError, KeyError, ValueError, json.JSONDecodeError) as exc:
            print(f"backup manifest validation failed: {exc}")
            return 1


def main(argv: list[str] | None = None) -> int:
    return BackupManifestCommand().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

EXCLUDED_FILES = ("manifest.json", "SHA256SUMS")


class FileChecksum:
    """SHA256 digest and byte size of one file in an offline package."""

    def __init__(self, path: str, sha256: str, size: int) -> None:
        self.path = path
        self.sha256 = sha256
        self.size = size

    @staticmethod
    def digest(path: Path) -> str:
        hasher = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(block)
        return hasher.hexdigest()

    @classmethod
    def compute(cls, path: Path, root: Path) -> FileChecksum:
        return cls(
            path=path.relative_to(root).as_posix(),
            sha256=cls.digest(path),
            size=path.stat().st_size,
        )

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "sha256": self.sha256, "size": self.size}

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> FileChecksum:
        return cls(
            path=str(payload["path"]),
            sha256=str(payload["sha256"]),
            size=int(payload["size"]),
        )


class PackageManifest:
    """Version manifest for an offline delivery package with SHA256 checksums."""

    def __init__(
        self,
        version: str,
        images: list[str],
        files: list[FileChecksum],
        created_at: str | None = None,
        name: str = "sextans-offline",
    ) -> None:
        self.name = name
        self.version = version
        self.created_at = created_at or datetime.now(UTC).isoformat()
        self.images = images
        self.files = files

    @staticmethod
    def is_package_file(path: Path, root: Path) -> bool:
        relative = path.relative_to(root)
        return (
            path.is_file()
            and relative.as_posix() not in EXCLUDED_FILES
            and not path.name.startswith("._")
            and path.suffix != ".pyc"
            and "__pycache__" not in relative.parts
        )

    @classmethod
    def generate(
        cls,
        *,
        version: str,
        images: list[str],
        directory: Path,
        name: str = "sextans-offline",
        created_at: str | None = None,
    ) -> PackageManifest:
        root = Path(directory)
        files = [
            FileChecksum.compute(path, root)
            for path in sorted(root.rglob("*"))
            if cls.is_package_file(path, root)
        ]
        return cls(
            version=version,
            images=images,
            files=files,
            created_at=created_at,
            name=name,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "version": self.version,
            "created_at": self.created_at,
            "images": self.images,
            "files": [entry.to_dict() for entry in self.files],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> PackageManifest:
        return cls(
            version=str(payload["version"]),
            images=[str(image) for image in payload.get("images", [])],
            files=[
                FileChecksum.from_dict(entry)
                for entry in payload.get("files", [])
            ],
            created_at=str(payload.get("created_at", "")),
            name=str(payload.get("name", "sextans-offline")),
        )

    def write(self, path: Path) -> None:
        Path(path).write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: Path) -> PackageManifest:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(payload)

    def verify(self, directory: Path) -> list[str]:
        root = Path(directory)
        problems: list[str] = []
        for entry in self.files:
            target = root / entry.path
            if not target.exists():
                problems.append(f"missing file: {entry.path}")
                continue
            actual = FileChecksum.digest(target)
            if actual != entry.sha256:
                problems.append(
                    f"checksum mismatch: {entry.path} (expected {entry.sha256}, got {actual})"
                )
        listed = {entry.path for entry in self.files}
        actual = {
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file()
            and path.relative_to(root).as_posix() not in EXCLUDED_FILES
        }
        for relative in sorted(actual - listed):
            problems.append(f"unlisted file: {relative}")
        return problems

    def write_checksums(self, path: Path) -> None:
        target = Path(path)
        root = target.parent
        lines = [f"{entry.sha256}  {entry.path}" for entry in self.files]
        manifest_path = root / "manifest.json"
        if manifest_path.exists():
            lines.append(f"{FileChecksum.digest(manifest_path)}  manifest.json")
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")


class ManifestCommand:
    """CLI to generate and verify offline package manifests."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="Sextans offline package manifest")
        subparsers = parser.add_subparsers(dest="command", required=True)
        generate = subparsers.add_parser("generate")
        generate.add_argument("--version", required=True)
        generate.add_argument("--images", required=True)
        generate.add_argument("--directory", required=True)
        generate.add_argument("--name", default="sextans-offline")
        verify = subparsers.add_parser("verify")
        verify.add_argument("--directory", required=True)
        args = parser.parse_args(self._argv)
        directory = Path(args.directory)
        if args.command == "generate":
            images = [image.strip() for image in args.images.split(",") if image.strip()]
            manifest = PackageManifest.generate(
                version=args.version,
                images=images,
                directory=directory,
                name=args.name,
            )
            manifest.write(directory / "manifest.json")
            manifest.write_checksums(directory / "SHA256SUMS")
            print(f"wrote manifest for {manifest.name} {manifest.version}")
            return 0
        manifest_path = directory / "manifest.json"
        if not manifest_path.exists():
            print(f"manifest not found: {manifest_path}")
            return 1
        manifest = PackageManifest.load(manifest_path)
        problems = manifest.verify(directory)
        if problems:
            for problem in problems:
                print(problem)
            return 1
        print(f"verified {len(manifest.files)} files for {manifest.name} {manifest.version}")
        return 0


def main(argv: list[str] | None = None) -> int:
    return ManifestCommand(argv).run()


if __name__ == "__main__":
    raise SystemExit(main())

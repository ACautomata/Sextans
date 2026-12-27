from __future__ import annotations

import json
from pathlib import Path

from offline.manifest import ManifestCommand, PackageManifest


class TestPackageManifest:
    def make_package(self, tmp_path: Path) -> Path:
        package = tmp_path / "sextans-offline-0.1.0"
        package.mkdir()
        (package / "images.tar").write_bytes(b"fake-image-archive")
        (package / "docker-compose.yml").write_text("name: sextans\n", encoding="utf-8")
        (package / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        return package

    def test_manifest_generates_sha256_checksums_for_package_files(self, tmp_path) -> None:
        package = self.make_package(tmp_path)
        manifest = PackageManifest.generate(
            version="0.1.0",
            images=["sextans-web:0.1.0", "sextans-control-plane:0.1.0"],
            directory=package,
            created_at="2026-12-19T00:00:00+00:00",
        )
        paths = {entry.path for entry in manifest.files}
        assert paths == {"images.tar", "docker-compose.yml", "VERSION"}
        images_entry = next(entry for entry in manifest.files if entry.path == "images.tar")
        assert len(images_entry.sha256) == 64
        assert images_entry.size == len(b"fake-image-archive")
        assert manifest.images == ["sextans-web:0.1.0", "sextans-control-plane:0.1.0"]
        assert manifest.version == "0.1.0"

    def test_manifest_write_load_and_verify_roundtrip(self, tmp_path) -> None:
        package = self.make_package(tmp_path)
        manifest = PackageManifest.generate(
            version="0.1.0", images=["sextans-web:0.1.0"], directory=package
        )
        manifest.write(package / "manifest.json")
        manifest.write_checksums(package / "SHA256SUMS")
        loaded = PackageManifest.load(package / "manifest.json")
        assert loaded.version == "0.1.0"
        assert loaded.verify(package) == []
        checksums = (package / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        assert any(line.endswith("  images.tar") for line in checksums)
        assert any(line.endswith("  manifest.json") for line in checksums)

    def test_manifest_verify_detects_tampered_file(self, tmp_path) -> None:
        package = self.make_package(tmp_path)
        manifest = PackageManifest.generate(
            version="0.1.0", images=["sextans-web:0.1.0"], directory=package
        )
        (package / "images.tar").write_bytes(b"tampered")
        problems = manifest.verify(package)
        assert len(problems) == 1
        assert "images.tar" in problems[0]

    def test_manifest_verify_detects_missing_file(self, tmp_path) -> None:
        package = self.make_package(tmp_path)
        manifest = PackageManifest.generate(
            version="0.1.0", images=["sextans-web:0.1.0"], directory=package
        )
        (package / "VERSION").unlink()
        problems = manifest.verify(package)
        assert any("VERSION" in problem for problem in problems)

    def test_manifest_command_generate_and_verify(self, tmp_path, capsys) -> None:
        package = self.make_package(tmp_path)
        code = ManifestCommand(
            [
                "generate",
                "--version",
                "0.1.0",
                "--images",
                "sextans-web:0.1.0,sextans-control-plane:0.1.0",
                "--directory",
                str(package),
            ]
        ).run()
        assert code == 0
        manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["version"] == "0.1.0"
        assert manifest["images"] == ["sextans-web:0.1.0", "sextans-control-plane:0.1.0"]
        assert ManifestCommand(["verify", "--directory", str(package)]).run() == 0
        (package / "images.tar").write_bytes(b"tampered")
        assert ManifestCommand(["verify", "--directory", str(package)]).run() == 1

    def test_manifest_generate_ignores_existing_manifest_and_checksums(self, tmp_path) -> None:
        package = self.make_package(tmp_path)
        (package / "manifest.json").write_text("{}", encoding="utf-8")
        (package / "SHA256SUMS").write_text("old", encoding="utf-8")
        manifest = PackageManifest.generate(
            version="0.1.0", images=["sextans-web:0.1.0"], directory=package
        )
        assert {entry.path for entry in manifest.files} == {
            "images.tar",
            "docker-compose.yml",
            "VERSION",
        }

    def test_manifest_rejects_unlisted_and_platform_metadata_files(self, tmp_path) -> None:
        package = self.make_package(tmp_path)
        manifest = PackageManifest.generate(
            version="0.1.0", images=["sextans-web:0.1.0"], directory=package
        )
        manifest.write(package / "manifest.json")
        (package / "unexpected.txt").write_text("not sealed")
        (package / "._images.tar").write_text("AppleDouble")
        problems = manifest.verify(package)
        assert "unlisted file: unexpected.txt" in problems
        assert "unlisted file: ._images.tar" in problems

    def test_manifest_generate_excludes_platform_metadata_and_python_caches(self, tmp_path) -> None:
        package = self.make_package(tmp_path)
        (package / "._images.tar").write_text("AppleDouble")
        cache = package / "deploy/__pycache__"
        cache.mkdir(parents=True)
        (cache / "module.pyc").write_bytes(b"cache")
        manifest = PackageManifest.generate(
            version="0.1.0", images=[], directory=package
        )
        assert {entry.path for entry in manifest.files} == {
            "images.tar", "docker-compose.yml", "VERSION",
        }

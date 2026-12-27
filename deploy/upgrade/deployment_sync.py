from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from offline.manifest import FileChecksum, PackageManifest

SYNCED_FILES = (
    "docker-compose.yml",
    "VERSION",
    "CHANGELOG.md",
    "README.md",
    ".env.example",
)
SYNCED_DIRECTORIES = ("deploy",)
REQUIRED_FILES = ("docker-compose.yml", "VERSION")
ENV_FILENAME = ".env"
PREVIOUS_DEPLOY_DIRNAME = ".sextans-previous-deploy"
STAGING_PREFIX = ".sextans-sync-"
VERSION_VARIABLE = "SEXTANS_VERSION"


class DeploymentSyncError(Exception):
    """Deployment definitions could not be synchronized without leaving a mixed install."""


@dataclass(frozen=True)
class DeploymentSyncResult:
    """Outcome of one deployment-definition synchronization."""

    version: str
    previous_version: str
    install_dir: Path
    previous_dir: Path


class DeploymentDefinitions:
    """Deployment-definition files selected from an offline package manifest."""

    def __init__(self, manifest: PackageManifest) -> None:
        self._manifest = manifest

    def entries(self) -> list[FileChecksum]:
        selected: list[FileChecksum] = []
        for entry in self._manifest.files:
            top_level = entry.path.split("/", 1)[0]
            if entry.path in SYNCED_FILES or top_level in SYNCED_DIRECTORIES:
                selected.append(entry)
        return selected

    def missing_required(self) -> list[str]:
        present = {entry.path for entry in self.entries()}
        missing = [path for path in REQUIRED_FILES if path not in present]
        if not any(path.startswith("deploy/") for path in present):
            missing.append("deploy/")
        return missing

    def verify(self, package: Path) -> None:
        problems: list[str] = []
        for entry in self.entries():
            source = package / entry.path
            if not source.is_file():
                problems.append(f"missing file: {entry.path}")
                continue
            try:
                digest = FileChecksum.digest(source)
            except OSError as error:
                problems.append(f"unreadable file: {entry.path} ({error})")
                continue
            if digest != entry.sha256:
                problems.append(f"checksum mismatch: {entry.path}")
        if problems:
            raise DeploymentSyncError(
                "package deployment definitions failed manifest verification; "
                "installed files were not changed: " + "; ".join(problems)
            )


class EnvironmentFile:
    """Installed .env: preserves production values and manages only SEXTANS_VERSION."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def read(self) -> str:
        if not self._path.is_file():
            raise DeploymentSyncError(
                f"missing {self._path}: refusing to replace deployment definitions without "
                "the production .env; installed files were not changed; copy and review the "
                "previous version's .env first (see deploy/README.md)"
            )
        return self._path.read_text(encoding="utf-8")

    def with_version(self, content: str, version: str) -> str:
        rendered: list[str] = []
        replaced = False
        for line in content.splitlines(keepends=True):
            if line.startswith(f"{VERSION_VARIABLE}="):
                ending = line[len(line.rstrip("\r\n")) :]
                rendered.append(f"{VERSION_VARIABLE}={version}{ending}")
                replaced = True
            else:
                rendered.append(line)
        if not replaced:
            if rendered and not rendered[-1].endswith(("\n", "\r")):
                rendered[-1] = f"{rendered[-1]}\n"
            rendered.append(f"{VERSION_VARIABLE}={version}\n")
        return "".join(rendered)

    def write_atomic(self, content: str) -> None:
        mode = self._path.stat().st_mode & 0o777 if self._path.exists() else 0o600
        descriptor, temp_name = tempfile.mkstemp(dir=self._path.parent, prefix=".env.")
        temp_path = Path(temp_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, mode)
            os.replace(temp_path, self._path)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise


class DeploymentSync:
    """Synchronizes verified package deployment definitions into a persistent install dir."""

    def __init__(self, package: Path, install_dir: Path) -> None:
        self._package = Path(package).resolve()
        self._install_dir = Path(install_dir).resolve()
        self._environment = EnvironmentFile(self._install_dir / ENV_FILENAME)
        self._previous_dir = self._install_dir / PREVIOUS_DEPLOY_DIRNAME

    def run(self) -> DeploymentSyncResult:
        if not self._install_dir.is_dir():
            raise DeploymentSyncError(f"install directory not found: {self._install_dir}")
        manifest = self._load_manifest()
        definitions = DeploymentDefinitions(manifest)
        missing = definitions.missing_required()
        if missing:
            raise DeploymentSyncError(
                "package manifest is missing deployment definitions; installed files were not "
                "changed: " + ", ".join(missing)
            )
        definitions.verify(self._package)
        version = self._verified_version()
        original_env = self._environment.read()
        rendered_env = self._environment.with_version(original_env, version)
        previous_version = self._installed_version()
        if self._package == self._install_dir:
            self._environment.write_atomic(rendered_env)
            return DeploymentSyncResult(
                version, previous_version, self._install_dir, self._previous_dir
            )
        stage_root = self._stage(definitions)
        try:
            self._commit(stage_root, rendered_env)
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)
        return DeploymentSyncResult(
            version, previous_version, self._install_dir, self._previous_dir
        )

    def _load_manifest(self) -> PackageManifest:
        manifest_path = self._package / "manifest.json"
        if not manifest_path.is_file():
            raise DeploymentSyncError(
                f"manifest not found: {manifest_path}; verify the package before syncing"
            )
        try:
            return PackageManifest.load(manifest_path)
        except (OSError, ValueError, KeyError) as error:
            raise DeploymentSyncError(
                f"cannot read package manifest {manifest_path}: {error}"
            ) from error

    def _verified_version(self) -> str:
        version = (self._package / "VERSION").read_text(encoding="utf-8").strip()
        if not version:
            raise DeploymentSyncError(f"package VERSION file is empty: {self._package / 'VERSION'}")
        return version

    def _installed_version(self) -> str:
        version_file = self._install_dir / "VERSION"
        if not version_file.is_file():
            return "unknown"
        return version_file.read_text(encoding="utf-8").strip() or "unknown"

    def _stage(self, definitions: DeploymentDefinitions) -> Path:
        try:
            stage_root = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=self._install_dir))
        except OSError as error:
            raise DeploymentSyncError(
                f"cannot stage deployment definitions in {self._install_dir}; installed files "
                f"were not changed: {error}"
            ) from error
        try:
            for entry in definitions.entries():
                target = stage_root / entry.path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self._package / entry.path, target)
                if FileChecksum.digest(target) != entry.sha256:
                    raise DeploymentSyncError(f"staged file failed verification: {entry.path}")
        except DeploymentSyncError as error:
            shutil.rmtree(stage_root, ignore_errors=True)
            raise DeploymentSyncError(
                f"{error}; installed files were not changed"
            ) from error
        except OSError as error:
            shutil.rmtree(stage_root, ignore_errors=True)
            raise DeploymentSyncError(
                f"failed to copy deployment definitions; installed files were not changed: {error}"
            ) from error
        return stage_root

    def _swap_targets(self, stage_root: Path) -> list[str]:
        targets = [name for name in SYNCED_DIRECTORIES if (stage_root / name).exists()]
        targets.extend(name for name in SYNCED_FILES if (stage_root / name).exists())
        return targets

    def _commit(self, stage_root: Path, rendered_env: str) -> None:
        targets = self._swap_targets(stage_root)
        moved: list[tuple[str, bool]] = []
        try:
            if self._previous_dir.exists():
                shutil.rmtree(self._previous_dir)
            self._previous_dir.mkdir(parents=True)
            for name in targets:
                installed = self._install_dir / name
                had_previous = installed.exists() or installed.is_symlink()
                if had_previous:
                    os.replace(installed, self._previous_dir / name)
                moved.append((name, had_previous))
            for name in targets:
                os.replace(stage_root / name, self._install_dir / name)
        except OSError as error:
            self._restore_previous(targets, moved)
            raise DeploymentSyncError(
                f"failed to replace deployment definitions; previous definitions restored: {error}"
            ) from error
        try:
            self._environment.write_atomic(rendered_env)
        except OSError as error:
            self._restore_previous(targets, moved)
            raise DeploymentSyncError(
                "failed to update SEXTANS_VERSION in .env; previous deployment definitions "
                f"restored: {error}"
            ) from error

    def _restore_previous(self, targets: list[str], moved: list[tuple[str, bool]]) -> None:
        restored = {name for name, _ in moved}
        for name in targets:
            if name not in restored:
                continue
            installed = self._install_dir / name
            if installed.is_dir() and not installed.is_symlink():
                shutil.rmtree(installed, ignore_errors=True)
            elif installed.exists() or installed.is_symlink():
                installed.unlink(missing_ok=True)
        for name, had_previous in reversed(moved):
            previous = self._previous_dir / name
            if had_previous and previous.exists():
                os.replace(previous, self._install_dir / name)
        if self._previous_dir.exists() and not any(self._previous_dir.iterdir()):
            self._previous_dir.rmdir()


class SyncCommand:
    """CLI that synchronizes verified offline-package deployment definitions."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(
            description="Synchronize verified offline-package deployment definitions"
        )
        parser.add_argument("--package", required=True)
        parser.add_argument("--install-dir", required=True)
        args = parser.parse_args(self._argv)
        try:
            result = DeploymentSync(Path(args.package), Path(args.install_dir)).run()
        except DeploymentSyncError as error:
            print(f"deploy sync failed: {error}", file=sys.stderr)
            return 1
        print(
            f"synced deployment definitions {result.version} into {result.install_dir} "
            f"(previous {result.previous_version} saved in {result.previous_dir})"
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    return SyncCommand(argv).run()


if __name__ == "__main__":
    raise SystemExit(main())

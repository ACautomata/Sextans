from __future__ import annotations

import argparse
import re
from functools import total_ordering
from pathlib import Path

SEMVER_PATTERN = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$"
)


@total_ordering
class SemanticVersion:
    """Semantic version (semver 2.0.0) with ordering that ignores build metadata."""

    def __init__(
        self,
        major: int,
        minor: int,
        patch: int,
        prerelease: str = "",
        build: str = "",
    ) -> None:
        self._major = major
        self._minor = minor
        self._patch = patch
        self._prerelease = prerelease
        self._build = build

    @classmethod
    def parse(cls, text: str) -> SemanticVersion:
        match = SEMVER_PATTERN.match(text.strip())
        if match is None:
            raise ValueError(f"invalid semantic version: {text!r}")
        return cls(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            match.group(4) or "",
            match.group(5) or "",
        )

    @property
    def prerelease(self) -> str:
        return self._prerelease

    def _ordering_key(self) -> tuple:
        prerelease_key: tuple = ()
        if self._prerelease:
            parts: list[tuple[int, object]] = []
            for identifier in self._prerelease.split("."):
                if identifier.isdigit():
                    parts.append((0, int(identifier)))
                else:
                    parts.append((1, identifier))
            prerelease_key = tuple(parts)
        return (
            self._major,
            self._minor,
            self._patch,
            0 if self._prerelease else 1,
            prerelease_key,
        )

    def __str__(self) -> str:
        text = f"{self._major}.{self._minor}.{self._patch}"
        if self._prerelease:
            text += f"-{self._prerelease}"
        if self._build:
            text += f"+{self._build}"
        return text

    def __repr__(self) -> str:
        return f"SemanticVersion({str(self)!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemanticVersion):
            return NotImplemented
        return self._ordering_key() == other._ordering_key()

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemanticVersion):
            return NotImplemented
        return self._ordering_key() < other._ordering_key()

    def __hash__(self) -> int:
        return hash(self._ordering_key())


class VersionFile:
    """Reads and writes the repository VERSION file."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def read(self) -> SemanticVersion:
        if not self._path.exists():
            raise FileNotFoundError(f"version file not found: {self._path}")
        return SemanticVersion.parse(self._path.read_text(encoding="utf-8"))

    def write(self, version: SemanticVersion) -> None:
        self._path.write_text(f"{version}\n", encoding="utf-8")


class Changelog:
    """Checks that a CHANGELOG.md contains an entry for a version."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def has_version(self, version: SemanticVersion) -> bool:
        if not self._path.exists():
            return False
        pattern = re.compile(
            rf"^##\s+\[{re.escape(str(version))}\]", re.MULTILINE
        )
        return pattern.search(self._path.read_text(encoding="utf-8")) is not None


class VersionCommand:
    """CLI for semver comparison and changelog checks used by upgrade scripts."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="Sextans version utilities")
        subparsers = parser.add_subparsers(dest="command", required=True)
        compare = subparsers.add_parser("compare", help="exit 0 when target > current")
        compare.add_argument("current")
        compare.add_argument("target")
        changelog = subparsers.add_parser(
            "check-changelog", help="exit 0 when CHANGELOG has the version"
        )
        changelog.add_argument("version")
        changelog.add_argument("changelog", nargs="?", default="CHANGELOG.md")
        args = parser.parse_args(self._argv)
        if args.command == "compare":
            current = SemanticVersion.parse(args.current)
            target = SemanticVersion.parse(args.target)
            if target > current:
                print(f"{current} -> {target}: upgrade allowed")
                return 0
            print(f"{current} -> {target}: target must be greater than current")
            return 1
        version = SemanticVersion.parse(args.version)
        if Changelog(Path(args.changelog)).has_version(version):
            print(f"CHANGELOG contains {version}")
            return 0
        print(f"CHANGELOG is missing an entry for {version}")
        return 1


def main(argv: list[str] | None = None) -> int:
    return VersionCommand(argv).run()


if __name__ == "__main__":
    raise SystemExit(main())

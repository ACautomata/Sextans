from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

DEFAULT_KEEP_COUNT = 3
DEFAULT_KEEP_DAYS = 30
SNAPSHOT_NAME_PATTERN = re.compile(r"^\d{8}T\d{6}Z$")
WRITING_MARKERS = (".in-progress", ".lock")


class SnapshotRetentionError(ValueError):
    """Raised when the snapshot retention configuration or root is unsafe."""


class SnapshotRetentionPolicy:
    """Retain snapshots that are among the newest count or younger than the retention days."""

    def __init__(
        self,
        keep_count: int = DEFAULT_KEEP_COUNT,
        keep_days: int = DEFAULT_KEEP_DAYS,
    ) -> None:
        self.keep_count = keep_count
        self.keep_days = keep_days
        self.validate()

    def validate(self) -> None:
        if (
            isinstance(self.keep_count, bool)
            or not isinstance(self.keep_count, int)
            or self.keep_count < 0
        ):
            raise SnapshotRetentionError(
                f"invalid retention count: {self.keep_count!r} "
                "(expected a non-negative integer)"
            )
        if (
            isinstance(self.keep_days, bool)
            or not isinstance(self.keep_days, int)
            or self.keep_days < 0
        ):
            raise SnapshotRetentionError(
                f"invalid retention days: {self.keep_days!r} "
                "(expected a non-negative integer)"
            )

    def should_retain(self, *, rank: int, age: timedelta) -> bool:
        return rank < self.keep_count or age < timedelta(days=self.keep_days)


@dataclass(frozen=True)
class SnapshotPrunePlan:
    removable: tuple[Path, ...] = ()
    retained: tuple[Path, ...] = ()


class SnapshotPruner:
    """Plans and applies snapshot deletion strictly inside the snapshot root."""

    def __init__(
        self,
        snapshot_parent: str | Path,
        policy: SnapshotRetentionPolicy,
        keep_dir: str | Path | None = None,
    ) -> None:
        raw = str(snapshot_parent).strip()
        if not raw:
            raise SnapshotRetentionError("invalid snapshot root: path must not be empty")
        root = Path(raw).expanduser()
        resolved_root = root.resolve()
        if resolved_root == Path(resolved_root.anchor):
            raise SnapshotRetentionError(
                f"invalid snapshot root: refusing to clean filesystem root {resolved_root}"
            )
        if root.exists() and not root.is_dir():
            raise SnapshotRetentionError(
                f"invalid snapshot root: {root} is not a directory"
            )
        self._root = root
        self._resolved_root = resolved_root
        self._policy = policy
        keep_text = str(keep_dir).strip() if keep_dir is not None else ""
        self._keep_dir = Path(keep_text).expanduser().resolve() if keep_text else None

    def plan(self, now: datetime | None = None) -> SnapshotPrunePlan:
        moment = self.moment(now)
        if not self._root.exists():
            return SnapshotPrunePlan()
        if not self._root.is_dir():
            raise SnapshotRetentionError(
                f"invalid snapshot root: {self._root} is not a directory"
            )
        retained: list[Path] = []
        candidates: list[tuple[datetime, Path]] = []
        try:
            entries = sorted(self._root.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            raise SnapshotRetentionError(
                f"failed to list snapshot root {self._root}: {exc}"
            ) from exc
        for entry in entries:
            if not SNAPSHOT_NAME_PATTERN.match(entry.name):
                continue
            created = self.snapshot_time(entry.name)
            if created is None:
                retained.append(entry)
                continue
            if entry.is_symlink() or not entry.is_dir():
                retained.append(entry)
                continue
            resolved_entry = entry.resolve()
            if (
                resolved_entry.parent != self._resolved_root
                or not resolved_entry.is_relative_to(self._resolved_root)
            ):
                retained.append(entry)
                continue
            if self.is_protected(entry, resolved_entry) or not self.is_complete(entry):
                retained.append(entry)
                continue
            candidates.append((created, entry))
        candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)
        removable: list[Path] = []
        for rank, (created, entry) in enumerate(candidates):
            age = moment - created
            if self._policy.should_retain(rank=rank, age=age):
                retained.append(entry)
            else:
                removable.append(entry)
        removable.sort(key=lambda path: path.name)
        retained.sort(key=lambda path: path.name)
        return SnapshotPrunePlan(removable=tuple(removable), retained=tuple(retained))

    def prune(
        self,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> SnapshotPrunePlan:
        plan = self.plan(now)
        if dry_run:
            return plan
        for target in plan.removable:
            self.remove(target)
        return plan

    def remove(self, target: Path) -> None:
        if target.is_symlink() or not target.is_dir():
            raise SnapshotRetentionError(
                f"refusing to remove non-directory or symlink snapshot {target}"
            )
        if target.parent.resolve() != self._resolved_root:
            raise SnapshotRetentionError(
                f"refusing to remove snapshot outside snapshot root: {target}"
            )
        resolved = target.resolve()
        if (
            resolved.parent != self._resolved_root
            or not resolved.is_relative_to(self._resolved_root)
            or self.snapshot_time(target.name) is None
        ):
            raise SnapshotRetentionError(
                f"refusing to remove snapshot outside snapshot root: {target}"
            )
        try:
            shutil.rmtree(target)
        except OSError as exc:
            raise SnapshotRetentionError(
                f"failed to remove snapshot {target}: {exc}"
            ) from exc

    def moment(self, now: datetime | None) -> datetime:
        if now is None:
            return datetime.now(UTC)
        if now.tzinfo is None:
            return now.replace(tzinfo=UTC)
        return now.astimezone(UTC)

    def snapshot_time(self, name: str) -> datetime | None:
        try:
            return datetime.strptime(name, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            return None

    def is_complete(self, entry: Path) -> bool:
        archive = entry / "pgdata.tar.gz"
        try:
            return (
                archive.is_file()
                and not archive.is_symlink()
                and archive.stat().st_size > 0
            )
        except OSError:
            return False

    def is_protected(self, entry: Path, resolved_entry: Path) -> bool:
        if self._keep_dir is not None and resolved_entry == self._keep_dir:
            return True
        if (entry / ".keep").exists():
            return True
        try:
            for child in entry.iterdir():
                if child.name.endswith(".partial") or child.name in WRITING_MARKERS:
                    return True
        except OSError:
            return True
        return False


class SnapshotPruneCommand:
    """CLI wrapper used by restore.sh and operators to apply snapshot retention."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def parse_non_negative(self, label: str, value: str) -> int:
        text = str(value).strip()
        if not text or not text.isdigit():
            raise SnapshotRetentionError(
                f"invalid {label}: {value!r} (expected a non-negative integer)"
            )
        return int(text)

    def run(self) -> int:
        parser = argparse.ArgumentParser(
            prog="prune_snapshots.py",
            description=(
                "Apply the restore snapshot retention policy inside the snapshot root. "
                "Snapshots in use, marked with .keep, incomplete or being written "
                "are never removed."
            ),
        )
        parser.add_argument("command", choices=("prune",))
        parser.add_argument(
            "--snapshot-parent",
            default=os.environ.get("SNAPSHOT_PARENT", "./restore-snapshots"),
        )
        parser.add_argument("--keep-dir", default="")
        parser.add_argument(
            "--retention-count",
            default=os.environ.get("SNAPSHOT_RETENTION_COUNT", str(DEFAULT_KEEP_COUNT)),
        )
        parser.add_argument(
            "--retention-days",
            default=os.environ.get("SNAPSHOT_RETENTION_DAYS", str(DEFAULT_KEEP_DAYS)),
        )
        parser.add_argument("--dry-run", action="store_true")
        args = parser.parse_args(self._argv)
        try:
            policy = SnapshotRetentionPolicy(
                keep_count=self.parse_non_negative("retention count", args.retention_count),
                keep_days=self.parse_non_negative("retention days", args.retention_days),
            )
            pruner = SnapshotPruner(
                args.snapshot_parent,
                policy,
                keep_dir=args.keep_dir or None,
            )
            plan = pruner.prune(dry_run=args.dry_run)
        except (SnapshotRetentionError, OSError) as exc:
            print(f"snapshot retention failed: {exc}", file=sys.stderr)
            return 1
        verb = "would remove" if args.dry_run else "removed"
        for path in plan.removable:
            print(f"{verb} snapshot {path}")
        for path in plan.retained:
            print(f"kept snapshot {path}")
        if args.dry_run:
            print(
                f"snapshot retention: would remove {len(plan.removable)}, "
                f"keep {len(plan.retained)}"
            )
        else:
            print(
                f"snapshot retention: removed {len(plan.removable)}, "
                f"kept {len(plan.retained)}"
            )
        return 0


def main(argv: list[str] | None = None) -> int:
    return SnapshotPruneCommand(argv).run()


if __name__ == "__main__":
    raise SystemExit(main())

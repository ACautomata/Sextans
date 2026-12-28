"""Offline packaging and host installation of draft sandbox materials.

Uses only the Python standard library so it runs under system ``python3``
during air-gapped installation without importing the runtime environment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MATERIALS_DIR = REPO_ROOT / "deploy/sandbox/dist"
MATERIALS_SUBDIR = "sandbox-materials"
MANIFEST_NAME = "sandbox-materials.json"
CHECKSUMS_NAME = "SHA256SUMS"

RUNSC_REL = "bin/runsc"
ROOTFS_REL = "gvisor/rootfs.tar.gz"
MSB_REL = "microsandbox/sandbox-image.tar"


class SandboxMaterialError(Exception):
    """Raised when sandbox material verification or installation fails closed."""


class SandboxMaterialPackage:
    """Stages offline sandbox archives and installs them after SHA-256 checks."""

    def stage(self, args: argparse.Namespace) -> int:
        package_dir = Path(args.package_dir)
        mat_dir = package_dir / MATERIALS_SUBDIR
        if args.dry_run:
            self._print_stage_plan(mat_dir, args.image_ref)
            return 0

        sources = {
            "runsc": self._source(
                args.runsc, "DRAFT_RUNSC_BINARY", DEFAULT_MATERIALS_DIR / "runsc"
            ),
            "rootfs_archive": self._source(
                args.rootfs_archive,
                "DRAFT_GVISOR_ROOTFS_ARCHIVE",
                DEFAULT_MATERIALS_DIR / "rootfs.tar.gz",
            ),
            "msb_archive": self._source(
                args.msb_archive,
                "DRAFT_MSB_OCI_ARCHIVE",
                DEFAULT_MATERIALS_DIR / "sandbox-image.tar",
            ),
        }
        expected_runsc = args.runsc_sha256 or os.environ.get("DRAFT_RUNSC_SHA256", "")
        mat_dir.mkdir(parents=True, exist_ok=True)

        rel_paths = {"runsc": RUNSC_REL, "rootfs_archive": ROOTFS_REL, "msb_archive": MSB_REL}
        materials: dict[str, dict[str, Any]] = {}
        checksum_lines: list[str] = []
        for key, source in sources.items():
            if source is None or not source.is_file():
                materials[key] = {"bundled": False, "path": None, "sha256": None, "size": 0}
                print(f"构建机未提供物料 {key}，清单中记为未随包附带（可通过环境变量补齐）")
                continue
            rel = rel_paths[key]
            dest = mat_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            digest = self._digest(dest)
            if key == "runsc":
                os.chmod(dest, 0o755)
                if expected_runsc and digest != expected_runsc.lower():
                    raise SandboxMaterialError(
                        "沙箱解释器二进制哈希与固定值不一致，已终止打包"
                    )
            size = dest.stat().st_size
            materials[key] = {"bundled": True, "path": rel, "sha256": digest, "size": size}
            checksum_lines.append(f"{digest}  {rel}")

        manifest = {
            "schema_version": 1,
            "image_ref": args.image_ref or os.environ.get("DRAFT_SANDBOX_IMAGE", ""),
            "checksums_file": CHECKSUMS_NAME,
            "materials": materials,
        }
        (mat_dir / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (mat_dir / CHECKSUMS_NAME).write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
        print(f"草稿沙箱物料清单已生成：{mat_dir / MANIFEST_NAME}")
        return 0

    def install(self, args: argparse.Namespace) -> int:
        target_dir = Path(args.install_dir)
        if args.dry_run:
            self._print_install_plan(Path(args.package_dir), target_dir)
            return 0

        mat_dir = Path(args.package_dir) / MATERIALS_SUBDIR
        if not mat_dir.is_dir():
            print("离线包未附带草稿沙箱物料目录，跳过沙箱物料安装（不影响其他服务）")
            return 0

        manifest_path = mat_dir / MANIFEST_NAME
        if not manifest_path.is_file():
            raise SandboxMaterialError("沙箱物料清单缺失，已终止安装")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        materials = manifest.get("materials", {})
        if not isinstance(materials, dict):
            raise SandboxMaterialError("沙箱物料清单格式无效")

        listed = self._read_checksums(mat_dir / CHECKSUMS_NAME)
        verified: dict[str, Path] = {}
        for key in ("runsc", "rootfs_archive", "msb_archive"):
            entry = materials.get(key) or {}
            if not entry.get("bundled"):
                continue
            rel = self._safe_rel(str(entry.get("path") or ""))
            expected = str(entry.get("sha256") or "").lower()
            if len(expected) != 64 or listed.get(rel) != expected:
                raise SandboxMaterialError(f"沙箱物料 {key} 的校验清单记录不一致")
            file_path = (mat_dir / rel).resolve()
            if not file_path.is_relative_to(mat_dir.resolve()) or not file_path.is_file():
                raise SandboxMaterialError(f"沙箱物料 {key} 文件不存在或路径越界")
            if self._digest(file_path) != expected:
                raise SandboxMaterialError(f"沙箱物料 {key} 的 SHA-256 校验未通过")
            verified[key] = Path(mat_dir / rel)

        extra_runsc_pin = os.environ.get("DRAFT_RUNSC_SHA256", "").strip().lower()
        current_runsc = self._digest(verified["runsc"]) if "runsc" in verified else ""
        if extra_runsc_pin and current_runsc and current_runsc != extra_runsc_pin:
            raise SandboxMaterialError("沙箱解释器与当前指定固定哈希不符")

        if "runsc" in verified:
            self._install_runsc(verified["runsc"], target_dir / "sandbox/bin/runsc")
        if "rootfs_archive" in verified:
            self._extract_rootfs(verified["rootfs_archive"], target_dir / "sandbox/rootfs")
        if "msb_archive" in verified:
            self._load_msb(
                verified["msb_archive"], str(manifest.get("image_ref") or ""), args.msb_bin
            )

        print(f"草稿沙箱物料处理完成，安装位置：{target_dir / 'sandbox'}")
        return 0

    @staticmethod
    def _source(explicit: str, env_name: str, default: Path) -> Path | None:
        raw = explicit.strip() or os.environ.get(env_name, "").strip()
        path = Path(raw) if raw else default
        return path if path.is_file() else None

    @staticmethod
    def _digest(path: Path) -> str:
        hasher = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(block)
        return hasher.hexdigest()

    @staticmethod
    def _safe_rel(rel: str) -> str:
        if (
            not rel
            or rel.startswith("/")
            or "\\" in rel
            or "\x00" in rel
            or ".." in rel.split("/")
        ):
            raise SandboxMaterialError("沙箱物料清单包含非法相对路径")
        return rel

    @staticmethod
    def _read_checksums(path: Path) -> dict[str, str]:
        if not path.is_file():
            raise SandboxMaterialError("沙箱物料缺少 SHA256 校验清单")
        result: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            parts = line.split(None, 1)
            if len(parts) != 2:
                raise SandboxMaterialError("沙箱物料校验清单格式无效")
            result[parts[1].lstrip("*").strip()] = parts[0].lower()
        return result

    def _install_runsc(self, source: Path, dest: Path) -> None:
        expected = self._digest(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        shutil.copyfile(source, tmp)
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
        if self._digest(dest) != expected or not (dest.stat().st_mode & 0o111):
            raise SandboxMaterialError("沙箱解释器安装后校验或执行权限检查未通过")
        os.chmod(dest.parent, 0o755)
        print(f"已离线落盘沙箱解释器：{dest}（可执行权限已核验）")

    def _extract_rootfs(self, archive_path: Path, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        try:
            with tarfile.open(archive_path, "r:*") as archive:
                members = []
                for member in archive.getmembers():
                    self._safe_rel(member.name)
                    if member.ischr() or member.isblk() or member.isfifo():
                        raise SandboxMaterialError("根文件系统归档包含非法设备节点")
                    members.append(member)
                archive.extractall(dest, members=members, filter="data")
        except (tarfile.TarError, ValueError) as exc:
            raise SandboxMaterialError(f"沙箱根文件系统解压被拒绝：{exc}") from exc
        print(f"已离线展开沙箱根文件系统：{dest}")

    def _load_msb(self, archive_path: Path, image_ref: str, msb_bin_arg: str) -> None:
        msb_bin = self._find_msb(msb_bin_arg)
        if msb_bin is None:
            print("未找到本机沙箱虚拟机管理工具，宿主缺少对应运行能力，跳过镜像装载，绝不联网下载")
            return
        if sys.platform == "linux" and not Path("/dev/kvm").exists():
            print("宿主缺少 KVM 虚拟化设备，当前能力不足以运行沙箱虚拟机，跳过镜像装载且不联网下载")
            return
        try:
            probe = subprocess.run(
                [msb_bin, "doctor"], capture_output=True, text=True, timeout=30, check=False
            )
        except (OSError, subprocess.SubprocessError):
            probe = None
        if probe is None or probe.returncode != 0:
            print("宿主沙箱虚拟机环境自检未通过（缺少运行能力），跳过镜像离线装载，绝不联网下载")
            return

        argv = [msb_bin, "load", "-i", str(archive_path)]
        if image_ref:
            argv.extend(["-t", image_ref])
        try:
            loaded = subprocess.run(argv, capture_output=True, text=True, timeout=600, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SandboxMaterialError(f"沙箱镜像离线装载执行异常：{exc}") from exc
        if loaded.returncode != 0:
            raise SandboxMaterialError("沙箱镜像离线装载失败，未进行任何联网拉取")
        print("已通过离线方式装载沙箱虚拟机镜像物料（未访问网络）")

    @staticmethod
    def _find_msb(explicit: str) -> str | None:
        raw = explicit.strip() or os.environ.get("MSB_BIN", "").strip()
        if raw:
            return raw if Path(raw).is_file() else None
        found = shutil.which("msb")
        if found:
            return found
        for base in (Path.cwd(), REPO_ROOT):
            for candidate in sorted(
                base.glob(".venv/lib/python*/site-packages/microsandbox/_bundled/bin/msb")
            ):
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
        return None

    @staticmethod
    def _print_stage_plan(mat_dir: Path, image_ref: str) -> None:
        print(
            f"[dry-run] python3 deploy/offline/sandbox_materials.py "
            f"stage --package-dir {mat_dir.parent}"
        )
        print(f"[dry-run] 准备草稿沙箱物料目录 {mat_dir}")
        print("[dry-run] 收集固定版本 runsc 二进制、根文件系统归档与 msb 镜像物料")
        print(f"[dry-run] 草稿镜像引用：{image_ref}")
        print(f"[dry-run] 生成 {CHECKSUMS_NAME} 与 {MANIFEST_NAME}（逐文件 SHA-256）")
        print("[dry-run] 物料随后纳入离线包总清单校验，安装时经 msb load 离线装载")

    @staticmethod
    def _print_install_plan(package_dir: Path, target_dir: Path) -> None:
        print(
            f"[dry-run] python3 deploy/offline/sandbox_materials.py "
            f"install --package-dir {package_dir} --install-dir {target_dir}"
        )
        mat_dir = package_dir / MATERIALS_SUBDIR
        print(f"[dry-run] 核对沙箱物料 {mat_dir / CHECKSUMS_NAME} 的 SHA-256 哈希")
        print(f"[dry-run] 同时核对 {mat_dir / MANIFEST_NAME} 记录")
        runsc_dest = target_dir / "sandbox/bin/runsc"
        print(f"[dry-run] 校验通过后安装 runsc 至 {runsc_dest}（0755 可执行权限）")
        print(f"[dry-run] 安全展开根文件系统归档至 {target_dir / 'sandbox/rootfs'}")
        print("[dry-run] 按宿主能力检测执行 msb load -i <镜像归档>（目录不存在时跳过）")
        print("[dry-run] 缺宿主能力时仅给出中文提示，全程不联网下载或拉取物料")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="草稿沙箱离线物料打包与安装")
    subparsers = parser.add_subparsers(dest="command", required=True)

    stage = subparsers.add_parser("stage")
    stage.add_argument("--package-dir", required=True)
    stage.add_argument("--runsc", default="")
    stage.add_argument("--rootfs-archive", default="")
    stage.add_argument("--msb-archive", default="")
    stage.add_argument("--image-ref", default="")
    stage.add_argument("--runsc-sha256", default="")
    stage.add_argument("--dry-run", action="store_true")

    install = subparsers.add_parser("install")
    install.add_argument("--package-dir", required=True)
    install.add_argument("--install-dir", required=True)
    install.add_argument("--msb-bin", default="")
    install.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    bundle = SandboxMaterialPackage()
    try:
        if args.command == "stage":
            return bundle.stage(args)
        return bundle.install(args)
    except (SandboxMaterialError, OSError, ValueError) as exc:
        print(f"草稿沙箱物料处理失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

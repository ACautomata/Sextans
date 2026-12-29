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
REQUIRED_KEYS = ("runsc", "rootfs_archive", "msb_archive")
CONTAINER_RUNSC_PATH = "/opt/sextans-sandbox/bin/runsc"
CONTAINER_ROOTFS_PATH = "/opt/sextans-sandbox/rootfs"
CONTAINER_MSB_HOME = "/var/lib/sextans/msb-home"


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
        expected_runsc = args.runsc_sha256.strip().lower() or os.environ.get(
            "DRAFT_RUNSC_SHA256", ""
        ).strip().lower()
        missing = [
            key
            for key, source in sources.items()
            if source is None or not source.is_file()
        ]
        if missing:
            raise SandboxMaterialError(
                f"构建机缺少必需草稿沙箱物料：{', '.join(missing)}；"
                "已拒绝打包（不以 bundled=false 降级）"
            )
        if expected_runsc and self._digest(Path(sources["runsc"])) != expected_runsc:
            raise SandboxMaterialError("沙箱解释器二进制哈希与固定值不一致，已终止打包")

        image_ref = (
            args.image_ref.strip()
            or os.environ.get("DRAFT_SANDBOX_IMAGE", "").strip()
            or f"sextans-numerics:{os.environ.get('SEXTANS_VERSION', '0.1.0').strip() or '0.1.0'}"
        )
        mat_dir.mkdir(parents=True, exist_ok=True)
        rel_paths = {"runsc": RUNSC_REL, "rootfs_archive": ROOTFS_REL, "msb_archive": MSB_REL}
        materials: dict[str, dict[str, Any]] = {}
        checksum_lines: list[str] = []
        for key in REQUIRED_KEYS:
            source = sources[key]
            assert source is not None
            rel = rel_paths[key]
            dest = mat_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            digest = self._digest(dest)
            if key == "runsc":
                os.chmod(dest, 0o755)
            size = dest.stat().st_size
            materials[key] = {"bundled": True, "path": rel, "sha256": digest, "size": size}
            checksum_lines.append(f"{digest}  {rel}")

        manifest = {
            "schema_version": 1,
            "image_ref": image_ref,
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
            raise SandboxMaterialError(
                f"离线包缺少草稿沙箱物料目录 {mat_dir}，已终止安装（不静默跳过物料）"
            )

        manifest_path = mat_dir / MANIFEST_NAME
        if not manifest_path.is_file():
            raise SandboxMaterialError("沙箱物料清单缺失，已终止安装")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise SandboxMaterialError("沙箱物料清单格式无效")
        materials = manifest.get("materials", {})
        if not isinstance(materials, dict):
            raise SandboxMaterialError("沙箱物料清单格式无效")
        image_ref = str(manifest.get("image_ref") or "").strip()
        if not image_ref:
            raise SandboxMaterialError(
                "沙箱物料清单缺少固定镜像引用 image_ref，无法保证镜像标签闭环"
            )

        listed = self._read_checksums(mat_dir / CHECKSUMS_NAME)
        verified: dict[str, Path] = {}
        for key in REQUIRED_KEYS:
            entry = materials.get(key)
            if not isinstance(entry, dict) or entry.get("bundled") is not True:
                raise SandboxMaterialError(
                    f"沙箱物料 {key} 未随包附带（bundled 必须为 true），已终止安装"
                )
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
        current_runsc = self._digest(verified["runsc"])
        if extra_runsc_pin and current_runsc != extra_runsc_pin:
            raise SandboxMaterialError("沙箱解释器与当前指定固定哈希不符")

        self._install_runsc(verified["runsc"], target_dir / "sandbox/bin/runsc")
        self._extract_rootfs(verified["rootfs_archive"], target_dir / "sandbox/rootfs")
        bundle_root = target_dir / "sandbox/draft-bundles"
        bundle_root.mkdir(parents=True, exist_ok=True)
        os.chmod(bundle_root, 0o777)
        msb_home = (target_dir / "sandbox/msb-home").resolve()
        msb_home.mkdir(parents=True, exist_ok=True)
        self._load_msb(
            verified["msb_archive"], image_ref, args.msb_bin, msb_home
        )
        self._prepare_msb_home_permissions(msb_home)
        self._update_runtime_env(
            target_dir / ".env",
            {
                "DRAFT_GVISOR_RUNSC_PATH": CONTAINER_RUNSC_PATH,
                "DRAFT_GVISOR_RUNSC_SHA256": current_runsc,
                "DRAFT_GVISOR_TEMPLATE_ROOTFS": CONTAINER_ROOTFS_PATH,
                "DRAFT_SANDBOX_IMAGE": image_ref,
            },
        )

        print(f"草稿沙箱物料处理完成，安装位置：{target_dir / 'sandbox'}")
        print(f"沙箱解释器固定 SHA-256：{current_runsc}（已写入 .env）")
        print(f"微虚拟机离线镜像缓存目录：{msb_home}（容器内 MSB_HOME={CONTAINER_MSB_HOME}）")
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

    def _load_msb(
        self, archive_path: Path, image_ref: str, msb_bin_arg: str, msb_home: Path
    ) -> None:
        msb_bin = self._find_msb(msb_bin_arg)
        if msb_bin is None:
            raise SandboxMaterialError(
                "未找到本机离线装载工具 msb（可通过 --msb-bin 或 MSB_BIN 指定）；"
                "拒绝跳过镜像装载或联网下载"
            )
        if sys.platform == "linux" and not Path("/dev/kvm").exists():
            raise SandboxMaterialError(
                "宿主缺少 KVM 虚拟化能力（/dev/kvm 不存在），当前能力不足以运行微虚拟机镜像；"
                "已终止安装，绝不联网下载或静默回退"
            )
        try:
            probe = subprocess.run(
                [msb_bin, "doctor"], capture_output=True, text=True, timeout=30, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise SandboxMaterialError(
                f"宿主沙箱虚拟机环境自检执行异常（能力不可用）：{exc}；已终止安装"
            ) from exc
        if probe.returncode != 0:
            raise SandboxMaterialError(
                "宿主沙箱虚拟机环境自检（msb doctor）未通过，缺少运行能力；"
                "已终止安装，绝不联网下载或静默跳过镜像装载"
            )

        argv = [msb_bin, "load", "-i", str(archive_path), "-t", image_ref]
        env = {**os.environ, "MSB_HOME": str(msb_home)}
        try:
            loaded = subprocess.run(
                argv, capture_output=True, text=True, timeout=600, check=False, env=env
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise SandboxMaterialError(f"沙箱镜像离线装载执行异常：{exc}") from exc
        if loaded.returncode != 0:
            raise SandboxMaterialError("沙箱镜像离线装载失败，未进行任何联网拉取")
        print("已通过离线方式装载沙箱虚拟机镜像物料至共享缓存（未访问网络）")

    @staticmethod
    def _prepare_msb_home_permissions(msb_home: Path) -> None:
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        for dirpath, dirnames, filenames in os.walk(msb_home):
            current = Path(dirpath)
            current.chmod(0o777)
            if is_root:
                os.chown(current, 10001, 10001)
            for name in filenames:
                file_path = current / name
                if not file_path.is_symlink():
                    file_path.chmod(0o666)
                    if is_root:
                        os.chown(file_path, 10001, 10001)
            dirnames.sort()

    @staticmethod
    def _update_runtime_env(env_path: Path, updates: dict[str, str]) -> None:
        lines = (
            env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
        )
        remaining = dict(updates)
        output: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in line:
                output.append(line)
                continue
            key = line.split("=", 1)[0].strip()
            if key in remaining:
                output.append(f"{key}={remaining.pop(key)}")
            else:
                output.append(line)
        for key, value in remaining.items():
            output.append(f"{key}={value}")
        env_path.write_text("\n".join(output) + "\n", encoding="utf-8")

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
        print("[dry-run] 收集 runsc、根文件系统归档与 msb 镜像物料（缺一不可，缺失即失败）")
        print(f"[dry-run] 草稿镜像引用：{image_ref}")
        print(f"[dry-run] 生成 {CHECKSUMS_NAME} 与 {MANIFEST_NAME}（三项 bundled=true + SHA-256）")
        print("[dry-run] 全部物料纳入 PackageManifest 与包级 SHA256SUMS，安装时 msb load")

    @staticmethod
    def _print_install_plan(package_dir: Path, target_dir: Path) -> None:
        print(
            f"[dry-run] python3 deploy/offline/sandbox_materials.py "
            f"install --package-dir {package_dir} --install-dir {target_dir}"
        )
        mat_dir = package_dir / MATERIALS_SUBDIR
        print(f"[dry-run] 核对 {mat_dir / CHECKSUMS_NAME} 的 SHA-256（缺目录或物料即中止）")
        print(f"[dry-run] 核对 {mat_dir / MANIFEST_NAME}（三项 bundled=true 与 image_ref 必填）")
        runsc_dest = target_dir / "sandbox/bin/runsc"
        print(f"[dry-run] 校验通过后安装 runsc 至 {runsc_dest}（0755 可执行权限）")
        print(f"[dry-run] 安全展开根文件系统归档至 {target_dir / 'sandbox/rootfs'}")
        print("[dry-run] 经宿主能力检测后执行 msb load -i <归档> -t <标签>，"
              f"写入共享缓存 {target_dir / 'sandbox/msb-home'}")
        print(f"[dry-run] 将容器路径与 runsc SHA-256 写入 {target_dir / '.env'}："
              f"{CONTAINER_RUNSC_PATH}、{CONTAINER_ROOTFS_PATH}")
        print(f"[dry-run] 缓存挂载到容器 MSB_HOME={CONTAINER_MSB_HOME}（PullPolicy.NEVER 命中）")
        print("[dry-run] 缺物料或缺宿主能力时显式报错中止安装，全程不联网下载或静默回退")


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

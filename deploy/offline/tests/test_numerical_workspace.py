from __future__ import annotations

import importlib
import importlib.metadata
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

EXISTING_DOCKERFILES = (
    "services/control-plane/Dockerfile",
    "services/agent-runtime/Dockerfile",
    "services/mcp/compound-library/Dockerfile",
    "services/mcp/molecule-properties/Dockerfile",
    "services/mcp/knowledge/Dockerfile",
    "services/mcp/formulation-rules/Dockerfile",
    "services/mcp/experiment-templates/Dockerfile",
    "services/mcp/memory/Dockerfile",
    "services/mcp/collaboration/Dockerfile",
)


class TestNumericalWorkspaceSkeleton:
    def root_pyproject(self) -> dict:
        return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_workspace_pythonpath_and_coverage_registered(self) -> None:
        data = self.root_pyproject()
        members = data["tool"]["uv"]["workspace"]["members"]
        assert "services/mcp/numerics" in members
        assert "services/mcp/planning" in members

        pythonpath = data["tool"]["pytest"]["ini_options"]["pythonpath"]
        assert "services/mcp/numerics/src" in pythonpath
        assert "services/mcp/planning/src" in pythonpath

        sources = data["tool"]["coverage"]["run"]["source"]
        assert "services/mcp/numerics/src/numerics/application" in sources
        assert "services/mcp/planning/src/planning/application" in sources

    def test_packages_importable_and_distribution_metadata(self) -> None:
        for module_name in (
            "numerics",
            "numerics.application",
            "planning",
            "planning.application",
        ):
            assert importlib.import_module(module_name) is not None

        numerics_dist = importlib.metadata.distribution("sextans-mcp-numerics")
        numerics_requires = []
        for item in numerics_dist.requires or []:
            match = re.match(r"[A-Za-z0-9_.-]+", item.strip())
            if match:
                numerics_requires.append(match.group(0).lower())
        for scientific in ("numpy", "scipy", "sympy", "pandas"):
            assert scientific in numerics_requires
            assert importlib.import_module(scientific) is not None

        planning_dist = importlib.metadata.distribution("sextans-mcp-planning")
        assert planning_dist.version
        assert importlib.metadata.version("sextans-mcp-numerics")

    def test_microsandbox_and_scientific_stack_locked(self) -> None:
        runtime_pyproject = tomllib.loads(
            (ROOT / "services/agent-runtime/pyproject.toml").read_text(encoding="utf-8")
        )
        micro_deps = [
            dep for dep in runtime_pyproject["project"]["dependencies"]
            if dep.startswith("microsandbox")
        ]
        assert micro_deps == ["microsandbox==0.8.7"]

        lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
        locked = {pkg["name"]: pkg["version"] for pkg in lock["package"]}
        assert locked["microsandbox"] == "0.8.7"
        for scientific in ("numpy", "scipy", "sympy", "pandas"):
            assert scientific in locked
        assert importlib.metadata.version("microsandbox") == "0.8.7"

    def test_existing_dockerfiles_copy_new_workspace_pyproject_files(self) -> None:
        for relative in EXISTING_DOCKERFILES:
            text = (ROOT / relative).read_text(encoding="utf-8")
            for package in ("numerics", "planning"):
                copy_line = (
                    f"COPY services/mcp/{package}/pyproject.toml "
                    f"./services/mcp/{package}/pyproject.toml"
                )
                assert copy_line in text, f"{copy_line} missing in {relative}"
        assert (ROOT / "services/mcp/numerics/pyproject.toml").is_file()
        assert (ROOT / "services/mcp/planning/pyproject.toml").is_file()

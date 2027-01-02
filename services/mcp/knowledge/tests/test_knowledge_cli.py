from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import pytest
from knowledge.cli.purge_retrieval_log import PurgeRetrievalLogCommand
from knowledge.worker.ingest_worker import IngestWorkerCommand

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


class TestKnowledgeCli:
    def test_console_scripts_keep_only_worker_and_purge(self) -> None:
        project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        assert project["project"]["scripts"] == {
            "knowledge-ingest": "knowledge.worker.ingest_worker:main",
            "knowledge-purge": "knowledge.cli.purge_retrieval_log:main",
        }

    def test_removed_cli_modules_are_not_importable(self) -> None:
        assert importlib.util.find_spec("knowledge.cli.import_documents") is None
        assert importlib.util.find_spec("knowledge.cli.archive_document") is None

    def test_purge_and_worker_entrypoints_expose_help(self) -> None:
        for command in (PurgeRetrievalLogCommand, IngestWorkerCommand):
            with pytest.raises(SystemExit) as exit_info:
                command(["--help"]).run()
            assert exit_info.value.code == 0

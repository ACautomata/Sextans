from __future__ import annotations

import pytest
from knowledge.cli.archive_document import ArchiveDocumentCommand
from knowledge.cli.import_documents import ImportDocumentsCommand
from knowledge.cli.purge_retrieval_log import PurgeRetrievalLogCommand
from knowledge.worker.ingest_worker import IngestWorkerCommand


class TestKnowledgeCli:
    def test_cli_entrypoints_expose_help(self) -> None:
        for command in (
            ImportDocumentsCommand,
            ArchiveDocumentCommand,
            PurgeRetrievalLogCommand,
            IngestWorkerCommand,
        ):
            with pytest.raises(SystemExit) as exit_info:
                command(["--help"]).run()
            assert exit_info.value.code == 0

    def test_import_cli_parses_metadata_pairs(self) -> None:
        assert ImportDocumentsCommand._parse_metadata(["project=EL-01", "lab=研发中心"]) == {
            "project": "EL-01",
            "lab": "研发中心",
        }
        with pytest.raises(ValueError):
            ImportDocumentsCommand._parse_metadata(["missing-separator"])

    def test_archive_cli_requires_document_id_or_identifier(self) -> None:
        command = ArchiveDocumentCommand(["--tenant-id", "0190f000-0000-7000-8000-0000000000a1"])
        assert command.run() == 1

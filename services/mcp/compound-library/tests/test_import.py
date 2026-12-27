from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from compound.adapter.importers.source import FileCompoundReader
from compound.application.compound.model import CompoundSearchCriteria
from compound.application.compound.source import (
    CompoundRow,
    InvalidCompoundRow,
    InvalidCompoundSource,
)
from compound.application.compound.use_case import ImportCompounds
from compound.cli.import_compounds import main as import_compounds_main
from compound.cli.seed_compounds import main as seed_compounds_main
from openpyxl import Workbook

TENANT = UUID("0190f000-0000-7000-8000-0000000000a1")
SEED_CSV = Path(__file__).resolve().parents[1] / "src" / "compound" / "seed" / "compounds.csv"


class TestCompoundImport:
    """Compound library seed data import behavior."""

    def test_seed_csv_ships_domain_compounds(self) -> None:
        rows = FileCompoundReader().read(str(SEED_CSV), None)
        assert len(rows) >= 10
        names = {row.name for row in rows}
        assert "1,3-丙烷磺酸内酯" in names
        assert any(row.cas_number == "1120-71-4" for row in rows)
        assert all(row.smiles for row in rows)
        assert all(isinstance(row.properties, dict) for row in rows)

    def test_csv_reader_parses_properties_and_skips_blank_rows(self, tmp_path: Path) -> None:
        csv_path = tmp_path / "compounds.csv"
        csv_path.write_text(
            "name,cas_number,smiles,molecular_formula,molecular_weight,properties,source\n"
            '碳酸乙烯酯,96-49-1,C1COC(=O)O1,C3H4O3,88.06,"{""homo_ev"": -7.1}",lims\n'
            ",,,,,\n",
            encoding="utf-8",
        )
        rows = FileCompoundReader().read(str(csv_path), None)
        assert len(rows) == 1
        assert rows[0].name == "碳酸乙烯酯"
        assert rows[0].properties == {"homo_ev": -7.1}
        assert rows[0].source == "lims"

    def test_reader_rejects_unknown_format_and_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(InvalidCompoundSource):
            FileCompoundReader().read(str(tmp_path / "missing.csv"), None)
        bad = tmp_path / "data.txt"
        bad.write_text("x", encoding="utf-8")
        with pytest.raises(InvalidCompoundSource):
            FileCompoundReader().read(str(bad), None)

    def test_excel_reader_reads_xlsx(self, tmp_path: Path) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(
            [
                "name",
                "cas_number",
                "smiles",
                "molecular_formula",
                "molecular_weight",
                "properties",
                "source",
            ]
        )
        sheet.append(
            [
                "氟代碳酸乙烯酯",
                "114435-02-8",
                "O=C1OCC(F)O1",
                "C3H3FO3",
                106.05,
                '{"homo_ev": -7.4}',
                "lims",
            ]
        )
        path = tmp_path / "compounds.xlsx"
        workbook.save(path)
        rows = FileCompoundReader().read(str(path), None)
        assert len(rows) == 1
        assert rows[0].name == "氟代碳酸乙烯酯"
        assert rows[0].properties == {"homo_ev": -7.4}

    def test_row_validation_rejects_missing_name_and_bad_weight(self) -> None:
        with pytest.raises(InvalidCompoundRow):
            CompoundRow(name="").validate()
        with pytest.raises(InvalidCompoundRow):
            CompoundRow(name="x", molecular_weight=-1).validate()

    async def test_import_use_case_upserts_valid_rows_and_reports_skips(
        self, repository, tmp_path: Path
    ) -> None:
        csv_path = tmp_path / "import.csv"
        csv_path.write_text(
            "name,cas_number,smiles,molecular_formula,molecular_weight,properties,source\n"
            '"1,3-丙烷磺酸内酯",1120-71-4,O=S1(=O)CCCO1,C3H6O3S,122.14,"{""homo_ev"": -6.8}",lims\n'
            ",,,,,\n"
            "坏数据,000-00-0,,,,not-json,lims\n",
            encoding="utf-8",
        )
        use_case = ImportCompounds(repository, FileCompoundReader())
        output = await use_case.execute(TENANT, str(csv_path))
        assert output.ok is True
        assert output.total == 2
        assert output.imported == 1
        assert output.skipped == 1
        found = await repository.search(
            TENANT, CompoundSearchCriteria.from_request("丙烷", None, 10)
        )
        assert [c.name for c in found] == ["1,3-丙烷磺酸内酯"]
        assert found[0].source == "lims"

    async def test_import_use_case_is_idempotent(self, repository) -> None:
        use_case = ImportCompounds(repository, FileCompoundReader())
        first = await use_case.execute(TENANT, str(SEED_CSV))
        second = await use_case.execute(TENANT, str(SEED_CSV))
        assert first.imported == second.imported
        assert first.imported >= 10
        found = await repository.search(
            TENANT, CompoundSearchCriteria.from_request("丙烷", None, 10)
        )
        assert len([c for c in found if c.cas_number == "1120-71-4"]) == 1

    def test_import_cli_loads_csv_into_database(
        self, database_url: str, clean_database: None, tmp_path: Path
    ) -> None:
        csv_path = tmp_path / "cli.csv"
        csv_path.write_text(
            "name,cas_number,smiles,molecular_formula,molecular_weight,properties,source\n"
            '碳酸亚乙烯酯,872-36-6,C1=COC(=O)O1,C3H2O3,86.05,"{""homo_ev"": -7.0}",cli\n',
            encoding="utf-8",
        )
        exit_code = import_compounds_main(
            [
                "--tenant-id",
                str(TENANT),
                "--source",
                str(csv_path),
                "--database-url",
                database_url,
            ]
        )
        assert exit_code == 0

    def test_seed_cli_loads_seed_data_idempotently(
        self, database_url: str, clean_database: None
    ) -> None:
        first = seed_compounds_main(["--tenant-id", str(TENANT), "--database-url", database_url])
        second = seed_compounds_main(["--tenant-id", str(TENANT), "--database-url", database_url])
        assert first == 0
        assert second == 0

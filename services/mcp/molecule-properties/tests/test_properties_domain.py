from __future__ import annotations

import pytest
from properties.adapter.chemistry.rdkit import RdkitConformerGenerator
from properties.application.properties.conformer import ConformerUnavailable
from properties.application.properties.model import (
    InvalidPropertyRequest,
    InvalidSmiles,
    Molecule,
    RankRequest,
)
from properties.application.properties.ranking import CandidateRanker
from properties.application.properties.use_case import ComputeProperties, RankCandidates
from sextans.contracts import ArtifactPayloadError, RankCandidate, RankCriteria


class FailingConformerGenerator:
    def generate(self, smiles: str):
        raise ConformerUnavailable("embedding_failed", "无法生成分子构象")


class TestPropertiesDomain:
    """Molecule property computation and ranking domain behavior."""

    def molecule(self, smiles: str) -> Molecule:
        return Molecule.parse(smiles)

    def test_formula_and_molecular_weight_for_known_molecules(self) -> None:
        cases = {
            "CCO": ("C2H6O", 46.07),
            "c1ccccc1": ("C6H6", 78.11),
            "CC(=O)O": ("C2H4O2", 60.05),
            "C1COC(=O)O1": ("C3H4O3", 88.06),
            "O=S1(=O)CCCO1": ("C3H6O3S", 122.14),
            "O=S1(=O)OCCO1": ("C2H4O4S", 124.12),
            "Fc1ccccc1": ("C6H5F", 96.10),
            "N#CCCC#N": ("C4H4N2", 80.09),
        }
        for smiles, (formula, weight) in cases.items():
            parsed = self.molecule(smiles)
            assert parsed.molecular_formula() == formula, smiles
            assert parsed.molecular_weight() == pytest.approx(weight, abs=0.02), smiles

    def test_bracket_atoms_do_not_double_count_explicit_hydrogens(self) -> None:
        pyrrole = self.molecule("[nH]1cccc1")
        assert pyrrole.molecular_formula() == "C4H5N"
        assert pyrrole.molecular_weight() == pytest.approx(67.09, abs=0.02)
        assert pyrrole.tpsa() == pytest.approx(15.79)
        assert pyrrole.hbd() == 1

        secondary_amine = self.molecule("[NH]")
        assert secondary_amine.molecular_formula() == "HN"
        assert secondary_amine.molecular_weight() == pytest.approx(15.02, abs=0.02)
        assert secondary_amine.tpsa() == pytest.approx(12.03)

        primary_amine = self.molecule("[NH2]")
        assert primary_amine.molecular_formula() == "H2N"
        assert primary_amine.molecular_weight() == pytest.approx(16.02, abs=0.02)
        assert primary_amine.tpsa() == pytest.approx(26.02)

        methylamine = self.molecule("C[NH2]")
        assert methylamine.molecular_formula() == "CH5N"
        assert methylamine.molecular_weight() == pytest.approx(31.06, abs=0.02)
        assert methylamine.tpsa() == pytest.approx(26.02)

    def test_tpsa_aromatic_pyrrole_nh_uses_ertl_contribution(self) -> None:
        # Ertl, Rohde & Selzer, J. Med. Chem. 2000, 43, 3714-3717, Table 1:
        # [nH](:*):* = 15.79, [n](:*):* = 12.89, [NH](-*)-* = 12.03,
        # [NH2](-*)-* = 26.02, N(-*)(-*)-* = 3.24. Cross-checked against
        # RDKit 2026.9.3 Descriptors.TPSA.
        cases = {
            "[nH]1cccc1": 15.79,
            "c1ccc2[nH]ccc2c1": 15.79,
            "c1cn[nH]c1": 28.68,
            "c1ccncc1": 12.89,
            "CCNC": 12.03,
            "CCN": 26.02,
            "CN(C)C": 3.24,
        }
        for smiles, expected in cases.items():
            assert self.molecule(smiles).tpsa() == pytest.approx(expected), smiles

    def test_common_electrolyte_ions_are_computable(self) -> None:
        cases = {
            "[Li+]": ("Li", 6.94),
            "[Na+]": ("Na", 22.99),
            "[K+]": ("K", 39.10),
            "[Mg+2]": ("Mg", 24.31),
            "[Mg++]": ("Mg", 24.31),
            "[Al+3]": ("Al", 26.98),
            "[Ca+2]": ("Ca", 40.08),
            "[Zn+2]": ("Zn", 65.38),
        }
        for smiles, (formula, weight) in cases.items():
            parsed = self.molecule(smiles)
            assert parsed.molecular_formula() == formula, smiles
            assert parsed.molecular_weight() == pytest.approx(weight, abs=0.02), smiles

        salt = self.molecule("[Li+].F[P-](F)(F)(F)(F)F")
        assert salt.molecular_formula() == "F6LiP"
        assert salt.molecular_weight() == pytest.approx(151.90, abs=0.02)

        output = ComputeProperties().execute(["[Li+]", "[Mg+2]"], ["molecular_weight", "tpsa"])
        assert output.valid_count == 2
        assert output.invalid_count == 0

    def test_structural_descriptors_are_deterministic(self) -> None:
        ethanol = self.molecule("CCO")
        assert ethanol.heavy_atom_count() == 3
        assert ethanol.hbd() == 1
        assert ethanol.hba() == 1
        assert ethanol.rotatable_bonds() == 0
        assert ethanol.tpsa() == pytest.approx(20.23)

        benzene = self.molecule("c1ccccc1")
        assert benzene.hbd() == 0
        assert benzene.hba() == 0
        assert benzene.tpsa() == 0.0

        propylene_carbonate = self.molecule("C1COC(=O)O1")
        assert propylene_carbonate.hbd() == 0
        assert propylene_carbonate.hba() == 3
        assert propylene_carbonate.tpsa() == pytest.approx(35.53)

        propanol = self.molecule("CCCO")
        assert propanol.rotatable_bonds() == 1

    def test_logp_is_atom_additive_approximation(self) -> None:
        assert self.molecule("CCO").logp() == pytest.approx(-0.28)
        assert self.molecule("c1ccccc1").logp() == pytest.approx(2.16)
        assert self.molecule("CCO").logp() == self.molecule("CCO").logp()

    def test_homo_lumo_are_deterministic_and_reflect_electron_withdrawing_groups(self) -> None:
        ethanol = self.molecule("CCO")
        benzene = self.molecule("c1ccccc1")
        carbonate = self.molecule("C1COC(=O)O1")
        assert -10.0 <= ethanol.homo_ev() <= -5.0
        assert -3.0 <= ethanol.lumo_ev() <= 2.0
        assert benzene.homo_ev() > ethanol.homo_ev()
        assert carbonate.lumo_ev() < ethanol.lumo_ev()
        assert ethanol.homo_ev() == self.molecule("CCO").homo_ev()

    def test_compute_properties_returns_requested_properties_and_handles_invalid_smiles(
        self,
    ) -> None:
        output = ComputeProperties().execute(
            ["CCO", "not-a-smiles", "c1ccccc1"],
            ["molecular_weight", "homo_ev", "lumo_ev", "logp"],
        )
        assert output.ok is True
        assert output.valid_count == 2
        assert output.invalid_count == 1
        assert output.results[0].valid is True
        assert output.results[0].molecular_formula == "C2H6O"
        assert output.results[0].molecular_weight == pytest.approx(46.07, abs=0.02)
        assert set(output.results[0].properties) == {
            "molecular_weight",
            "homo_ev",
            "lumo_ev",
            "logp",
        }
        assert output.results[1].valid is False
        assert output.results[1].error
        assert output.results[1].error_code == "invalid_smiles"
        assert output.results[1].conformer is None
        assert output.results[2].valid is True
        assert "2" in output.summary

    def test_compute_properties_rejects_unknown_property_names(self) -> None:
        with pytest.raises(InvalidPropertyRequest):
            ComputeProperties().execute(["CCO"], ["unknown_property"])

    def test_molecule_parser_rejects_malformed_smiles(self) -> None:
        for bad in ("", "   ", "C1CC", "C(C", "C)", "Xx", "C=", "C()", "[", "C1CC1C1"):
            with pytest.raises(InvalidSmiles):
                self.molecule(bad)

    def test_rank_candidates_orders_by_weighted_criteria_with_rationale(self) -> None:
        candidates = [
            RankCandidate(
                molecule_id="M-001",
                name="1,3-丙烷磺酸内酯",
                smiles="O=S1(=O)CCCO1",
                properties={"homo_ev": -6.8, "logp": -0.2},
            ),
            RankCandidate(
                molecule_id="M-002",
                name="碳酸乙烯酯",
                smiles="C1COC(=O)O1",
                properties={"homo_ev": -7.1, "logp": -0.3},
            ),
            RankCandidate(
                molecule_id="M-003",
                name="氟苯",
                smiles="Fc1ccccc1",
                properties={"homo_ev": -6.0, "logp": 2.3},
            ),
        ]
        criteria = RankCriteria(weights={"homo_ev": -1.0, "logp": -0.5}, top_k=2)
        output = RankCandidates().execute(candidates, criteria)
        assert output.ok is True
        assert [item.molecule_id for item in output.ranked] == ["M-002", "M-003"]
        assert output.validation.status == "passed_with_warnings"
        assert [item.rank for item in output.ranked] == [1, 2]
        assert output.ranked[0].score >= output.ranked[1].score
        assert "HOMO" in output.ranked[0].rationale
        assert "logP" in output.ranked[0].rationale
        assert output.artifact_card is None
        assert output.validation.artifact_id is None
        assert "M-002" in output.summary

    def test_rank_candidates_filters_by_ranges_and_excludes_missing_properties(self) -> None:
        candidates = [
            RankCandidate(molecule_id="M-001", properties={"homo_ev": -6.8}),
            RankCandidate(molecule_id="M-002", properties={"homo_ev": -7.1}),
            RankCandidate(molecule_id="M-003", properties={}),
        ]
        criteria = RankCriteria(weights={"homo_ev": -1.0}, ranges={"homo_ev": {"max": -7.0}})
        output = RankCandidates().execute(candidates, criteria)
        assert [item.molecule_id for item in output.ranked] == ["M-002"]
        reasons = {item.molecule_id: item.reason for item in output.excluded}
        assert "M-001" in reasons and "范围" in reasons["M-001"]
        assert "M-003" in reasons and "缺少" in reasons["M-003"]

    def test_rank_candidates_computes_missing_properties_from_smiles(self) -> None:
        candidates = [
            RankCandidate(molecule_id="M-001", name="乙醇", smiles="CCO"),
            RankCandidate(molecule_id="M-002", name="苯", smiles="c1ccccc1"),
        ]
        criteria = RankCriteria(weights={"molecular_weight": 1.0})
        output = RankCandidates().execute(candidates, criteria)
        assert [item.molecule_id for item in output.ranked] == ["M-002", "M-001"]
        assert output.ranked[0].properties["molecular_weight"] == pytest.approx(78.11, abs=0.02)

    def test_rank_candidates_no_results_is_success_without_artifact_card(self) -> None:
        output = RankCandidates().execute(
            [RankCandidate(molecule_id="M-001", properties={"homo_ev": -5.0})],
            RankCriteria(weights={"homo_ev": -1.0}, ranges={"homo_ev": {"max": -7.0}}),
        )
        assert output.ok is True
        assert output.ranked == []
        assert output.artifact_card is None
        assert output.summary

    def test_ranker_ties_break_deterministically_by_molecule_id(self) -> None:
        candidates = [
            RankCandidate(molecule_id="M-002", properties={"homo_ev": -7.0}),
            RankCandidate(molecule_id="M-001", properties={"homo_ev": -7.0}),
        ]
        output = CandidateRanker().rank(candidates, RankCriteria(weights={"homo_ev": -1.0}))
        assert [item.molecule_id for item in output.ranked] == ["M-001", "M-002"]

    def test_rank_candidates_replaces_conflicting_self_reported_computed_values(self) -> None:
        output = RankCandidates().execute(
            [
                RankCandidate(
                    molecule_id="agent-claim",
                    smiles="CCO",
                    properties={"molecular_weight": 1.0},
                ),
                RankCandidate(molecule_id="other", smiles="CCCO"),
            ],
            RankCriteria(weights={"molecular_weight": 1.0}),
        )
        assert output.ranked[0].molecule_id == "other"
        assert output.ranked[1].properties["molecular_weight"] == pytest.approx(46.07)
        assert output.validation.status == "passed_with_warnings"
        conflict = output.validation.warnings[0]
        assert conflict.code == "self_reported_property_conflict"
        assert conflict.input_ref == "candidates[0].properties.molecular_weight"
        assert conflict.details == {"reported": 1.0, "computed": 46.07}
        assert output.validation.implementation_version
        assert output.validation.input_hash
        assert output.artifact_card is None

    def test_conformer_generation_is_deterministic_for_representative_molecules(self) -> None:
        smiles_list = ["CCO", "c1ccccc1", "C1COC(=O)O1", "O=S1(=O)CCCO1"]
        first = ComputeProperties(RdkitConformerGenerator()).execute(
            smiles_list, ["molecular_weight"], include_conformer=True
        )
        second = ComputeProperties(RdkitConformerGenerator()).execute(
            smiles_list, ["molecular_weight"], include_conformer=True
        )
        assert first.model_dump() == second.model_dump()
        atoms_by_smiles = {}
        for item in first.results:
            assert item.valid is True
            assert item.conformer is not None
            assert item.conformer_error is None
            assert item.conformer.units == "angstrom"
            assert item.conformer.atoms
            atoms_by_smiles[item.smiles] = item.conformer
            atom_count = len(item.conformer.atoms)
            coordinates = set()
            for atom in item.conformer.atoms:
                coordinates.add((atom.x, atom.y, atom.z))
                for coordinate in (atom.x, atom.y, atom.z):
                    assert coordinate == pytest.approx(round(coordinate, 4))
            assert len(coordinates) > 1
            for bond in item.conformer.bonds:
                assert 0 <= bond.a < atom_count
                assert 0 <= bond.b < atom_count
                assert bond.a != bond.b
        assert len(atoms_by_smiles["CCO"].atoms) == 9
        assert len(atoms_by_smiles["CCO"].bonds) == 8
        assert len(atoms_by_smiles["c1ccccc1"].atoms) == 12
        assert len(atoms_by_smiles["c1ccccc1"].bonds) == 12

    def test_conformer_is_omitted_unless_requested(self) -> None:
        output = ComputeProperties(RdkitConformerGenerator()).execute(
            ["CCO"], ["molecular_weight"]
        )
        assert output.results[0].conformer is None
        assert output.results[0].conformer_error is None

    def test_conformer_failure_is_reported_structured_without_invalidating_properties(self) -> None:
        failed = ComputeProperties(FailingConformerGenerator()).execute(
            ["CCO"], ["molecular_weight"], include_conformer=True
        )
        assert failed.results[0].valid is True
        assert failed.results[0].molecular_formula == "C2H6O"
        assert failed.results[0].conformer is None
        assert failed.results[0].conformer_error is not None
        assert failed.results[0].conformer_error.code == "embedding_failed"
        unavailable = ComputeProperties().execute(
            ["CCO"], ["molecular_weight"], include_conformer=True
        )
        assert unavailable.results[0].valid is True
        assert unavailable.results[0].conformer is None
        assert unavailable.results[0].conformer_error is not None
        assert unavailable.results[0].conformer_error.code == "generator_unavailable"

class TestRankRequest:
    """Domain validation shared by rank_candidates and publish_ranked_candidates."""

    def test_valid_request_returns_typed_candidates_and_criteria(self) -> None:
        request = RankRequest(
            [
                {
                    "molecule_id": "M-001",
                    "smiles": "CCO",
                    "properties": {"molecular_weight": 46.07},
                }
            ],
            {"weights": {"molecular_weight": 1.0}, "top_k": 5},
        )
        assert [candidate.molecule_id for candidate in request.candidates] == ["M-001"]
        assert request.criteria.top_k == 5
        assert request.criteria.weights == {"molecular_weight": 1.0}

    def test_out_of_range_criteria_raises_shared_payload_violation(self) -> None:
        with pytest.raises(ArtifactPayloadError) as raised:
            RankRequest(
                [{"molecule_id": "M-001", "smiles": "CCO"}],
                {"weights": {"molecular_weight": 1.0}, "top_k": 101},
            )
        assert str(raised.value) == "top_k must be <= 100"
        assert raised.value.artifact_type == "molecule_candidates"
        violation = raised.value.details()["violations"][0]
        assert violation["path"] == "criteria.top_k"
        assert violation["rule"] == "maximum"

    def test_malformed_candidate_is_rejected_as_invalid_property_request(self) -> None:
        with pytest.raises(InvalidPropertyRequest, match="candidates"):
            RankRequest([{"smiles": "CCO"}], {"weights": {"logp": 1.0}})

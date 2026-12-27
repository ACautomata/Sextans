from __future__ import annotations

from rdkit import Chem
from rdkit.Chem import AllChem
from sextans.contracts import ConformerAtom, ConformerBond, MoleculeConformer

from properties.application.properties.conformer import ConformerUnavailable


class RdkitConformerGenerator:
    """Deterministic RDKit ETKDGv3 conformer generator with fixed seed and rounded coordinates."""

    METHOD = "rdkit-etkdg-v3"
    DEFAULT_SEED = 0x5E47A45
    DEFAULT_DECIMALS = 4

    def __init__(
        self, seed: int = DEFAULT_SEED, coordinate_decimals: int = DEFAULT_DECIMALS
    ) -> None:
        self._seed = seed
        self._coordinate_decimals = coordinate_decimals

    def generate(self, smiles: str) -> MoleculeConformer:
        molecule = Chem.MolFromSmiles(smiles)
        if molecule is None:
            raise ConformerUnavailable("invalid_structure", "无法解析分子结构")
        molecule = Chem.AddHs(molecule)
        self._embed(molecule)
        method = self._optimise(molecule)
        return self._geometry(molecule, method)

    def _embed(self, molecule) -> None:
        params = AllChem.ETKDGv3()
        params.randomSeed = self._seed
        params.numThreads = 1
        if AllChem.EmbedMolecule(molecule, params) == 0:
            return
        params.useRandomCoords = True
        if AllChem.EmbedMolecule(molecule, params) == 0:
            return
        raise ConformerUnavailable("embedding_failed", "无法生成分子构象")

    def _optimise(self, molecule) -> str:
        if molecule.GetNumAtoms() < 2:
            return self.METHOD
        if AllChem.MMFFHasAllMoleculeParams(molecule):
            AllChem.MMFFOptimizeMolecule(molecule, maxIters=200)
            return f"{self.METHOD}-mmff94"
        if AllChem.UFFHasAllMoleculeParams(molecule):
            AllChem.UFFOptimizeMolecule(molecule, maxIters=200)
            return f"{self.METHOD}-uff"
        return self.METHOD

    def _geometry(self, molecule, method: str) -> MoleculeConformer:
        conformer = molecule.GetConformer()
        atoms = []
        for atom in molecule.GetAtoms():
            point = conformer.GetAtomPosition(atom.GetIdx())
            atoms.append(
                ConformerAtom(
                    element=atom.GetSymbol(),
                    x=self._rounded(point.x),
                    y=self._rounded(point.y),
                    z=self._rounded(point.z),
                )
            )
        bonds = [
            ConformerBond(
                a=bond.GetBeginAtomIdx(),
                b=bond.GetEndAtomIdx(),
                order=round(bond.GetBondTypeAsDouble(), 1),
                aromatic=bond.GetIsAromatic(),
            )
            for bond in molecule.GetBonds()
        ]
        return MoleculeConformer(
            method=method,
            seed=self._seed,
            atoms=atoms,
            bonds=bonds,
        )

    def _rounded(self, value: float) -> float:
        rounded = round(float(value), self._coordinate_decimals)
        return 0.0 if rounded == 0 else rounded

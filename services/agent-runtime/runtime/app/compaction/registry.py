from __future__ import annotations

from collections.abc import Iterable

from runtime.app.compaction.model import UnknownAlgorithmVersionError
from runtime.app.compaction.ports import CompactionBudget, ProjectionAlgorithm
from runtime.app.compaction.projection import ProjectionBuilder


class AlgorithmRegistry:
    """Maps algorithm version strings to versioned projection algorithms."""

    def __init__(
        self,
        algorithms: Iterable[ProjectionAlgorithm],
        *,
        default_version: str,
    ) -> None:
        self._algorithms: dict[str, ProjectionAlgorithm] = {}
        for algorithm in algorithms:
            self.register(algorithm)
        if not default_version or default_version not in self._algorithms:
            raise UnknownAlgorithmVersionError(
                f"default algorithm version {default_version!r} is not registered"
            )
        self._default_version = default_version

    @classmethod
    def default(cls, budget: CompactionBudget) -> AlgorithmRegistry:
        builder = ProjectionBuilder(budget)
        return cls(
            (builder,),
            default_version=ProjectionBuilder.ALGORITHM_VERSION,
        )

    @property
    def default_version(self) -> str:
        return self._default_version

    def register(self, algorithm: ProjectionAlgorithm) -> None:
        if not algorithm.version:
            raise ValueError("algorithm version must be a non-empty string")
        self._algorithms[algorithm.version] = algorithm

    def resolve(self, version: str | None = None) -> ProjectionAlgorithm:
        key = version or self._default_version
        algorithm = self._algorithms.get(key)
        if algorithm is None:
            raise UnknownAlgorithmVersionError(
                f"unknown projection algorithm version {key!r}; "
                f"registered versions: {list(self.versions())}"
            )
        return algorithm

    def versions(self) -> tuple[str, ...]:
        return tuple(sorted(self._algorithms))

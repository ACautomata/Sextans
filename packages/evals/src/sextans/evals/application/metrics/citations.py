from __future__ import annotations

from sextans.evals.application.metrics.model import CitationScore
from sextans.evals.application.runner.model import CaseTrace


class CitationAccuracyMetric:
    """Scores whether citations trace back to real passages/DOIs without fabrication."""

    def score(self, trace: CaseTrace) -> CitationScore:
        cited_ids: list[str] = []
        for citation in trace.cited_identifiers:
            if citation.identifier not in cited_ids:
                cited_ids.append(citation.identifier)
        traceable = [item for item in cited_ids if item in trace.available_identifiers]
        fabricated = tuple(item for item in cited_ids if item not in trace.available_identifiers)
        expected_ids = [item.identifier for item in trace.case.expected_citations]
        missing = tuple(item for item in expected_ids if item not in cited_ids)
        traceability = len(traceable) / len(cited_ids) if cited_ids else 1.0
        coverage = (len(expected_ids) - len(missing)) / len(expected_ids) if expected_ids else 1.0
        return CitationScore(
            traceability=traceability,
            coverage=coverage,
            accuracy=traceability * coverage,
            fabricated=fabricated,
            missing=missing,
            cited_count=len(cited_ids),
        )

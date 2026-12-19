from __future__ import annotations

from typing import Any

from runtime_app.skills.registry import SkillRegistry

from sextans_evals.application.metrics.model import HandoffScore
from sextans_evals.application.runner.model import CaseTrace

MIN_PROMPT_LENGTH = 10


class HandoffQualityMetric:
    """Scores handoff drafts: structure, downstream self-containment and artifact refs."""

    def __init__(self, skills: SkillRegistry | None = None) -> None:
        self._skills = skills or SkillRegistry.default()

    def score(self, trace: CaseTrace) -> HandoffScore:
        artifact_checks = (
            {"artifact_key_points": self._artifact_key_points(trace)}
            if trace.case.expected_artifact is not None
            else {}
        )
        expected = trace.case.expected_handoff
        if expected is None:
            return HandoffScore(applicable=False, quality=None, checks=artifact_checks)
        draft = trace.handoff
        checks = {
            "draft_produced": draft is not None,
            "structure_complete": self._structure_complete(trace, draft),
            "payload_valid": self._payload_valid(trace, draft),
            "self_contained": self._self_contained(trace, draft),
            "artifact_refs_valid": self._artifact_refs_valid(trace, draft),
            "suggested_skills_valid": self._suggested_skills_valid(trace, draft),
            **artifact_checks,
        }
        passed = sum(1 for value in checks.values() if value)
        return HandoffScore(applicable=True, quality=passed / len(checks), checks=checks)

    def _structure_complete(self, trace: CaseTrace, draft: dict[str, Any] | None) -> bool:
        if not isinstance(draft, dict):
            return False
        prompt = draft.get("prompt")
        if not isinstance(prompt, str) or len(prompt.strip()) < MIN_PROMPT_LENGTH:
            return False
        if draft.get("from_stage") != trace.case.stage:
            return False
        expected = trace.case.expected_handoff
        if expected is not None and draft.get("to_stage") != expected.to_stage:
            return False
        if not isinstance(draft.get("payload"), dict):
            return False
        if not isinstance(draft.get("suggested_skills"), list) or not draft["suggested_skills"]:
            return False
        return isinstance(draft.get("redaction_notes"), list)

    def _payload_valid(self, trace: CaseTrace, draft: dict[str, Any] | None) -> bool:
        expected = trace.case.expected_handoff
        if expected is None or not isinstance(draft, dict):
            return False
        payload = draft.get("payload")
        if not isinstance(payload, dict):
            return False
        if any(key not in payload for key in expected.required_payload_keys):
            return False
        if expected.min_candidates > 0:
            candidates = payload.get("candidates")
            if not isinstance(candidates, list) or len(candidates) < expected.min_candidates:
                return False
        if expected.min_components > 0:
            formulation = payload.get("formulation")
            components = formulation.get("components") if isinstance(formulation, dict) else None
            if not isinstance(components, list) or len(components) < expected.min_components:
                return False
        return True

    def _self_contained(self, trace: CaseTrace, draft: dict[str, Any] | None) -> bool:
        expected = trace.case.expected_handoff
        if expected is None or not isinstance(draft, dict):
            return False
        prompt = draft.get("prompt")
        if not isinstance(prompt, str):
            return False
        if any(term not in prompt for term in expected.required_prompt_terms):
            return False
        return not any(term in prompt for term in expected.forbidden_prompt_terms)

    def _artifact_refs_valid(self, trace: CaseTrace, draft: dict[str, Any] | None) -> bool:
        expected = trace.case.expected_handoff
        if expected is None or not isinstance(draft, dict):
            return False
        refs = draft.get("artifact_refs")
        if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
            return False
        if any(ref not in trace.artifact_ids for ref in refs):
            return False
        return not (expected.require_artifact_refs and trace.artifact_ids and not refs)

    def _suggested_skills_valid(self, trace: CaseTrace, draft: dict[str, Any] | None) -> bool:
        expected = trace.case.expected_handoff
        if expected is None or not isinstance(draft, dict):
            return False
        skills = draft.get("suggested_skills")
        if not isinstance(skills, list):
            return False
        if any(self._skills.get(str(skill)) is None for skill in skills):
            return False
        return all(skill in skills for skill in expected.required_suggested_skills)

    def _artifact_key_points(self, trace: CaseTrace) -> bool:
        expected = trace.case.expected_artifact
        if expected is None:
            return True
        for artifact in trace.artifacts:
            if artifact.get("artifact_type") != expected.artifact_type:
                continue
            payload = artifact.get("payload")
            if not isinstance(payload, dict):
                continue
            if any(key not in payload for key in expected.required_keys):
                continue
            if expected.min_items > 0:
                items = self._item_count(payload)
                if items < expected.min_items:
                    continue
            return True
        return False

    def _item_count(self, payload: dict[str, Any]) -> int:
        for key in ("candidates", "ranked", "items", "sections"):
            value = payload.get(key)
            if isinstance(value, list):
                return len(value)
        return 0

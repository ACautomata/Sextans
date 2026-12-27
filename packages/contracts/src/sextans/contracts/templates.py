from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sextans.contracts.artifacts import (
    AMOUNT_MIN,
    DURATION_MIN_FLOOR,
    RATIO_MAX,
    RATIO_MIN,
    STEP_ORDER_MIN,
    ArtifactCard,
)
from sextans.contracts.version import SCHEMA_VERSION


class TemplateParameter(BaseModel):
    """One parameter a template accepts when rendering an experiment plan."""

    name: str = Field(min_length=1, max_length=100)
    label: str = ""
    type: Literal["string", "number", "integer", "boolean"] = "string"
    required: bool = False
    default: Any = None
    description: str = ""


class TemplateSummary(BaseModel):
    """An active experiment template version as listed by list_templates."""

    template_id: str
    name: str
    description: str = ""
    version: int = Field(ge=1)
    parameters: list[TemplateParameter] = Field(default_factory=list)


class ListTemplatesOutput(BaseModel):
    """Template listing; "no templates" is a successful empty list, not an error."""

    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    items: list[TemplateSummary] = Field(default_factory=list)
    total: int = 0
    summary: str


class RenderExperimentPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_id: str = Field(min_length=1, max_length=100)
    params: dict[str, Any]


class ExperimentPlanSection(BaseModel):
    title: str
    content: str


class ExperimentStep(BaseModel):
    order: int = Field(ge=STEP_ORDER_MIN)
    title: str
    description: str
    duration_min: int | None = Field(default=None, ge=DURATION_MIN_FLOOR)


class BillOfMaterialsItem(BaseModel):
    name: str
    role: str = ""
    ratio: float | None = Field(default=None, ge=RATIO_MIN, le=RATIO_MAX)
    amount: float | None = Field(default=None, ge=AMOUNT_MIN)
    unit: str = "g"
    note: str = ""


class ExperimentPlanPayload(BaseModel):
    """Payload of the experiment_plan ArtifactCard: sections, steps and bill of materials."""

    template_id: str
    template_name: str
    template_version: int = Field(ge=1)
    title: str
    objective: str = ""
    sections: list[ExperimentPlanSection] = Field(default_factory=list)
    steps: list[ExperimentStep] = Field(default_factory=list)
    bill_of_materials: list[BillOfMaterialsItem] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)


class RenderExperimentPlanOutput(BaseModel):
    """Result of render_experiment_plan; always carries an experiment_plan artifact card."""

    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    template_id: str
    template_name: str
    template_version: int = Field(ge=1)
    artifact_card: ArtifactCard
    summary: str


__all__ = [
    "BillOfMaterialsItem",
    "ExperimentPlanPayload",
    "ExperimentPlanSection",
    "ExperimentStep",
    "ListTemplatesOutput",
    "RenderExperimentPlanInput",
    "RenderExperimentPlanOutput",
    "TemplateParameter",
    "TemplateSummary",
]

from __future__ import annotations

from application.artifact.export import ExportFormat, PlanRendererRegistry

from adapter.export.docx_renderer import DocxPlanRenderer
from adapter.export.pdf_renderer import PdfPlanRenderer


class DefaultPlanRendererRegistry:
    """Builds the registry of built-in experiment plan export renderers."""

    @staticmethod
    def build() -> PlanRendererRegistry:
        return PlanRendererRegistry(
            {
                ExportFormat.DOCX: DocxPlanRenderer(),
                ExportFormat.PDF: PdfPlanRenderer(),
            }
        )

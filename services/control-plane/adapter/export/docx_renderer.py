from __future__ import annotations

from io import BytesIO

from application.artifact.export import (
    ExperimentPlanDocument,
    ExperimentPlanningReportDocument,
)
from docx import Document
from docx.shared import Pt
from sextans.contracts import BillOfMaterialsItem


class DocxPlanRenderer:
    """Renders experiment plan and planning report documents to Word (.docx)."""

    def render(
        self, document: ExperimentPlanDocument | ExperimentPlanningReportDocument
    ) -> bytes:
        if isinstance(document, ExperimentPlanningReportDocument):
            return self._render_planning_report(document)
        return self._render_plan(document)

    def _render_plan(self, document: ExperimentPlanDocument) -> bytes:
        doc = Document()
        self._set_metadata(doc, document)
        doc.add_heading(document.title, level=0)
        if document.summary:
            doc.add_paragraph(document.summary)
        if document.template_name:
            version = f"（v{document.template_version}）" if document.template_version else ""
            doc.add_paragraph(f"模板：{document.template_name}{version}")
        if document.objective:
            doc.add_paragraph(f"实验目的：{document.objective}")
        for section in document.sections:
            doc.add_heading(section.title, level=1)
            for line in section.content.splitlines() or [""]:
                doc.add_paragraph(line)
        if document.steps:
            doc.add_heading("实验步骤", level=1)
            for step in document.steps:
                heading = doc.add_paragraph()
                run = heading.add_run(f"{step.order}. {step.title}")
                run.bold = True
                if step.description:
                    doc.add_paragraph(step.description)
                if step.duration_min is not None:
                    doc.add_paragraph(f"预计耗时：{step.duration_min} 分钟")
        if document.materials:
            doc.add_heading("物料清单", level=1)
            table = doc.add_table(rows=1, cols=6)
            table.style = "Table Grid"
            headers = ("物料", "角色", "配比", "用量", "单位", "备注")
            for cell, text in zip(table.rows[0].cells, headers, strict=True):
                cell.text = text
            for material in document.materials:
                cells = table.add_row().cells
                values = (
                    material.name,
                    material.role,
                    self._ratio(material),
                    self._amount(material),
                    material.unit,
                    material.note,
                )
                for cell, text in zip(cells, values, strict=True):
                    cell.text = text
        if document.evidence_refs:
            doc.add_heading("文献依据", level=1)
            for ref in document.evidence_refs:
                doc.add_paragraph(ref, style="List Bullet")
        buffer = BytesIO()
        doc.save(buffer)
        return buffer.getvalue()

    @staticmethod
    def _set_metadata(
        doc: Document,
        document: ExperimentPlanDocument | ExperimentPlanningReportDocument,
    ) -> None:
        created = document.created_at.replace(tzinfo=None)
        props = doc.core_properties
        props.title = document.title
        props.author = "Sextans"
        props.subject = document.summary
        props.created = created
        props.modified = created
        props.last_modified_by = "Sextans"
        props.revision = 1
        for style_name in ("Normal",):
            style = doc.styles[style_name]
            style.font.size = Pt(10.5)

    @staticmethod
    def _ratio(material: BillOfMaterialsItem) -> str:
        if material.ratio is None:
            return ""
        rounded = round(material.ratio * 1000) / 10
        return f"{rounded:g}%"

    @staticmethod
    def _amount(material: BillOfMaterialsItem) -> str:
        if material.amount is None:
            return ""
        return f"{material.amount:g}"

    def _render_planning_report(
        self, document: ExperimentPlanningReportDocument
    ) -> bytes:
        doc = Document()
        self._set_metadata(doc, document)
        doc.add_heading(document.title, level=0)
        doc.add_paragraph("产物类型：实验规划报告")
        if document.summary:
            doc.add_paragraph(document.summary)

        doc.add_heading("目标", level=1)
        doc.add_paragraph(document.goal)
        doc.add_heading("模型依据", level=1)
        doc.add_paragraph(document.model_rationale)

        doc.add_heading("参数表", level=1)
        self._table(
            doc,
            ("参数", "数值"),
            [(key, f"{value:g}") for key, value in document.parameters],
        )

        doc.add_heading("指标与目标约束对照", level=1)
        self._table(
            doc,
            ("指标", "数值", "单位", "目标值", "容差"),
            [
                (
                    row.name,
                    self._number_text(row.value),
                    row.unit or "—",
                    self._number_text(row.target),
                    self._number_text(row.tolerance),
                )
                for row in document.metrics
            ],
        )

        doc.add_heading("规划章节", level=1)
        for section in document.sections:
            doc.add_heading(section.title, level=2)
            for line in section.content.splitlines() or [""]:
                doc.add_paragraph(line)

        doc.add_heading("核验结论与警告", level=1)
        doc.add_paragraph(f"确定性核验结论：{document.validation.status_label}")
        for warning in document.validation.warnings:
            doc.add_paragraph(f"警告：{warning}", style="List Bullet")
        for issue in document.validation.issues:
            doc.add_paragraph(f"核验提示：{issue}", style="List Bullet")
        for limitation in document.validation.limitations:
            doc.add_paragraph(f"适用范围说明：{limitation}", style="List Bullet")

        buffer = BytesIO()
        doc.save(buffer)
        return buffer.getvalue()

    @staticmethod
    def _table(doc: Document, headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
        table = doc.add_table(rows=1, cols=len(headers))
        table.style = "Table Grid"
        for cell, text in zip(table.rows[0].cells, headers, strict=True):
            cell.text = text
        for values in rows:
            cells = table.add_row().cells
            for cell, text in zip(cells, values, strict=True):
                cell.text = text

    @staticmethod
    def _number_text(value: float | None) -> str:
        return "" if value is None else f"{value:g}"

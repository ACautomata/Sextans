from __future__ import annotations

from io import BytesIO
from xml.sax.saxutils import escape

from application.artifact.export import (
    ExperimentPlanDocument,
    ExperimentPlanningReportDocument,
)
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sextans.contracts import BillOfMaterialsItem

FONT_NAME = "STSong-Light"


class ChinesePdfFontRegistrar:
    """Registers the built-in Simplified Chinese CID font once per process."""

    def __init__(self) -> None:
        self._registered = False

    def ensure_registered(self) -> str:
        if not self._registered:
            pdfmetrics.registerFont(UnicodeCIDFont(FONT_NAME))
            self._registered = True
        return FONT_NAME


PdfFontRegistrar = ChinesePdfFontRegistrar()


class PdfPlanRenderer:
    """Renders an experiment plan document to PDF with reportlab (deterministic output)."""

    def render(
        self, document: ExperimentPlanDocument | ExperimentPlanningReportDocument
    ) -> bytes:
        if isinstance(document, ExperimentPlanningReportDocument):
            return self._render_planning_report(document)
        return self._render_plan(document)

    def _render_plan(self, document: ExperimentPlanDocument) -> bytes:
        font = PdfFontRegistrar.ensure_registered()
        buffer = BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=18 * mm,
            rightMargin=18 * mm,
            topMargin=18 * mm,
            bottomMargin=18 * mm,
            title=document.title,
            author="Sextans",
            subject=document.summary,
            invariant=1,
        )
        styles = self._styles(font)
        story = self._story(document, styles)
        doc.build(story)
        return buffer.getvalue()

    @staticmethod
    def _styles(font: str) -> dict[str, ParagraphStyle]:
        return {
            "title": ParagraphStyle(
                "PlanTitle", fontName=font, fontSize=18, leading=24, spaceAfter=8
            ),
            "summary": ParagraphStyle(
                "PlanSummary", fontName=font, fontSize=10.5, leading=16, spaceAfter=6
            ),
            "meta": ParagraphStyle(
                "PlanMeta",
                fontName=font,
                fontSize=9.5,
                leading=14,
                textColor=colors.HexColor("#555555"),
                spaceAfter=4,
            ),
            "heading": ParagraphStyle(
                "PlanHeading",
                fontName=font,
                fontSize=13,
                leading=18,
                spaceBefore=10,
                spaceAfter=4,
            ),
            "step": ParagraphStyle(
                "PlanStep", fontName=font, fontSize=11, leading=16, spaceBefore=4
            ),
            "body": ParagraphStyle(
                "PlanBody", fontName=font, fontSize=10.5, leading=16, spaceAfter=2
            ),
            "cell": ParagraphStyle("PlanCell", fontName=font, fontSize=9.5, leading=13),
        }

    def _story(
        self, document: ExperimentPlanDocument, styles: dict[str, ParagraphStyle]
    ) -> list:
        story: list = [Paragraph(escape(document.title), styles["title"])]
        if document.summary:
            story.append(Paragraph(escape(document.summary), styles["summary"]))
        if document.template_name:
            version = f"（v{document.template_version}）" if document.template_version else ""
            story.append(
                Paragraph(
                    escape(f"模板：{document.template_name}{version}"), styles["meta"]
                )
            )
        if document.objective:
            story.append(Paragraph(escape(f"实验目的：{document.objective}"), styles["meta"]))
        for section in document.sections:
            story.append(Paragraph(escape(section.title), styles["heading"]))
            for line in section.content.splitlines() or [""]:
                story.append(Paragraph(escape(line), styles["body"]))
        if document.steps:
            story.append(Paragraph("实验步骤", styles["heading"]))
            for step in document.steps:
                story.append(
                    Paragraph(escape(f"{step.order}. {step.title}"), styles["step"])
                )
                if step.description:
                    story.append(Paragraph(escape(step.description), styles["body"]))
                if step.duration_min is not None:
                    story.append(
                        Paragraph(
                            escape(f"预计耗时：{step.duration_min} 分钟"), styles["meta"]
                        )
                    )
        if document.materials:
            story.append(Paragraph("物料清单", styles["heading"]))
            story.append(self._materials_table(document, styles))
        if document.evidence_refs:
            story.append(Paragraph("文献依据", styles["heading"]))
            for ref in document.evidence_refs:
                story.append(Paragraph(escape(f"· {ref}"), styles["body"]))
        story.append(Spacer(1, 6))
        return story

    def _materials_table(
        self, document: ExperimentPlanDocument, styles: dict[str, ParagraphStyle]
    ) -> Table:
        rows: list[list] = [
            [
                Paragraph(escape(text), styles["cell"])
                for text in ("物料", "角色", "配比", "用量", "单位", "备注")
            ]
        ]
        for material in document.materials:
            rows.append(
                [
                    Paragraph(escape(text), styles["cell"])
                    for text in (
                        material.name,
                        material.role,
                        self._ratio(material),
                        self._amount(material),
                        material.unit,
                        material.note,
                    )
                ]
            )
        table = Table(
            rows,
            repeatRows=1,
            colWidths=[42 * mm, 24 * mm, 20 * mm, 22 * mm, 16 * mm, 46 * mm],
        )
        table.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#BBBBBB")),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EEF2F7")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        return table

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
        font = PdfFontRegistrar.ensure_registered()
        styles = self._styles(font)
        return self._build_pdf(
            document.title, document.summary, self._planning_story(document, styles)
        )

    def _build_pdf(
        self, title: str, summary: str, story: list
    ) -> bytes:
        buffer = BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=18 * mm,
            rightMargin=18 * mm,
            topMargin=18 * mm,
            bottomMargin=18 * mm,
            title=title,
            author="Sextans",
            subject=summary,
            invariant=1,
        )
        doc.build(story)
        return buffer.getvalue()

    def _planning_story(
        self, document: ExperimentPlanningReportDocument, styles: dict[str, ParagraphStyle]
    ) -> list:
        story: list = [
            Paragraph(escape(document.title), styles["title"]),
            Paragraph("产物类型：实验规划报告", styles["meta"]),
        ]
        if document.summary:
            story.append(Paragraph(escape(document.summary), styles["summary"]))
        story.append(Paragraph("目标", styles["heading"]))
        story.append(Paragraph(escape(document.goal), styles["body"]))
        story.append(Paragraph("模型依据", styles["heading"]))
        story.append(Paragraph(escape(document.model_rationale), styles["body"]))

        story.append(Paragraph("参数表", styles["heading"]))
        story.append(
            self._simple_table(
                ("参数", "数值"),
                [(key, f"{value:g}") for key, value in document.parameters],
                [80 * mm, 94 * mm],
                styles,
            )
        )

        story.append(Paragraph("指标与目标约束对照", styles["heading"]))
        story.append(
            self._simple_table(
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
                [54 * mm, 28 * mm, 24 * mm, 34 * mm, 34 * mm],
                styles,
            )
        )

        story.append(Paragraph("规划章节", styles["heading"]))
        for section in document.sections:
            story.append(Paragraph(escape(section.title), styles["step"]))
            for line in section.content.splitlines() or [""]:
                story.append(Paragraph(escape(line), styles["body"]))

        story.append(Paragraph("核验结论与警告", styles["heading"]))
        story.append(
            Paragraph(
                escape(f"确定性核验结论：{document.validation.status_label}"), styles["body"]
            )
        )
        for warning in document.validation.warnings:
            story.append(Paragraph(escape(f"警告：{warning}"), styles["body"]))
        for issue in document.validation.issues:
            story.append(Paragraph(escape(f"核验提示：{issue}"), styles["body"]))
        for limitation in document.validation.limitations:
            story.append(Paragraph(escape(f"适用范围说明：{limitation}"), styles["body"]))
        story.append(Spacer(1, 6))
        return story

    @staticmethod
    def _simple_table(
        headers: tuple[str, ...],
        rows_data: list[tuple[str, ...]],
        widths: list,
        styles: dict[str, ParagraphStyle],
    ) -> Table:
        rows: list[list] = [
            [Paragraph(escape(text), styles["cell"]) for text in headers]
        ]
        for values in rows_data:
            rows.append([Paragraph(escape(text), styles["cell"]) for text in values])
        table = Table(rows, repeatRows=1, colWidths=widths)
        table.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#BBBBBB")),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EEF2F7")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]
            )
        )
        return table

    @staticmethod
    def _number_text(value: float | None) -> str:
        return "" if value is None else f"{value:g}"

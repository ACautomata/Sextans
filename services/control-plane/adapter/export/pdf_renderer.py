from __future__ import annotations

from io import BytesIO
from xml.sax.saxutils import escape

from application.artifact.export import ExperimentPlanDocument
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

    def render(self, document: ExperimentPlanDocument) -> bytes:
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

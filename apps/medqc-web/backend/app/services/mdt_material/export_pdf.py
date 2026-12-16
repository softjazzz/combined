"""将已审核的安全视图排成 A4 讨论稿，仅在内存中生成 PDF。"""

from __future__ import annotations

from io import BytesIO
from threading import Lock
from xml.sax.saxutils import escape

import fitz
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    BaseDocTemplate,
    CondPageBreak,
    Frame,
    LongTable,
    PageTemplate,
    Paragraph,
    TableStyle,
)

from .export_types import ExportBlocked, ExportTable, ExportView

_FONT = "MDT-CJK"
_FONT_LOCK = Lock()
_NAVY = HexColor("#17365D")
_TEAL = HexColor("#156580")
_BODY = HexColor("#243445")
_RULE = HexColor("#C6D3DC")
_MARGIN = 18 * mm
_WIDTH = A4[0] - 2 * _MARGIN
_SUP = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"
_SUB = "₀₁₂₃₄₅₆₇₈₉₊₋"
_SCRIPTS = str.maketrans(
    {
        **{ch: f"<super>{ch}</super>" for ch in _SUP},
        **{ch: f"<sub>{ch}</sub>" for ch in _SUB},
    }
)


def _register_font() -> None:
    # 使用已有 PyMuPDF 包的 TrueType 字体。ReportLab 按文档嵌入子集，
    # 不依赖服务端或阅览端安装中文字体，也无需出网取字体。
    with _FONT_LOCK:
        if _FONT in pdfmetrics.getRegisteredFontNames():
            return
        font = TTFont(_FONT, BytesIO(fitz.Font("cjk").buffer))
        face = font.face
        # Droid Sans Fallback 缺少部分单位符号。复用对应基础字形并排上下标，
        # PDF 的 ToUnicode 仍保留原始码位，可原样提取 μ、µ、10⁹/L 等。
        aliases = str.maketrans("µ−" + _SUP + _SUB, "μ-" + "0123456789+-" * 2)
        for code, glyph in aliases.items():
            face.charToGlyph[code] = face.charToGlyph[glyph]
            face.charWidths[code] = face.charWidths[glyph]
        pdfmetrics.registerFont(font)


def _paragraph(text: str, size: float, leading: float, color=_BODY, **options) -> Paragraph:
    glyphs = pdfmetrics.getFont(_FONT).face.charToGlyph
    if any(ord(ch) not in glyphs and not ch.isspace() for ch in text):
        raise ExportBlocked("PDF 字体缺少字形")
    # 只识别模板自身的换行、上下标，不允许输入改变样式或引用外部资源。
    markup = escape(text).replace("\n", "<br/>").translate(_SCRIPTS)
    style = ParagraphStyle(
        "MDT",
        fontName=_FONT,
        fontSize=size,
        leading=leading,
        textColor=color,
        wordWrap="CJK",
        **options,
    )
    return Paragraph(markup, style)


def _table(table: ExportTable) -> LongTable:
    total = sum(table.widths)
    data = [[_paragraph(label, 9, 14, _NAVY) for label in table.headers]]
    data.extend([_paragraph(cell, 9, 14) for cell in row] for row in table.rows)
    return LongTable(
        data,
        colWidths=[_WIDTH * width / total for width in table.widths],
        repeatRows=1,
        splitInRow=1,
        style=TableStyle(
            [
                # 白底合成为浅灰蓝，保留横跨表头的水印。
                ("BACKGROUND", (0, 0), (-1, 0), HexColor("#557D9B1A", hasAlpha=True)),
                ("GRID", (0, 0), (-1, -1), 0.45, _RULE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        ),
    )


def _template(view: ExportView) -> PageTemplate:
    header = _paragraph(view.declaration, 9, 13, _NAVY)
    footer = _paragraph(view.watermark, 8.5, 13, _TEAL)
    mark = view.watermark.partition(" · 导出人")[0]
    top = A4[1] - 12 * mm - header.wrap(_WIDTH, A4[1])[1]
    bottom = 12 * mm + footer.wrap(_WIDTH - 60, A4[1])[1]

    def on_page(canvas: Canvas, doc: BaseDocTemplate) -> None:
        canvas.saveState()
        canvas.translate(A4[0] / 2, A4[1] / 2)
        canvas.rotate(30)
        canvas.setFont(_FONT, 32)
        canvas.setFillColor(HexColor("#E8EFF2"))
        canvas.drawCentredString(0, 0, mark)
        canvas.restoreState()
        header.drawOn(canvas, _MARGIN, top)
        footer.drawOn(canvas, _MARGIN, 12 * mm)
        canvas.setStrokeColor(_TEAL)
        canvas.line(_MARGIN, top - 7, A4[0] - _MARGIN, top - 7)
        canvas.setStrokeColor(_RULE)
        canvas.line(_MARGIN, bottom + 7, A4[0] - _MARGIN, bottom + 7)
        canvas.setFillColor(_NAVY)
        canvas.setFont(_FONT, 9)
        canvas.drawRightString(A4[0] - _MARGIN, bottom - 9, f"第 {doc.page} 页")

    frame = Frame(
        _MARGIN,
        bottom + 19,
        _WIDTH,
        top - bottom - 38,
        leftPadding=0,
        rightPadding=0,
        topPadding=0,
        bottomPadding=0,
    )
    return PageTemplate(id="MDT", frames=[frame], onPage=on_page)


def render_pdf(view: ExportView) -> bytes:
    _register_font()
    stream = BytesIO()
    doc = BaseDocTemplate(stream, pagesize=A4, title="MDT", author="", creator="MDT")
    doc.addPageTemplates(_template(view))
    story = [
        _paragraph(view.title, 18, 26, _NAVY, keepWithNext=True),
        _paragraph(view.scope, 10, 17, _TEAL, spaceBefore=3),
    ]
    for section in view.sections:
        # 预留章节开头，避免 keepWithNext 把整张长表或整段长文推到新页。
        story.append(CondPageBreak(78 if section.paragraphs else 125))
        story.append(_paragraph(section.heading, 13, 20, _NAVY, spaceBefore=12))
        story.extend(_paragraph(text, 10.5, 17, spaceBefore=4) for text in section.paragraphs)
        for table in section.tables:
            story.append(CondPageBreak(93))
            if table.caption:
                story.append(_paragraph(table.caption, 10, 16, _TEAL, spaceBefore=7, spaceAfter=4))
            story.append(_table(table))
    doc.build(story)
    return stream.getvalue()

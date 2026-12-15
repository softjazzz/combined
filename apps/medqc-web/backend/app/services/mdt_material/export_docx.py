"""将同一份安全导出视图排版成可编辑的 A4 Word 文档。"""

from io import BytesIO
from itertools import chain

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from docx.text.paragraph import Paragraph

from .export_types import ExportTable, ExportView

_CONTENT = Mm(210 - 2 * 18)
_NAVY = "17365D"
_TEAL = "156580"
_TEXT = "243445"
_RULE = "C6D3DC"


def _styles(doc: WordDocument) -> None:
    for name, size, color, bold, before, after in (
        ("Normal", 10.5, _TEXT, False, 0, 4),
        ("Title", 18, _NAVY, True, 0, 4),
        ("MDT Scope", 10, _TEAL, False, 0, 5),
        ("Heading 1", 13, _NAVY, True, 9, 4),
        ("Caption", 10, _TEAL, True, 5, 3),
        ("MDT Table Header", 9, _NAVY, True, 3, 3),
        ("MDT Table Text", 9, _TEXT, False, 3, 3),
        ("Header", 9, _NAVY, False, 0, 0),
        ("Footer", 8.5, _TEAL, False, 0, 0),
    ):
        if name not in doc.styles:
            custom = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
            custom.base_style = doc.styles["Normal"]
        style = doc.styles[name]
        # 清除内置标题的主题字体，避免 Word 用主题覆盖显式中文字体。
        fonts = style.element.get_or_add_rPr().get_or_add_rFonts()
        fonts.attrib.clear()
        fonts.set(qn("w:eastAsia"), "微软雅黑")
        style.font.name = "Arial"
        style.font.size = Pt(size)
        style.font.bold = bold
        style.font.color.rgb = RGBColor.from_string(color)
        fmt = style.paragraph_format
        fmt.space_before, fmt.space_after = Pt(before), Pt(after)
        fmt.line_spacing = 1.2 if name == "Normal" else 1.05
        fmt.widow_control = True
        if name in {"Title", "Heading 1", "Caption", "MDT Scope", "MDT Table Header"}:
            fmt.keep_with_next = fmt.keep_together = True
    for name, side, color in (("Header", "bottom", _TEAL), ("Footer", "top", _RULE)):
        borders = OxmlElement("w:pBdr")
        rule = OxmlElement(f"w:{side}")
        rule.set(qn("w:val"), "single")
        rule.set(qn("w:sz"), "5")
        rule.set(qn("w:space"), "5")
        rule.set(qn("w:color"), color)
        borders.append(rule)
        props = doc.styles[name].element.get_or_add_pPr()
        props.insert_element_before(borders, "w:tabs", "w:spacing")
    for border in doc.styles["Title"].element.xpath("./w:pPr/w:pBdr"):
        border.getparent().remove(border)


def _watermark(header: Paragraph, label: str) -> None:
    # Word 的原生水印是页眉中的浮动 VML 文字，正文层下方居中。
    pict = parse_xml("""
        <w:pict xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office">
          <v:shapetype id="_x0000_t136" coordsize="21600,21600" o:spt="136"
                       path="m0,0l21600,0m0,21600l21600,21600e">
            <v:path textpathok="t"/>
            <v:textpath on="t" fitshape="t"/>
          </v:shapetype>
          <v:shape id="PowerPlusWaterMarkObject1" type="#_x0000_t136" fillcolor="#E8EFF2"
                   stroked="f" style="position:absolute;width:345pt;height:35pt;rotation:330;
                   z-index:-251654144;mso-position-horizontal:center;mso-position-horizontal-relative:page;
                   mso-position-vertical:center;mso-position-vertical-relative:page">
            <v:textpath style="font-family:微软雅黑;font-size:1pt" on="t" fitshape="t"/>
          </v:shape>
        </w:pict>""")
    pict[-1][0].set("string", label)
    header.add_run()._r.append(pict)


def _page_layout(doc: WordDocument, view: ExportView) -> None:
    section = doc.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin = section.right_margin = Mm(18)
    section.top_margin = section.bottom_margin = Mm(24)
    section.header_distance = section.footer_distance = Mm(11)
    header = section.header.paragraphs[0]
    header.add_run(view.declaration)
    _watermark(header, view.watermark.partition(" · 导出人")[0])

    # 完整水印保留为普通文字，兼容不显示背景图形的阅读器。
    footer = section.footer.paragraphs[0]
    stops = doc.styles["Footer"].paragraph_format.tab_stops
    stops.clear_all()
    stops.add_tab_stop(_CONTENT, WD_TAB_ALIGNMENT.RIGHT)
    footer.add_run(view.watermark)
    footer.add_run("\t第 ")
    for name, suffix in (("PAGE", " / "), ("NUMPAGES", " 页")):
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), name)
        footer._p.append(field)
        footer.add_run(suffix)


def _table(doc: WordDocument, data: ExportTable) -> None:
    if data.caption:
        doc.add_paragraph(data.caption, "Caption")
    table = doc.add_table(rows=0, cols=len(data.headers))
    table.autofit = False
    total = sum(data.widths)
    for col, weight in zip(table.columns, data.widths, strict=True):
        col.width = round(_CONTENT * weight / total)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        border = OxmlElement(f"w:{edge}")
        border.set(qn("w:val"), "single")
        border.set(qn("w:sz"), "4")
        border.set(qn("w:color"), _RULE)
        borders.append(border)
    table._tbl.tblPr.insert_element_before(borders, "w:tblLayout")
    for index, values in enumerate(chain((data.headers,), data.rows)):
        row = table.add_row()
        if index == 0:
            row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        # 数据行不锁行高，允许超过单页的记录自然续排。
        for cell, value in zip(row.cells, values, strict=True):
            if index == 0:
                shade = OxmlElement("w:shd")
                shade.set(qn("w:fill"), "EEF2F5")
                cell._tc.get_or_add_tcPr().append(shade)
            p = cell.paragraphs[0]
            p.style = "MDT Table Text" if index else "MDT Table Header"
            p.add_run(value)


def render_docx(view: ExportView) -> bytes:
    doc = Document()
    # 全新模板，无需保留库默认的作者、注释及模板时间。
    doc.core_properties._element.clear()
    _styles(doc)
    _page_layout(doc, view)
    doc.add_paragraph(view.title, "Title")
    doc.add_paragraph(view.scope, "MDT Scope")
    for section in view.sections:
        doc.add_paragraph(section.heading, "Heading 1")
        for text in section.paragraphs:
            doc.add_paragraph(text)
        for table in section.tables:
            _table(doc, table)
    output = BytesIO()
    doc.save(output)
    return output.getvalue()

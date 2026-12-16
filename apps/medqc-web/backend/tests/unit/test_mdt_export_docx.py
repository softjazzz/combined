"""回读合成 DOCX，验证分页约束、可见内容和文件属性。"""

from io import BytesIO
from zipfile import ZipFile

import pytest
from docx import Document
from docx.oxml.ns import qn

from app.services.mdt_material.export_docx import render_docx
from app.services.mdt_material.export_types import (
    ExportSection,
    ExportTable,
    ExportView,
)

DECLARATION = "AI 辅助生成，以原始病历为准，已由合成科主任审核。"
WATERMARK = "机密 · 仅限本次会诊讨论 · 导出人 主管医师 · 综合内科 · 2026-12-15 13:40"
LITERAL = ' <w:fldSimple w:instr="DDE"/> & <5\n=HYPERLINK("https://example.invalid") '
LONG_VALUE = "连续检验记录 3.6 mmol/L\n" * 100 + "最末值 4.1 mmol/L"


@pytest.fixture(scope="module")
def exported():
    table = ExportTable(
        caption="电解质趋势",
        headers=("采样时间", "记录"),
        rows=tuple((f"入院第 {day} 天", f"连续记录 {day}") for day in range(1, 101))
        + (("复核", LONG_VALUE),),
        widths=(25, 75),
    )
    view = ExportView(
        title="MDT 讨论材料",
        scope="院外远程　入院第 100 天",
        declaration=DECLARATION,
        watermark=WATERMARK,
        sections=(
            ExportSection("检验", (LITERAL,), (table,)),
            ExportSection("附录", ("合成资料",)),
        ),
    )
    return render_docx(view)


def test_repeated_page_furniture_and_a4(exported):
    doc = Document(BytesIO(exported))
    section = doc.sections[0]
    assert round(section.page_width.mm) == 210
    assert round(section.page_height.mm) == 297
    assert not section.different_first_page_header_footer
    assert not doc.settings.odd_and_even_pages_header_footer
    assert DECLARATION in section.header.paragraphs[0].text
    assert WATERMARK in section.footer.paragraphs[0].text
    background = section.header._element.xpath('.//*[local-name()="textpath"]/@string')
    assert background == ["机密 · 仅限本次会诊讨论"]
    fields = section.footer._element.xpath(".//w:fldSimple/@w:instr | .//w:instrText/text()")
    assert [name.strip() for name in fields] == ["PAGE", "NUMPAGES"]


def test_keep_headings_and_repeat_header_without_clipping_long_rows(exported):
    doc = Document(BytesIO(exported))
    assert [p.text for p in doc.paragraphs] == [
        "MDT 讨论材料",
        "院外远程　入院第 100 天",
        "检验",
        LITERAL,
        "电解质趋势",
        "附录",
        "合成资料",
    ]
    for name, index in (("Title", 0), ("Heading 1", 2), ("Caption", 4)):
        style = doc.paragraphs[index].style
        assert style.name == name
        assert style.paragraph_format.keep_with_next
    assert doc.styles["Normal"].element.rPr.rFonts.get(qn("w:eastAsia"))
    (table,) = doc.tables
    assert not table.autofit
    assert round(table.columns[1].width / table.columns[0].width) == 3
    assert table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert [c.text for c in table.rows[0].cells] == ["采样时间", "记录"]
    assert len(table.rows) == 102
    assert [c.text for c in table.rows[100].cells] == ["入院第 100 天", "连续记录 100"]
    assert table.rows[-1].cells[1].text == LONG_VALUE
    assert not table.rows[-1]._tr.xpath("./w:trPr/w:cantSplit | ./w:trPr/w:trHeight")


def test_text_cannot_create_fields_links_or_document_properties(exported):
    doc = Document(BytesIO(exported))
    assert not doc._element.xpath(".//w:fldSimple | .//w:instrText | .//w:hyperlink")
    assert not doc.core_properties.author
    assert not doc.core_properties.last_modified_by
    with ZipFile(BytesIO(exported)) as archive:
        for path in archive.namelist():
            if path.endswith(".rels"):
                assert b'TargetMode="External"' not in archive.read(path)
            if path.startswith("docProps/") and path.endswith(".xml"):
                metadata = archive.read(path).decode()
                assert all(s not in metadata for s in ("合成", "远程", "综合内科", "2026", "python-docx"))

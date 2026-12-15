"""用合成安全视图验证 MDT PDF 的分页、字体和可提取文字。"""

import fitz
import pytest

from app.services.mdt_material.export_pdf import render_pdf
from app.services.mdt_material.export_types import (
    ExportBlocked,
    ExportSection,
    ExportTable,
    ExportView,
)


def _view(section: ExportSection) -> ExportView:
    return ExportView(
        title="合成病例的讨论材料",
        scope="第 1 版 · 院外 · 回放 · 截至入院第 3 天 09:00",
        declaration="AI 辅助生成，以原始病历为准，已由合成科主任审核。",
        watermark="机密 · 仅限本次会诊讨论 · 导出人 主管医师 · 综合内科 · 2026-12-15 13:40",
        sections=(section,),
    )


def test_pdf_repeats_page_marks_and_table_headers_without_losing_rows():
    table = ExportTable(
        caption="肾功能趋势",
        headers=("时间", "项目", "结果", "单位", "参考范围", "标记"),
        rows=tuple(
            (f"入院第 {n} 天 09:00", "肌酐", f"{n}.25", "μmol/L", "42–97", "H") for n in range(101, 173)
        ),
        widths=(23, 22, 14, 14, 18, 9),
    )
    view = _view(ExportSection("3 关键检查检验", tables=(table,)))
    with fitz.open(stream=render_pdf(view), filetype="pdf") as doc:
        assert len(doc) >= 3
        assert all("合成" not in str(value) for value in doc.metadata.values())
        assert any(doc.extract_font(f[0])[3] for f in doc[0].get_fonts() if f[1] == "ttf")
        pages = []
        for page in doc:
            assert page.rect.width == pytest.approx(595, abs=1)
            assert page.rect.height == pytest.approx(842, abs=1)
            text = page.get_text()
            assert text.count("机密 · 仅限本次会诊讨论") == 2
            for label in (
                *table.headers,
                view.declaration,
                view.watermark,
                f"第 {page.number + 1} 页",
            ):
                assert label in text
            pages.append(text)
        assert view.scope in pages[0]
        assert table.caption in pages[0]
        assert [s for text in pages for s in text.splitlines() if s.endswith(".25")] == [
            row[2] for row in table.rows
        ]
        assert "".join(pages).count("μmol/L") == len(table.rows)


def test_pdf_splits_long_paragraph_and_oversize_row_preserving_literal_text():
    literal = "<b>升高</b> & <5 µmol/L，白细胞 8.3×10⁹/L，SpO₂ ≥95%"
    table = ExportTable(
        caption="原始记录",
        headers=("类别", "记录内容"),
        rows=(("转述", "病程记录。" * 900 + "最后一项"),),
        widths=(25, 75),
    )
    view = _view(ExportSection("诊疗经过", (literal + "\n" + "多学科讨论。" * 800,), (table,)))
    with fitz.open(stream=render_pdf(view), filetype="pdf") as doc:
        text = "".join("".join(page.get_text().split()).split(f"第{page.number + 1}页", 1)[1] for page in doc)
        assert "".join(literal.split()) + "多学科讨论。" * 800 in text
        assert text.count("记录内容") >= 2
        assert text.replace("类别记录内容", "").endswith("病程记录。" * 900 + "最后一项")


def test_pdf_rejects_unrenderable_text_instead_of_silently_dropping_it():
    with pytest.raises(ExportBlocked, match="缺少字形"):
        render_pdf(_view(ExportSection("章节", ("合成记录\U0001f9ea",))))

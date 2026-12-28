"""内存导出，不创建临时患者文件；三种格式共用同一份审核正文。"""
from base64 import b64encode
from datetime import datetime
from io import BytesIO
from xml.sax.saxutils import escape

from docx import Document
from docx.oxml.ns import qn
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import Paragraph, SimpleDocTemplate

from ..discharge_time import HOSPITAL_TIMEZONE
from .draft import NOTICE, TITLES


def export_review(meta, values):
    from ..clinical_demo_ward.clock import effective_hospital_now_aware

    completed = effective_hospital_now_aware().strftime("%Y-%m-%d %H:%M")
    lines = [
        "出院记录" if meta["mode"] == "replay" else "拟出院记录（草稿）", NOTICE,
        f"科室：{meta['department'] or '未提供'}",
        f"入院时间：{meta['admission']}", f"出院时间：{meta['discharge'] or '尚未登记'}",
    ]
    for key, title in TITLES.items():
        lines.append(f"【{title}】")
        lines.extend(values[key].splitlines())
    lines.append(f"审核完成时间：{completed}（非电子签名）")
    word, pdf = BytesIO(), BytesIO()
    doc = Document()
    font = doc.styles["Normal"]
    font.font.name = "宋体"
    font.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    body = ParagraphStyle("正文", fontName="STSong-Light", fontSize=11, leading=18, wordWrap="CJK")
    heading = ParagraphStyle("标题", parent=body, fontSize=14, spaceBefore=10, keepWithNext=True)
    story = []
    for i, line in enumerate(lines):
        title = i == 0 or line in {f"【{name}】" for name in TITLES.values()}
        doc.add_paragraph().add_run(line).bold = title
        story.append(Paragraph(escape(line), heading if title else body))
    doc.save(word)
    SimpleDocTemplate(pdf, pagesize=A4, title="出院记录").build(story)
    return {
        "text": "\n".join(lines),
        "docx": b64encode(word.getvalue()).decode(),
        "pdf": b64encode(pdf.getvalue()).decode(),
        "sections": {key: values[key] for key in TITLES},
        "completed_at": completed,
    }

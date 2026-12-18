"""按签署版本投影可交付内容。渲染层只接受安全视图，不能访问临床库和证据。"""

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Literal

from .export_privacy import redact_external
from .export_types import ExportBlocked, ExportSection, ExportTable, ExportView
from .snapshot import parse_time
from .validation import (
    _block_has_unallowed_directive,
    _exam_conclusion_has_directive,
    clean_text,
    has_directive,
    material_has_directive,
)

SCENES = {"internal": "院内", "external": "院外", "remote": "远程"}
_MODES = {"live": "在院实时", "replay": "回放", "post_discharge": "出院后复盘"}
_ORIGINS = {"doctor": "医生拟定", "ai": "AI 建议，医生采纳", "consultation": "会诊申请"}
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
# 只剔除显式内部坐标，保留诊断编码与临床数字。
_COORDINATE = r"(?:规则编号|规则坐标|rule_id|rule_code|rule_key)\s*[:：=]\s*[A-Za-z0-9_.:/-]+"
_COORDINATES = re.compile(rf"[\[【（(]\s*{_COORDINATE}\s*[\]】）)]|{_COORDINATE}", re.I)


@dataclass(frozen=True)
class ExportOptions:
    format: Literal["docx", "pdf", "text"]
    revision: int
    with_ai_appendix: bool = False


@dataclass(frozen=True, repr=False)
class ReviewedMaterial:
    content: dict
    version: int
    revision: int
    scene: str
    mode: str
    cutoff: datetime
    admission_time: datetime
    declaration: str
    exporter: str
    department: str
    exported_at: datetime
    patient_ids: tuple[str, ...] = ()
    staff_names: tuple[str, ...] = ()
    source_outdated: bool = False


def _plain(raw):
    if raw is None:
        return ""
    if not isinstance(raw, (str, int, float)):
        raise ExportBlocked()
    return " ".join(_CONTROL.sub("", str(raw)).split())


def build_export_view(material: ReviewedMaterial, options: ExportOptions) -> ExportView:
    if material_has_directive(material.content):
        raise ExportBlocked()
    if material.revision != options.revision or material.scene not in SCENES or material.mode not in _MODES:
        raise ExportBlocked()
    external = material.scene != "internal"
    if external and not material.patient_ids:
        raise ExportBlocked()

    def safe(raw, *, numeric_cell=False):
        value = _plain(raw)
        if external and value:
            value = redact_external(
                value,
                admission_time=material.admission_time,
                patient_ids=material.patient_ids,
                staff_names=material.staff_names,
                numeric_cell=numeric_cell,
            )
        return _plain(value)

    def narrative(raw, *, allow_verified_quote: bool = False):
        # 删除引用后可能拼接出姓名、日期等，按实际交付的全文脱敏。
        value = safe(clean_text(_COORDINATES.sub("", _plain(raw))))
        if not value or (not allow_verified_quote and has_directive(value)):
            raise ExportBlocked()
        return value

    def time(raw):
        dt = parse_time(raw)
        if dt is None:
            raise ExportBlocked()
        return safe(dt.strftime("%Y-%m-%d %H:%M"))

    def sentence(block, sec_name: str = ""):
        tags = []
        if block.get("inferred"):
            tags.append("AI 归纳")
        if block.get("source"):
            tags.append(safe(block["source"]))
        allow_quote = not _block_has_unallowed_directive(block, sec_name)
        return ("【" + " · ".join(tags) + "】" if tags else "") + narrative(block["text"], allow_verified_quote=allow_quote)

    body = material.content
    sections = []

    def section(heading, paragraphs, *tables):
        tables = tuple(t for t in tables if t.rows)
        lines = tuple(paragraphs)
        sections.append(
            ExportSection(heading, lines if lines or tables else ("本版未列出相关内容。",), tables)
        )

    def sentences(name):
        return [sentence(block, name) for block in body[name]]

    def table(name, caption, columns, widths):
        data = []
        for row in body[name]:
            cells = []
            for _, field in columns:
                raw = row.get(field)
                if field == "item_name":
                    raw = raw or row.get("item_code")
                if field in ("report_time", "prescribed_datetime"):
                    raw = raw or row.get("available_at")
                    cells.append(time(raw) if raw else "未记录")
                else:
                    numeric = field in ("reference_range", "value", "dose")
                    cell = safe(raw, numeric_cell=numeric) or "—"
                    if name == "exams" and field == "conclusion":
                        if _exam_conclusion_has_directive(cell):
                            raise ExportBlocked()
                    elif has_directive(cell):
                        raise ExportBlocked()
                    cells.append(cell)
            data.append(tuple(cells))
        return ExportTable(caption, tuple(label for label, _ in columns), tuple(data), widths)

    departments = "、".join(safe(d) for d in body["departments"]) or "未指定"
    section("1  病情概要", [f"拟请科室  {departments}", *sentences("summary")])
    section("2  诊疗经过", sentences("course"))
    labs = table(
        "labs",
        "检验结果与趋势",
        (
            ("时间", "report_time"),
            ("项目", "item_name"),
            ("结果", "value"),
            ("单位", "unit"),
            ("参考范围", "reference_range"),
            ("标记", "abnormal_indicator"),
        ),
        (23, 22, 14, 14, 18, 9),
    )
    exams = table(
        "exams",
        "检查与病理报告",
        (("时间", "report_time"), ("项目", "exam_name"), ("结论", "conclusion")),
        (23, 22, 55),
    )
    section("3  关键检查检验", sentences("key_findings"), labs, exams)
    if body["data_alerts"]:
        section(
            "3a  数据异常提示",
            (
                ("疑为记录错误，已阅 · " if a["is_error"] else "病情变化 · ") + sentence(a)
                for a in body["data_alerts"]
            ),
        )
    section("4  诊断与鉴别", sentences("diagnoses"))
    orders = table(
        "orders",
        "截止时点在用长期医嘱",
        (
            ("开立时间", "prescribed_datetime"),
            ("药品", "drug_name"),
            ("剂量", "dose"),
            ("单位", "unit"),
            ("频次", "frequency"),
            ("给药途径", "route"),
        ),
        (23, 27, 10, 10, 12, 18),
    )
    section("5  当前治疗与反应", sentences("treatment"), orders)
    section("6  既往会诊意见", sentences("prior_consults"))
    questions = []
    for n, (point, issue) in enumerate(zip(body["discussion_points"], body["issues"], strict=True), 1):
        if issue["point_index"] != n:
            raise ExportBlocked()
        questions.append(f"问题 {n} · {_ORIGINS[point['origin']]}    {narrative(point['text'])}")
        questions.append("矛盾与难点  " + sentence(issue["conflict"]))
        questions.extend(f"依据 {i}  {sentence(b)}" for i, b in enumerate(issue["evidence"], 1))
        if issue["ask_departments"]:
            questions.append("应答科室  " + "、".join(safe(d) for d in issue["ask_departments"]))
    section("7  难点与拟讨论问题", questions)
    focus = []
    for group in body["dept_focus"]:
        dept = safe(group["dept"])
        focus.extend(f"{dept} · {safe(item['check'])}    {sentence(item)}" for item in group["items"])
        if not group["items"]:
            focus.append(f"{dept} · {safe(group.get('empty_reason') or '未列出专科要点')}")
    section("8  各科关注点", focus or ["未指定拟请科室。"])
    gaps = ["质控缺口 · " + narrative(item) for item in body["gaps"]["qc"]]
    gaps.extend("科室清单 · " + narrative(item) for item in body["gaps"]["department_checklist"])
    gaps.extend(narrative(w) for w in body["warnings"])
    section("9  资料缺口", gaps or ["本次取材未列出资料缺口。"])
    if options.with_ai_appendix:
        hints = ["可能还需讨论 · " + line for line in sentences("extra_hints")]
        hints.extend(
            ("用药风险 · " if b["applicable"] else "用药风险，本例不适用 · ") + sentence(b)
            for b in body["rule_hints"]
        )
        if hints:
            section("附录 · AI 提示与用药风险", ["以下提示仅供讨论，未纳入正文。", *hints])

    scope = (
        f"第 {material.version} 版 · {SCENES[material.scene]} · {_MODES[material.mode]} · "
        f"截至{time(material.cutoff)}"
    )
    if material.source_outdated:
        scope += " · 原取材范围内资料已修订，以下为签署版本"
    watermark = (
        ("机密 · " if external else "")
        + "仅限本次会诊讨论 · 导出人 "
        + _plain(material.exporter)
        + " · "
        + safe(material.department)
        + " · "
        + material.exported_at.strftime("%Y-%m-%d %H:%M")
    )
    return ExportView(
        "MDT 讨论材料 · " + narrative(body["title"]["text"]),
        scope,
        material.declaration,
        watermark,
        tuple(sections),
    )


def render_export(view: ExportView, format: str) -> bytes:
    # 按需加载文件渲染库。复制纯文本不依赖字体和 Office。
    if format == "docx":
        from .export_docx import render_docx

        return render_docx(view)
    if format == "pdf":
        from .export_pdf import render_pdf

        return render_pdf(view)
    if format != "text":
        raise ExportBlocked()
    lines = [view.title, view.scope, view.declaration, view.watermark]
    for part in view.sections:
        lines.extend(("", part.heading, *part.paragraphs))
        for table in part.tables:
            lines.extend((table.caption, "\t".join(table.headers)))
            lines.extend("\t".join(row) for row in table.rows)
    return "\n".join(lines).encode("utf-8")

"""按签署版本投影可交付内容（MDT-SIMPLIFY-03）。

兼容新版六部分结构（schema_version == "mdt-v3"）与历史已签署九章节材料，绝不静默改写历史内容。
渲染层只接受安全视图，不能访问临床库和证据。
"""

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Literal

from .export_privacy import redact_external
from .export_types import ExportBlocked, ExportSection, ExportTable, ExportView
from .snapshot import parse_time
from .validation import clean_text

SCENES = {"internal": "院内", "external": "院外", "remote": "远程"}
_MODES = {"live": "在院实时", "replay": "回放", "post_discharge": "出院后复盘"}
_ORIGINS = {"doctor": "医生拟定", "ai": "AI 建议，医生采纳", "consultation": "会诊申请"}
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_COORDINATE = r"(?:规则编号|规则坐标|rule_id|rule_code|rule_key)\s*[:：=]\s*[A-Za-z0-9_.:/-]+"
_COORDINATES = re.compile(rf"[\[【（(]\s*{_COORDINATE}\s*[\]】）)]|{_COORDINATE}", re.I)


@dataclass(frozen=True)
class ExportOptions:
    format: Literal["docx", "pdf", "text", "json"]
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

    def narrative(raw, *, allow_empty: bool = False):
        value = safe(clean_text(_COORDINATES.sub("", _plain(raw))))
        if not value and not allow_empty:
            raise ExportBlocked()
        return value

    def time(raw):
        dt = parse_time(raw)
        if dt is None:
            raise ExportBlocked()
        return safe(dt.strftime("%Y-%m-%d %H:%M"))

    def optional_time(raw):
        if not raw:
            return "未记录"
        dt = parse_time(raw)
        return safe(dt.strftime("%Y-%m-%d %H:%M")) if dt else safe(raw)

    def sentence(block, sec_name: str = ""):
        del sec_name
        tags = []
        if block.get("inferred"):
            tags.append("AI 归纳")
        if block.get("source"):
            tags.append(safe(block["source"]))
        return ("【" + " · ".join(tags) + "】" if tags else "") + narrative(block["text"])

    body = material.content
    sections = []

    def section(heading, paragraphs, *tables):
        tables = tuple(t for t in tables if t.rows)
        lines = tuple(paragraphs)
        sections.append(
            ExportSection(heading, lines if lines or tables else ("本版未列出相关内容。",), tables)
        )

    def sentences(name):
        return [sentence(block, name) for block in (body.get(name) or [])]

    def table_from_rows(rows, caption, columns, widths):
        data = []
        for row in rows or ():
            cells = []
            for _, field in columns:
                raw = row.get(field)
                if field == "item_name":
                    raw = raw or row.get("item_code")
                if field == "specimen":
                    if row.get("specimen_status") == "conflict":
                        raw = f"{raw}（来源冲突待核）" if raw else "来源冲突（待核）"
                    else:
                        raw = raw or "未注明"
                if field in ("report_time", "prescribed_datetime", "stopped_at", "diagnosis_time", "time"):
                    if field in ("report_time", "prescribed_datetime"):
                        raw = raw or row.get("available_at")
                    cells.append(optional_time(raw) if field not in ("report_time", "prescribed_datetime") else (time(raw) if raw else "未记录"))
                else:
                    numeric = field in ("reference_range", "value", "dose")
                    cells.append(safe(raw, numeric_cell=numeric) or "—")
            data.append(tuple(cells))
        return ExportTable(caption, tuple(label for label, _ in columns), tuple(data), widths)

    def table(name, caption, columns, widths):
        return table_from_rows(body.get(name) or [], caption, columns, widths)

    def question_lines(*, legacy_style: bool) -> list[str]:
        lines: list[str] = []
        for n, (point, issue) in enumerate(zip(body["discussion_points"], body["issues"], strict=True), 1):
            if issue["point_index"] != n:
                raise ExportBlocked()
            if legacy_style:
                lines.append(f"问题 {n} · {_ORIGINS[point['origin']]}    {narrative(point['text'])}")
                lines.append("矛盾与难点  " + sentence(issue["conflict"]))
                lines.extend(f"依据 {i}  {sentence(b)}" for i, b in enumerate(issue["evidence"], 1))
                if issue.get("ask_departments"):
                    lines.append("应答科室  " + "、".join(safe(d) for d in issue["ask_departments"]))
            else:
                lines.append(f"讨论问题 {n}（{_ORIGINS[point['origin']]}）  {narrative(point['text'])}")
                lines.append("问题分析与分歧  " + sentence(issue["conflict"]))
                lines.extend(f"依据 {i}  {sentence(b)}" for i, b in enumerate(issue["evidence"], 1))
                if issue.get("ask_departments"):
                    lines.append("拟请应答科室  " + "、".join(safe(d) for d in issue["ask_departments"]))
        return lines

    def appendix_hints() -> list[str]:
        hints = ["可能还需讨论 · " + line for line in sentences("extra_hints")]
        hints.extend(
            ("用药风险 · " if b.get("applicable") else "用药风险，本例不适用 · ") + sentence(b)
            for b in (body.get("rule_hints") or [])
        )
        return hints

    departments = "、".join(safe(d) for d in (body.get("departments") or [])) or "未指定"
    # 仅以稳定的原始结构版本标志决定导出模板，绝不因历史稿新增 mdt_opinion 而误切换模板导致旧章节丢失。
    is_v3 = body.get("schema_version") == "mdt-v3" or ("patient_info" in body and "raw_diagnoses" in body)

    if is_v3:
        # 新版六部分结构：患者基本情况 / AI病情摘要 / AI诊疗经过 / 当前主要问题及MDT讨论重点 / 原始临床资料 / MDT讨论意见
        pinfo = body.get("patient_info") or {}
        basic_lines = [
            f"就诊科室  {safe(pinfo.get('department') or '未注明')}",
            f"拟邀 MDT 科室  {departments}",
        ]
        demo_parts = [p for p in (safe(pinfo.get("sex")), safe(pinfo.get("age"))) if p]
        if demo_parts:
            basic_lines.append("性别/年龄  " + " · ".join(demo_parts))
        if pinfo.get("admission_time"):
            basic_lines.append(f"入院时间  {optional_time(pinfo.get('admission_time'))}")
        if pinfo.get("discharge_time"):
            basic_lines.append(f"出院时间  {optional_time(pinfo.get('discharge_time'))}")
        if pinfo.get("hospital_days"):
            basic_lines.append(f"住院天数  {pinfo['hospital_days']} 天")
        raw_dx = body.get("raw_diagnoses") or []
        dx_table = table_from_rows(
            raw_dx,
            "原始结构化诊断（程序直出）",
            (
                ("诊断类型", "diagnosis_type"),
                ("诊断名称", "diagnosis_name"),
                ("来源", "diagnosis_source"),
                ("编码", "diagnosis_code"),
            ),
            (18, 46, 20, 16),
        )
        if not raw_dx and body.get("diagnoses"):
            basic_lines.extend(f"诊断摘录  {line}" for line in sentences("diagnoses"))
        elif not raw_dx:
            basic_lines.append("原始结构化诊断  本例暂无结构化诊断记录，请结合原始文书核对。")
        section("一、患者基本情况", basic_lines, dx_table)

        section("二、AI 病情摘要", sentences("summary"))
        # 治疗经过归纳与诊疗经过统一归入可编辑第三部分，不混入只读第五部分原始临床资料。
        course_lines = list(sentences("course"))
        if body.get("treatment"):
            course_lines.extend("治疗经过  " + line for line in sentences("treatment"))
        section("三、AI 诊疗经过", course_lines)

        questions = question_lines(legacy_style=False)
        if body.get("key_findings"):
            questions.extend("关键检验与检查摘录  " + line for line in sentences("key_findings"))
        for group in body.get("dept_focus") or []:
            dept = safe(group["dept"])
            for item in group.get("items") or []:
                questions.append(f"【{dept} · {safe(item['check'])}】{sentence(item)}")
        section("四、当前主要问题及 MDT 讨论重点", questions)

        # 第五部分：原始临床资料（程序直出）
        labs = table(
            "labs",
            "检验结果与趋势（原始记录）",
            (
                ("时间", "report_time"),
                ("标本", "specimen"),
                ("项目", "item_name"),
                ("结果", "value"),
                ("单位", "unit"),
                ("参考范围", "reference_range"),
                ("标记", "abnormal_indicator"),
            ),
            (18, 12, 22, 12, 12, 16, 8),
        )
        exams = table(
            "exams",
            "影像与病理检查报告（原始记录）",
            (("时间", "report_time"), ("检查项目", "exam_name"), ("报告结论", "conclusion")),
            (20, 24, 56),
        )
        orders_title = (
            "在用长期医嘱（截止时点原始记录）"
            if body.get("orders_stop_info_available", True)
            else "长期医嘱（截止前开立记录，部分条目缺停嘱/执行时间证据，是否仍在用待核）"
        )
        orders = table(
            "orders",
            orders_title,
            (
                ("开立时间", "prescribed_datetime"),
                ("药品", "drug_name"),
                ("剂量", "dose"),
                ("单位", "unit"),
                ("频次", "frequency"),
                ("给药途径", "route"),
                ("状态证据", "evidence_status"),
            ),
            (20, 24, 9, 9, 10, 12, 16),
        )
        stopped_orders = table_from_rows(
            body.get("stopped_orders") or [],
            "已停长期医嘱（截止前原始记录）",
            (("药品", "drug_name"), ("开立时间", "prescribed_datetime"), ("停嘱时间", "stopped_at")),
            (40, 30, 30),
        )
        consult_rows = [
            {
                "time": c.get("time"),
                "department": c.get("department") or "未注明科室",
                "status_label": (
                    "正式会诊意见"
                    if c.get("status") == "official_opinion"
                    else "会诊申请（未见正式回复）"
                    if c.get("status") == "request_only"
                    else "会诊记录（未分栏意见）"
                ),
                "content": c.get("opinion") or c.get("excerpt") or "",
            }
            for c in (body.get("raw_consultations") or [])
        ]
        consults_table = table_from_rows(
            consult_rows,
            "既往会诊记录及正式意见（原始记录）",
            (("时间", "time"), ("科室", "department"), ("类型", "status_label"), ("内容", "content")),
            (18, 16, 18, 48),
        )
        surgeries_table = table_from_rows(
            body.get("surgeries") or [],
            "手术与操作记录（原始记录）",
            (("时间", "time"), ("文书", "title"), ("摘要", "excerpt")),
            (20, 24, 56),
        )
        raw_notes = []
        if not consult_rows and body.get("prior_consults"):
            raw_notes.extend("既往会诊  " + line for line in sentences("prior_consults"))
        gaps = body.get("gaps") or {}
        raw_notes.extend("质控资料提示 · " + narrative(item) for item in (gaps.get("qc") or []))
        raw_notes.extend("来源/清单提示 · " + narrative(item) for item in (gaps.get("department_checklist") or []))
        raw_notes.extend(narrative(w) for w in (body.get("warnings") or []))
        section(
            "五、原始临床资料",
            raw_notes or ["以下为程序直接读取的截止时点原始临床资料。"],
            labs,
            exams,
            surgeries_table,
            orders,
            stopped_orders,
            consults_table,
        )

        opinion_block = body.get("mdt_opinion")
        opinion_text = narrative(opinion_block.get("text", ""), allow_empty=True) if isinstance(opinion_block, dict) else ""
        section("六、MDT 讨论意见", [opinion_text] if opinion_text else ["（由医生在讨论后填写）"])
        if options.with_ai_appendix:
            hints = appendix_hints()
            if hints:
                section("附录 · AI 提示与用药风险", ["以下提示仅供讨论，未纳入正文。", *hints])
    else:
        # 历史已签署/未签署九章节材料兼容渲染，绝不改写历史结构与原文，绝不为未实际点击的记录伪造“已阅”。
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
        if body.get("data_alerts"):
            section(
                "3a  数据异常提示",
                (
                    (
                        "疑为记录错误，已阅 · "
                        if (a.get("is_error") and a.get("acknowledged") is True)
                        else ("疑为记录错误 · " if a.get("is_error") else "病情变化 · ")
                    )
                    + sentence(a)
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
        section("7  难点与拟讨论问题", question_lines(legacy_style=True))
        focus = []
        for group in body.get("dept_focus") or []:
            dept = safe(group["dept"])
            focus.extend(f"{dept} · {safe(item['check'])}    {sentence(item)}" for item in group["items"])
            if not group["items"]:
                focus.append(f"{dept} · {safe(group.get('empty_reason') or '未列出专科要点')}")
        section("8  各科关注点", focus or ["未指定拟请科室。"])
        gaps = ["质控缺口 · " + narrative(item) for item in body["gaps"]["qc"]]
        gaps.extend("科室清单 · " + narrative(item) for item in body["gaps"]["department_checklist"])
        gaps.extend(narrative(w) for w in body["warnings"])
        section("9  资料缺口", gaps or ["本次取材未列出资料缺口。"])
        opinion_block = body.get("mdt_opinion")
        opinion_text = narrative(opinion_block.get("text", ""), allow_empty=True) if isinstance(opinion_block, dict) else ""
        if opinion_text:
            section("MDT 讨论意见", [opinion_text])
        if options.with_ai_appendix:
            hints = appendix_hints()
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
    if format == "docx":
        from .export_docx import render_docx

        return render_docx(view)
    if format == "pdf":
        from .export_pdf import render_pdf

        return render_pdf(view)
    if format == "json":
        import json

        payload = {
            "title": view.title,
            "scope": view.scope,
            "declaration": view.declaration,
            "watermark": view.watermark,
            "non_electronic_signature": True,
            "export_scope": {
                "default_excluded_fields": ["extra_hints", "rule_hints"],
                "included_clinical_notices": ["gaps", "warnings"],
            },
            "sections": [
                {
                    "section_index": idx,
                    "heading": part.heading,
                    "paragraphs": list(part.paragraphs),
                    "tables": [
                        {
                            "caption": tbl.caption,
                            "headers": list(tbl.headers),
                            "rows": [list(r) for r in tbl.rows],
                        }
                        for tbl in part.tables
                    ],
                }
                for idx, part in enumerate(view.sections, 1)
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    if format != "text":
        raise ExportBlocked()
    lines = [view.title, view.scope, view.declaration, view.watermark]
    for part in view.sections:
        lines.extend(("", part.heading, *part.paragraphs))
        for table in part.tables:
            lines.extend((table.caption, "\t".join(table.headers)))
            lines.extend("\t".join(row) for row in table.rows)
    return "\n".join(lines).encode("utf-8")

"""从已裁到同一病例、同一时点的材料生成准备页线索，不读取速读摘要。"""

import re
from collections import defaultdict
from datetime import timedelta, timezone

from ...schemas.mdt_material import (
    Clue,
    CoverageStatus,
    Gaps,
    PlanCounts,
    PreparedCase,
    SelectedScope,
    SourceCoverageItem,
)
from ..case_material_snapshot import fingerprint
from ..clinical_lab_trends import build_lab_trends
from .privacy import has_private_marker, preflight_document
from .snapshot import Snapshot, parse_time
from .sources import SourceSet

_SOURCE_NAMES = {"lab": "检验报告", "exam": "检查报告", "drug_order": "在用长期医嘱"}
_MENTIONS = {
    "lab": r"检验|血常规|肌酐|血红蛋白",
    "exam": r"检查|超声|病理|CT\b|MRI\b",
    "drug_order": r"用药|服用|停药|医嘱",
}
_SUSPECTED = re.compile(r"待排(?:除)?诊断[：:]\s*([^。；;\n]{1,60})")
_CHANGE = re.compile(r"新发|突发|好转|恶化|加重|较前|新增|转入|转出")
_OPINION = re.compile(r"会诊意见|会诊结论|建议|考虑|诊断|评估|复查|处理意见")
# 换行可能只为排版，必须把上一行的否定、时段和下一行的身份字段一起检查。
_SENTENCE = re.compile(r"[^。！？]+[。！？]?")


def suggestion_excerpts(snap: Snapshot, values: tuple[str, ...]) -> dict[str, list[dict]]:
    """每类最多两份，每份一句。只在建议请求内构造，不进入准备页或持久化。"""
    excerpts = {"会诊记录": [], "近 72 小时": []}
    recent = snap.cutoff_time - timedelta(hours=72)
    for index in range(len(snap.documents) - 1, -1, -1):
        doc = snap.documents[index]
        if doc["category"] == "consultation":
            source, pattern = "会诊记录", _OPINION
        elif doc["category"] == "course" and doc["dt"] >= recent:
            source, pattern = "近 72 小时", _CHANGE
        else:
            continue
        if len(excerpts[source]) >= 2 or doc.get("projection_incomplete"):
            continue
        # 先整篇预检再分句。只取脱敏前后原位置逐字一致的完整短句，避免截断标识或否定。
        safe = preflight_document(doc["content"], values)
        original = _SENTENCE.finditer(doc["content"])
        for number, (raw, clean) in enumerate(zip(original, _SENTENCE.finditer(safe)), 1):
            text = clean.group().strip()
            if (
                raw.group() != clean.group()
                or len(text) > 80
                or not pattern.search(text)
                or has_private_marker(text)
            ):
                continue
            timestamp = doc["dt"].isoformat()
            label = "既往会诊记录" if source == "会诊记录" else "近 72 小时病程"
            excerpts[source].append(
                {
                    "source": f"{label} · {timestamp} · 快照第{index + 1}份第{number}句",
                    "text": text,
                    "available_at": timestamp,
                }
            )
            break
    return excerpts


def _qc_clues(result: dict | None, snap: Snapshot, gaps: Gaps, clues: list[Clue], warnings: list[str]):
    # 已保存结果由带病例、来源和回执校验的客户只读入口提供。不要用任务开始时间代替完成时间。
    # 任务服务以 UTC 裸时间保存完成时间，与病历的本地时间约定不同。
    finished = parse_time((result or {}).get("completed_at"), naive_tz=timezone.utc)
    if (
        not result
        or result.get("state") != "ready"
        or not finished
        or not snap.admission_time <= finished < snap.cutoff_time
    ):
        warnings.append("未取得截止前可核实的质控结果，不能判断资料是否齐全。")
        return
    valid_ids = {key for doc in snap.documents for key in (doc["document_id"], *doc["aliases"])}
    if not result.get("is_complete"):
        warnings.append("截止前质控结果不完整，仅列出可核实的项目。")
    for item in result.get("items") or []:
        name = str(item.get("rule_name") or item.get("name") or "质控项目")
        status = item.get("status")
        refs = {
            ev.get("source_document_id") or ev.get("document_id")
            for ev in item.get("evidence_items") or []
            if isinstance(ev, dict)
        }
        if refs and not refs <= valid_ids:
            warnings.append("部分质控依据不在此次取材范围，已隐藏相关结论。")
            continue
        if status in {"data_gap", "uncertain", "needs_review"}:
            gaps.qc.append(f"{name}（{'资料不足' if status == 'data_gap' else '未能判断'}）")
        elif status == "non_compliant" and "会诊" in name and refs:
            clues.append(Clue(source="已保存质控", text=f"{name}存在已确认问题，请核对落实情况。"))


def _flag(row: dict) -> str:
    # 只转述报告中明确给出的异常标志，不猜测本地数字代码或自行推断正常范围。
    flag = str(row.get("abnormal_indicator") or "").strip()
    return (
        flag
        if flag.upper() in {"H", "L", "HH", "LL", "A", "↑", "↓", "高", "低", "异常", "偏高", "偏低"}
        else ""
    )


def _lab_groups(rows: list[dict]) -> dict:
    groups = defaultdict(list)
    for row in rows:
        # 单位不同不能串成一条曲线，缺编码时也不与有编码的同名项目混用。
        key = ("code", row["item_code"]) if row["item_code"] else ("name", row["item_name"])
        groups[(*key, row["unit"])].append(row)
    return groups


_COVERAGE_LABELS: dict[CoverageStatus, str] = {
    "available": "已获取",
    "empty_confirmed": "确认无记录",
    "pending_report": "已送检待回报",
    "unknown_coverage": "覆盖未知",
    "not_integrated": "暂未接入",
    "query_failed": "查询失败",
    "unauthorized": "无权限",
}
_DIAG_TABLE_NAMES = frozenset(
    {
        "diagnosis",
        "admission_record_diagnosis",
        "first_course_record_diagnosis",
        "discharge_record_diagnosis",
        "mr_diagnosis",
    }
)


def _coverage_item(
    source_key: str,
    label: str,
    status: CoverageStatus,
    *,
    count: int = 0,
    latest_time=None,
    basis: str = "",
) -> SourceCoverageItem:
    return SourceCoverageItem(
        source_key=source_key,
        label=label,
        status=status,
        status_label=_COVERAGE_LABELS[status],
        count=count,
        latest_time=latest_time,
        basis=basis,
    )


def _max_dt(items: list[dict], key: str):
    times = [row.get(key) for row in items if row.get(key) is not None]
    return max(times) if times else None


def build_mdt_lab_trends(
    labs: list[dict],
    *,
    admission_time=None,
    cutoff_time=None,
) -> dict:
    """仅基于已裁剪到 MDT 合法截止时点内的检验记录计算趋势，严禁混入截止后记录。"""
    cutoff_dt = parse_time(cutoff_time) if cutoff_time is not None else None
    admitted_dt = parse_time(admission_time) if admission_time is not None else None
    flat_rows: list[dict] = []
    for idx, row in enumerate(labs or ()):
        if not isinstance(row, dict):
            continue
        raw_time = row.get("report_time") or row.get("available_at")
        row_dt = parse_time(raw_time)
        if cutoff_dt is not None and (row_dt is None or row_dt > cutoff_dt):
            continue
        if admitted_dt is not None and row_dt is not None and row_dt < admitted_dt:
            continue
        is_conflict = row.get("specimen_status") == "conflict"
        specimen = "来源冲突（待核）" if is_conflict else str(row.get("specimen") or "").strip()
        time_iso = row_dt.isoformat() if row_dt is not None else str(raw_time or "")
        doc_id = str(row.get("fact_id") or row.get("document_id") or f"mdt-lab-{idx}")
        flat_rows.append(
            {
                "doc_type": "labtest_item_report",
                "document_id": doc_id,
                "source_title": "检验报告",
                "item_name": str(row.get("item_name") or "").strip(),
                "item_code": str(row.get("item_code") or "").strip(),
                "value": str(row.get("value") or "").strip(),
                "unit": str(row.get("unit") or "").strip(),
                "specimen": specimen,
                "record_time": time_iso,
                "reference_range": str(row.get("reference_range") or "").strip(),
                "abnormal_indicator": str(row.get("abnormal_indicator") or "").strip(),
                "test_id": str(row.get("test_id") or doc_id),
            }
        )
    admitted_str = admitted_dt.isoformat() if admitted_dt is not None else None
    return build_lab_trends(flat_rows, admitted_at=admitted_str)


def _build_source_coverage(snap: Snapshot, sources: SourceSet) -> list[SourceCoverageItem]:
    """按 7 态覆盖契约诚实输出 8 类 MDT 临床材料来源状态，不将缺表或未查到混淆为齐全。"""
    missing = set(sources.missing_tables or ()) | set(getattr(sources, "missing_optional_tables", ()) or ())
    avail = sources.availability or {}
    docs = list(snap.documents or ())

    admission_docs = [
        d
        for d in docs
        if d.get("category") == "admission"
        or d.get("kind") in {"admission_record", "first_course_record"}
    ]
    course_docs = [d for d in docs if d.get("category") == "course"]
    consult_docs = [d for d in docs if d.get("category") == "consultation"]
    diagnoses = list(getattr(sources, "diagnoses", ()) or ())
    path_exams = [e for e in sources.exams if e.get("source_table") == "pathology_exam_report"]
    regular_exams = [e for e in sources.exams if e.get("source_table") != "pathology_exam_report"]

    items: list[SourceCoverageItem] = []

    # 1. 入院记录 / 首次病程（不因其他类型文书存在而臆断本来源已确认无记录）
    if admission_docs:
        items.append(
            _coverage_item(
                "admission_record",
                "入院记录/首次病程",
                "available",
                count=len(admission_docs),
                latest_time=_max_dt(admission_docs, "dt"),
                basis=f"截止时点前已获取 {len(admission_docs)} 份入院/首程文书",
            )
        )
    else:
        items.append(
            _coverage_item(
                "admission_record",
                "入院记录/首次病程",
                "unknown_coverage",
                basis="截止时点前未见入院记录或首次病程，当前文书投影无法单独确认该表完整性",
            )
        )

    # 2. 日常 / 上级查房及病程记录
    if course_docs:
        items.append(
            _coverage_item(
                "course_records",
                "病程与查房记录",
                "available",
                count=len(course_docs),
                latest_time=_max_dt(course_docs, "dt"),
                basis=f"截止时点前已获取 {len(course_docs)} 份病程/查房文书",
            )
        )
    else:
        items.append(
            _coverage_item(
                "course_records",
                "病程与查房记录",
                "unknown_coverage",
                basis="截止时点前未见病程记录，当前文书投影无法单独确认该表完整性",
            )
        )

    # 3. 诊断信息
    if diagnoses:
        items.append(
            _coverage_item(
                "diagnoses",
                "诊断信息",
                "available",
                count=len(diagnoses),
                basis=f"已获取 {len(diagnoses)} 条结构化原始诊断",
            )
        )
    elif _DIAG_TABLE_NAMES <= missing:
        items.append(
            _coverage_item(
                "diagnoses",
                "诊断信息",
                "not_integrated",
                basis="结构化诊断表暂未接入",
            )
        )
    elif missing & _DIAG_TABLE_NAMES:
        items.append(
            _coverage_item(
                "diagnoses",
                "诊断信息",
                "unknown_coverage",
                basis="部分诊断表缺失，无法确认诊断覆盖完整性",
            )
        )
    else:
        items.append(
            _coverage_item(
                "diagnoses",
                "诊断信息",
                "empty_confirmed",
                basis="截止时点前结构化诊断表无记录",
            )
        )

    # 4. 检验报告
    lab_state = avail.get("lab")
    if sources.labs or lab_state == "available":
        items.append(
            _coverage_item(
                "lab_reports",
                "检验报告",
                "available",
                count=len(sources.labs),
                latest_time=_max_dt(sources.labs, "available_at"),
                basis=f"已获取 {len(sources.labs)} 条检验明细",
            )
        )
    elif lab_state == "missing":
        items.append(
            _coverage_item("lab_reports", "检验报告", "not_integrated", basis="检验报告结构化来源未接入")
        )
    elif lab_state == "empty":
        items.append(
            _coverage_item("lab_reports", "检验报告", "empty_confirmed", basis="截止时点前确认无有效检验报告")
        )
    else:
        items.append(
            _coverage_item("lab_reports", "检验报告", "unknown_coverage", basis="检验报告来源状态未知")
        )

    # 5. 病理报告（无明确送检依据时绝不猜测为 pending_report）
    if path_exams:
        items.append(
            _coverage_item(
                "pathology_reports",
                "病理报告",
                "available",
                count=len(path_exams),
                latest_time=_max_dt(path_exams, "available_at"),
                basis=f"已获取 {len(path_exams)} 份病理报告",
            )
        )
    elif "pathology_exam_report" in missing:
        items.append(
            _coverage_item(
                "pathology_reports",
                "病理报告",
                "not_integrated",
                basis="病理报告结构化来源未接入",
            )
        )
    else:
        items.append(
            _coverage_item(
                "pathology_reports",
                "病理报告",
                "empty_confirmed",
                basis="截止时点前未见病理报告记录",
            )
        )

    # 6. 影像 / 辅助检查
    if regular_exams:
        items.append(
            _coverage_item(
                "exam_reports",
                "影像/辅助检查",
                "available",
                count=len(regular_exams),
                latest_time=_max_dt(regular_exams, "available_at"),
                basis=f"已获取 {len(regular_exams)} 份检查报告",
            )
        )
    elif "exam_item_report" in missing:
        items.append(
            _coverage_item(
                "exam_reports",
                "影像/辅助检查",
                "not_integrated",
                basis="常规检查报告结构化来源未接入",
            )
        )
    elif avail.get("exam") == "empty" or (avail.get("exam") == "available" and not regular_exams):
        items.append(
            _coverage_item(
                "exam_reports",
                "影像/辅助检查",
                "empty_confirmed",
                basis="截止时点前确认无常规影像/检查报告",
            )
        )
    else:
        items.append(
            _coverage_item("exam_reports", "影像/辅助检查", "unknown_coverage", basis="检查报告来源状态未知")
        )

    # 7. 长期医嘱（区分来源是否已接入与单条医嘱的执行/停嘱证据完整度）
    order_state = avail.get("drug_order")
    order_stop_available = bool(getattr(sources, "order_stop_info_available", True))
    unconfirmed_count = int(
        getattr(
            sources,
            "unconfirmed_order_count",
            0 if order_stop_available else len(sources.orders),
        )
    )
    order_label = "在用长期医嘱" if order_stop_available else "长期医嘱"
    if sources.orders or order_state == "available":
        order_basis = (
            f"已接入长期医嘱来源，截止时点有 {len(sources.orders)} 项已证实执行长期医嘱"
            if order_stop_available
            else f"已接入长期医嘱来源，截止时点有 {len(sources.orders)} 项记录（其中 {unconfirmed_count} 项缺少明确执行或停嘱时间证据，是否仍在用待结合病程核实）"
        )
        items.append(
            _coverage_item(
                "drug_orders",
                order_label,
                "available",
                count=len(sources.orders),
                basis=order_basis,
            )
        )
    elif order_state == "missing":
        items.append(
            _coverage_item("drug_orders", "在用长期医嘱", "not_integrated", basis="住院用药医嘱表暂未接入")
        )
    elif order_state == "empty":
        items.append(
            _coverage_item("drug_orders", "在用长期医嘱", "empty_confirmed", basis="截止时点前无在用长期医嘱")
        )
    else:
        items.append(
            _coverage_item("drug_orders", "在用长期医嘱", "unknown_coverage", basis="长期医嘱来源状态未知")
        )

    # 8. 既往会诊记录（不因其他文书存在而推断会诊表已确认无记录）
    if consult_docs:
        items.append(
            _coverage_item(
                "consultations",
                "既往会诊记录",
                "available",
                count=len(consult_docs),
                latest_time=_max_dt(consult_docs, "dt"),
                basis=f"截止时点前已获取 {len(consult_docs)} 份会诊记录",
            )
        )
    else:
        items.append(
            _coverage_item(
                "consultations",
                "既往会诊记录",
                "unknown_coverage",
                basis="截止时点前未见既往会诊记录，当前文书投影无法单独确认会诊覆盖完整性",
            )
        )

    return items


def prepare_case(
    *, identity: dict, registration: dict, snap: Snapshot, sources: SourceSet, qc_result: dict | None
) -> PreparedCase:
    gaps, clues, warnings = Gaps(), [], list(snap.warnings)
    _qc_clues(qc_result, snap, gaps, clues, warnings)
    groups = _lab_groups(sources.labs)
    # 界面只摘选近期线索，完整记录均参与计数和指纹，保留同日多次结果。
    ranked = sorted(
        groups.values(),
        key=lambda rows: (sum(bool(_flag(row)) for row in rows), rows[-1]["available_at"]),
        reverse=True,
    )
    for rows in ranked[:4]:
        row = rows[-1]
        values = " → ".join(f"{r['value']} {_flag(r)}".strip() for r in rows[-3:])
        clues.append(
            Clue(
                source="检验报告",
                text=f"{row['item_name'] or row['item_code']} {values} {row['unit']}".strip(),
                available_at=row["available_at"],
            )
        )
    for row in sources.exams[-3:]:
        clues.append(
            Clue(
                source="检查报告",
                text=f"{row['exam_name']} · {row['conclusion']}",
                available_at=row["available_at"],
            )
        )
    if sources.orders:
        order_stop_available = bool(getattr(sources, "order_stop_info_available", True))
        unconfirmed_count = int(
            getattr(
                sources,
                "unconfirmed_order_count",
                0 if order_stop_available else len(sources.orders),
            )
        )
        order_clue_text = (
            f"截止时点有 {len(sources.orders)} 项已证实执行长期用药医嘱，实际使用情况请结合病程核对。"
            if order_stop_available
            else f"截止时点有 {len(sources.orders)} 项已开立长期用药医嘱（其中 {unconfirmed_count} 项缺少明确执行或停嘱时间证据，是否仍在用须结合病程核实）。"
        )
        clues.append(
            Clue(
                source="长期医嘱",
                text=order_clue_text,
            )
        )
    for key, status in sources.availability.items():
        if status == "available":
            continue
        label = _SOURCE_NAMES[key]
        reason = "缺少结构化来源" if status == "missing" else "截止前未见可用记录"
        gaps.department_checklist.append(f"{label} · {reason}")
        latest = next(
            (doc for doc in reversed(snap.documents) if re.search(_MENTIONS[key], doc["content"], re.I)), None
        )
        if latest:
            clues.append(
                Clue(
                    source="病程转述",
                    text=f"{label}相关内容仅见于文书，请核对原文。",
                    available_at=latest["dt"],
                )
            )
        else:
            clues.append(Clue(source="病历未见", text=f"未见可核实的{label}。"))
    if "pathology_exam_report" in sources.missing_tables:
        warnings.append("病理报告结构化来源不可用。")
    if "exam_item_report" in sources.missing_tables and sources.exams:
        warnings.append("常规检查报告来源不可用，当前仅有病理报告。")
    if not snap.documents:
        warnings.append("当前范围无可用病历文书，请核对截止时点和数据来源。")
    recent = snap.cutoff_time - timedelta(hours=72)
    changes = [d for d in snap.documents if d["dt"] >= recent and _CHANGE.search(d["content"])]
    if changes:
        clues.append(
            Clue(
                source="近 72 小时",
                text=f"{len(changes)} 份文书提及变化，需结合原文核对。",
                available_at=changes[-1]["dt"],
            )
        )
    past_consults = [d for d in snap.documents if d["category"] == "consultation"]
    if past_consults:
        clues.append(
            Clue(
                source="会诊记录",
                text=f"可见 {len(past_consults)} 份既往会诊记录，落实情况需核对后续病程和医嘱。",
                available_at=past_consults[-1]["dt"],
            )
        )
    for diagnosis in dict.fromkeys(v for d in snap.documents for v in _SUSPECTED.findall(d["content"])):
        clues.append(Clue(source="待排诊断", text=diagnosis))
    department = str(registration.get("admission_dept_name") or "").strip()
    anchor_dept = next(
        (
            a["department"]
            for a in snap.anchors
            if snap.anchor
            and a["anchor_type"] == snap.anchor["anchor_type"]
            and a["anchor_record_id"] == snap.anchor["anchor_record_id"]
        ),
        "",
    )
    defaults = [anchor_dept] if anchor_dept and "会诊" not in anchor_dept else []
    selected = SelectedScope(mode=snap.mode, cutoff_time=snap.cutoff_time, anchor=snap.anchor)
    intensive = sum(d["tier"] == "intensive" for d in snap.documents)
    # 纳入六部分实际展示的结构化诊断与患者基本情况，同时保留旧口径指纹兼容历史已存材料。
    displayed_patient_info = {
        "department": department,
        "discharge_department": str(registration.get("discharge_dept_name") or "").strip(),
        "sex": str(registration.get("sex") or "").strip(),
        "age": str(registration.get("age") or registration.get("age_year") or "").strip(),
        "admission_time": snap.admission_time,
        "discharge_time": (
            snap.discharge_time
            if (snap.discharge_time is not None and snap.cutoff_time >= snap.discharge_time)
            else None
        ),
    }
    legacy_labs = [
        {k: v for k, v in row.items() if k not in ("specimen", "specimen_status", "labtest_subject")}
        for row in sources.labs
    ]
    legacy_digest = fingerprint(
        [
            identity,
            sources.binding_key,
            selected.model_dump(),
            snap.admission_time,
            department,
            snap.documents,
            sources.availability,
            sources.missing_tables,
            legacy_labs,
            sources.exams,
            sources.orders,
            sources.stopped_orders,
            gaps.model_dump(),
            [c.model_dump() for c in clues],
        ]
    )
    digest = fingerprint(
        [
            identity,
            sources.binding_key,
            selected.model_dump(),
            snap.admission_time,
            department,
            displayed_patient_info,
            snap.documents,
            sources.availability,
            sources.missing_tables,
            getattr(sources, "diagnoses", ()),
            sources.labs,
            sources.exams,
            sources.orders,
            sources.stopped_orders,
            gaps.model_dump(),
            [c.model_dump() for c in clues],
        ]
    )
    return PreparedCase(
        admission_time=snap.admission_time,
        discharge_time=snap.discharge_time,
        department=department,
        default_mode=snap.default_mode,
        default_anchor_record_id=snap.default_anchor_record_id,
        anchors=snap.anchors,
        selected=selected,
        source_content_hash=digest,
        legacy_source_content_hash=legacy_digest,
        availability=sources.availability,
        source_coverage=_build_source_coverage(snap, sources),
        lab_trends=build_mdt_lab_trends(
            sources.labs,
            admission_time=snap.admission_time,
            cutoff_time=snap.cutoff_time,
        ),
        estimated_counts=PlanCounts(
            intensive_docs=intensive,
            light_docs=len(snap.documents) - intensive,
            lab_items=len(groups),
            lab_rows=len(sources.labs),
            exam_reports=len(sources.exams),
            gaps=len(gaps.qc) + len(gaps.department_checklist),
        ),
        prefill_reason="未取得可独立核实的会诊申请目的。",
        default_departments=defaults,
        clues=clues,
        gaps=gaps,
        warnings=list(dict.fromkeys(warnings)),
    )

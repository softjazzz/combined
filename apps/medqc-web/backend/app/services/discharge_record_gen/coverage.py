"""分来源材料覆盖预检（PRD V1.1 §4.0.2 & AC-01 & AC-02）。

只读消费当前病例 Material 与 Draft，按 7 类材料源逐项诚实输出覆盖状态：
- 严禁“已出院即标绿”或“30 分钟内同步即资料齐全”；
- 病理报告无明确送检依据时绝不显示“已送检待回报”；
- 出院带药处方四态与 verification.py 保持完全一致。
"""
from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Mapping, Sequence

from ..discharge_time import HOSPITAL_TIMEZONE
from ..frontpage_qc_v2.loader import is_discharge_diagnosis_type
from .draft import Draft, clean
from .facts import (
    TARGET,
    instant,
    is_post_cutoff_diagnosis,
    select_same_day_post_cutoff_grace_items,
    stamp,
)
from .sources import Material, valid

COVERAGE_STATUS_LABELS: dict[str, str] = {
    "available": "已获取",
    "empty_confirmed": "确认无记录",
    "pending_report": "已送检待回报",
    "unknown_coverage": "覆盖未知",
    "not_integrated": "暂未接入",
    "query_failed": "查询失败",
    "unauthorized": "无权限",
}

SOURCE_ORDER: tuple[tuple[str, str], ...] = (
    ("admission_record", "入院记录/首次病程"),
    ("course_records", "日常/上级查房及病程记录"),
    ("diagnoses", "诊断信息"),
    ("lab_reports", "检验报告"),
    ("pathology_reports", "病理报告"),
    ("exam_reports", "影像/辅助检查"),
    ("discharge_prescriptions", "出院带药处方"),
)

_ADMISSION_DOC_TYPES = frozenset({"admission_record", "first_course_record"})
_COURSE_DOC_TYPES = frozenset({
    "daily_course_record",
    "senior_course_record",
    "postsurg_firstcourse_record",
    "summary_record",
    "consultation_record",
})
_LAB_DOC_TYPES = frozenset({"labtest_item_report"})
_EXAM_DOC_TYPES = frozenset({"exam_item_report", "exam_master"})
_PATHOLOGY_REPORT_TYPES = frozenset({"pathology_exam_report"})
_PATHOLOGY_MASTER_TYPES = frozenset({"pathology_exam_master"})
_SAMPLING_DOC_TYPES = frozenset({
    "surgery_record",
    "mr_surgery",
    "daily_course_record",
    "senior_course_record",
    "postsurg_firstcourse_record",
    "summary_record",
})

# 与 native_tumor_pathology_execution.py / draft.py 保持一致的病理回报与送检识别口径。
_PATHOLOGY_PENDING_RE = re.compile(
    r"(?:待补|待出|待定|待完善|待诊断|待报告|待回报|待复核|未出|未回|未回报|未见|审核中|尚未|另报|后续正式报告|暂缺|未完成|初步|送检(?:病理|病检)?待)"
)
_PATHOLOGY_FORMAL_DX_IN_TEXT_RE = re.compile(
    r"(?:病理|病检)(?:诊断|回报|结果|提示|示|证实|考虑)(?:为|示|提示|[：:])?[^，,。；;\n]{0,16}"
    r"(?:癌|瘤|肉瘤|恶性|良性|增生|炎症|炎|结核|病变|阳性|阴性|腺|鳞|分化|浸润|转移|息肉|囊肿|溃疡|结石|坏死)"
)
_PATHOLOGY_SAMPLING_ACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:切除|取出|切取|留取|获取|取材|抽吸|灌洗|冲洗|刷检|活检).{0,48}"
        r"(?:标本|组织|病灶|肿物|阑尾|胆囊|灌洗液|冲洗液|胸水|腹水|积液|脱落细胞)?.{0,24}"
        r"(?:送病理(?:检查)?|送病检|送脱落细胞(?:学)?(?:检查)?|送细胞学(?:检查)?|送检)"
    ),
    re.compile(
        r"(?:标本|组织|病灶|肿物|阑尾|胆囊|灌洗液|冲洗液|胸水|腹水|积液|脱落细胞).{0,48}"
        r"(?:已送|送病理(?:检查)?|送病检|送脱落细胞(?:学)?(?:检查)?|送细胞学(?:检查)?|送检)"
    ),
    re.compile(r"(?:已|已经)(?:送病理(?:检查)?|送病检|送脱落细胞(?:学)?(?:检查)?|送细胞学(?:检查)?|送检)"),
)
_PATHOLOGY_SAMPLING_NEGATIVE_RE = re.compile(
    r"(?:"
    r"(?:不|未|无|未见|尚未|未予|未行|未记录|缺少|遗漏|拒绝|取消|放弃|暂缓).{0,18}"
    r"(?:取材|标本|送病理|送病检|送检)"
    r"|(?:拟|计划|建议|待|考虑|准备|预计|应|需|请|嘱).{0,18}"
    r"(?:取材|标本|送病理|送病检|送检)"
    r"|(?:取材|标本|送病理|送病检|送检).{0,18}"
    r"(?:不|未|无|未见|尚未|缺失|未记录|不详|拒绝|取消|放弃|暂缓|计划)"
    r")"
)


def _doc_kind(raw: Mapping[str, Any]) -> str:
    return clean(
        raw.get("doc_type")
        or raw.get("document_type")
        or raw.get("type")
        or raw.get("source_table")
    )


def _is_target_doc(raw: Mapping[str, Any]) -> bool:
    if raw.get("group_key") == "terminal":
        return True
    aliases = " ".join(
        clean(raw.get(k))
        for k in (
            "doc_type", "type", "document_type", "__document_type", "source_table",
            "document_title", "title", "doc_name", "label", "source_document_type",
        )
    )
    return bool(TARGET.search(aliases))


def _doc_time(raw: Mapping[str, Any]) -> tuple[datetime | None, str]:
    inner = raw.get("raw") if isinstance(raw.get("raw"), Mapping) else {}
    for container in (raw, inner):
        for key in (
            "report_datetime", "report_time", "record_time", "document_time",
            "event_time", "surgery_begin_time", "surgery_begin_datetime",
            "sort_time", "display_time",
        ):
            val = container.get(key)
            if not clean(val):
                continue
            parsed = stamp(val)
            if parsed is not None:
                return instant(parsed), str(parsed)
    return None, ""


def _latest_time_from_docs(docs: Sequence[Mapping[str, Any]]) -> str:
    best_dt: datetime | None = None
    best_str = ""
    for doc in docs:
        dt, text = _doc_time(doc)
        if dt is not None and (best_dt is None or dt > best_dt):
            best_dt = dt
            best_str = text
    return best_str


def _doc_text(doc: Mapping[str, Any]) -> str:
    inner = doc.get("raw") if isinstance(doc.get("raw"), Mapping) else {}
    parts: list[str] = []
    for container in (doc, inner):
        for key in (
            "content", "record_content", "surgery_process", "surgery_name",
            "diagnosis", "microscope_findings", "eye_findings", "specimen_name",
            "exam_impression", "exam_conclusion", "exam_findings", "item_name",
        ):
            val = clean(container.get(key))
            if val:
                parts.append(val)
    return "\n".join(dict.fromkeys(parts))


def _has_formal_pathology_dx(doc: Mapping[str, Any]) -> bool:
    inner = doc.get("raw") if isinstance(doc.get("raw"), Mapping) else {}
    dx = clean(doc.get("diagnosis") or inner.get("diagnosis"))
    micro = clean(doc.get("microscope_findings") or inner.get("microscope_findings"))
    if dx and not _PATHOLOGY_PENDING_RE.search(dx):
        return True
    if micro and not _PATHOLOGY_PENDING_RE.search(micro):
        return True
    body = clean(doc.get("content") or doc.get("record_content") or inner.get("record_content"))
    if body:
        for sent in re.split(r"[。！？；;\n]+", body):
            if _PATHOLOGY_FORMAL_DX_IN_TEXT_RE.search(sent) and not _PATHOLOGY_PENDING_RE.search(sent):
                return True
    return False


def _find_course_pathology_sampling_basis(docs: Sequence[Mapping[str, Any]]) -> str:
    """在手术记录及病程中查找明确已送检病理的肯定句，排除否定与计划句。"""
    for doc in docs:
        if _doc_kind(doc) not in _SAMPLING_DOC_TYPES:
            continue
        text = _doc_text(doc)
        if not text:
            continue
        for sent in re.split(r"[。！？；;\n]+", text):
            clause = sent.strip()
            if not clause:
                continue
            if _PATHOLOGY_SAMPLING_NEGATIVE_RE.search(clause):
                continue
            if any(pat.search(clause) for pat in _PATHOLOGY_SAMPLING_ACTION_PATTERNS):
                excerpt = clause if len(clause) <= 60 else clause[:59] + "…"
                return excerpt
    return ""


def _source_override(material: Material, source_key: str) -> Mapping[str, Any] | None:
    """支持调用方/适配器在 Material 上透传可选源状态（如 unauthorized/query_failed/not_integrated）。"""
    overrides = getattr(material, "source_statuses", None)
    if isinstance(overrides, Mapping):
        entry = overrides.get(source_key)
        if isinstance(entry, Mapping) and entry.get("status") in COVERAGE_STATUS_LABELS:
            return entry
    return None


def _make_entry(
    source_key: str,
    label: str,
    status: str,
    *,
    count: int = 0,
    latest_time: str = "",
    basis: str = "",
) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "label": label,
        "status": status,
        "status_label": COVERAGE_STATUS_LABELS[status],
        "count": count,
        "latest_time": latest_time,
        "basis": basis,
    }


def _evaluate_diagnoses_source(
    material: Material,
    draft: Draft,
    label: str,
    summary_warnings: list[str],
) -> dict[str, Any]:
    override = _source_override(material, "diagnoses")
    if override:
        return _make_entry(
            "diagnoses",
            label,
            str(override["status"]),
            count=int(override.get("count") or 0),
            latest_time=clean(override.get("latest_time")),
            basis=clean(override.get("basis")),
        )

    valid_dx = [
        r for r in material.diagnoses
        if valid(r) and not TARGET.search(clean(r.get("diagnosis_source")))
    ]
    discharge_dt = stamp(draft.meta.get("discharge")) if draft.meta.get("mode") == "replay" else None
    in_window_dx = [r for r in valid_dx if not is_post_cutoff_diagnosis(r, discharge_dt)]
    discharge_dx_rows = [r for r in in_window_dx if is_discharge_diagnosis_type(r.get("diagnosis_type"))]
    admission_dx_rows = [
        r for r in in_window_dx
        if "入院" in clean(r.get("diagnosis_type")) or clean(r.get("diagnosis_type")) == "初步诊断"
    ]
    has_discharge_dx = bool(discharge_dx_rows) or bool(clean((draft.direct.get("discharge_dx") or ("", ""))[0]))

    latest_dt: datetime | None = None
    latest_str = ""
    for row in in_window_dx:
        for k in ("diagnosis_time", "diagnosis_datetime"):
            parsed = stamp(row.get(k))
            if parsed is not None:
                dt = instant(parsed)
                if latest_dt is None or dt > latest_dt:
                    latest_dt = dt
                    latest_str = str(parsed)

    late_dx = bool(draft.meta.get("verification", {}).get("late_diagnosis"))

    # 核心约束：未取得出院诊断时必须标 unknown_coverage，绝不因“已出院”标绿。
    if not has_discharge_dx:
        if admission_dx_rows or material.admission_sources:
            basis = (
                f"已读取入院/初步诊断 {len(admission_dx_rows) or len(material.admission_sources)} 条，"
                "但未取得结构化出院诊断；诊断源端可能存在迟到新增或同键修订，当前覆盖未知，不可视为齐全"
            )
        else:
            basis = "未取得结构化入院或出院诊断；诊断源端可能存在迟到新增或同键修订，当前覆盖未知"
        if late_dx:
            basis += "；检出晚于出院时点的诊断记录（回放模式已排除），请核对历史版本"
        summary_warnings.append("诊断信息尚未取得结构化出院诊断（源端可能存在迟到新增或同键修订），请核实诊断口径")
        return _make_entry(
            "diagnoses",
            label,
            "unknown_coverage",
            count=len(in_window_dx),
            latest_time=latest_str,
            basis=basis,
        )

    basis = (
        f"已读取结构化诊断共 {len(in_window_dx)} 条（含出院诊断 {len(discharge_dx_rows)} 条）；"
        "注意：诊断源端仍可能存在迟到新增或同键修订，请以主管医师核定口径为准"
    )
    if late_dx:
        basis += "；检出晚于出院时点的诊断修订记录"
        summary_warnings.append("存在晚于出院时点的诊断记录，诊断源端可能发生迟到新增或同键修订，请核对历史版本")
    elif draft.meta.get("mode") == "inpatient":
        summary_warnings.append("在院拟出院阶段诊断仍可能继续修订，出院前请复核最新诊断")
    return _make_entry(
        "diagnoses",
        label,
        "available",
        count=len(in_window_dx),
        latest_time=latest_str,
        basis=basis,
    )


def _evaluate_pathology_source(
    material: Material,
    draft: Draft,
    valid_docs: Sequence[Mapping[str, Any]],
    label: str,
    summary_warnings: list[str],
) -> dict[str, Any]:
    override = _source_override(material, "pathology_reports")
    if override:
        return _make_entry(
            "pathology_reports",
            label,
            str(override["status"]),
            count=int(override.get("count") or 0),
            latest_time=clean(override.get("latest_time")),
            basis=clean(override.get("basis")),
        )

    report_docs = [d for d in valid_docs if _doc_kind(d) in _PATHOLOGY_REPORT_TYPES]
    master_docs = [d for d in valid_docs if _doc_kind(d) in _PATHOLOGY_MASTER_TYPES]
    formal_reports = [d for d in report_docs if _has_formal_pathology_dx(d)]
    empty_dx_reports = [d for d in report_docs if not _has_formal_pathology_dx(d)]
    latest_time = _latest_time_from_docs([*report_docs, *master_docs])

    # 1. 有正式病理报告且无空诊断行 -> available
    if formal_reports and not empty_dx_reports:
        return _make_entry(
            "pathology_reports",
            label,
            "available",
            count=len(formal_reports),
            latest_time=latest_time,
            basis=f"已取得正式病理诊断报告 {len(formal_reports)} 份",
        )

    # 2. 有部分正式报告且另有空诊断行 -> pending_report
    if formal_reports and empty_dx_reports:
        summary_warnings.append("病理报告尚有空诊断/待回报记录，请关注正式病理结果回报")
        return _make_entry(
            "pathology_reports",
            label,
            "pending_report",
            count=len(report_docs),
            latest_time=latest_time,
            basis=(
                f"已回报正式病理报告 {len(formal_reports)} 份，"
                f"另有 {len(empty_dx_reports)} 份病理报告行尚无正式病理诊断，待回报"
            ),
        )

    # 3. 无正式病理报告：仅当存在明确送检依据（空诊断行 / 病理送检单 / 病程明确送检）才标 pending_report
    if empty_dx_reports:
        summary_warnings.append("存在病理报告空诊断行尚未回报正式诊断，请勿提前推断病理结论")
        return _make_entry(
            "pathology_reports",
            label,
            "pending_report",
            count=len(empty_dx_reports),
            latest_time=latest_time,
            basis=f"病理报告表存在 {len(empty_dx_reports)} 条记录但未见正式病理诊断/镜下结论（空诊断行待回报）",
        )

    if master_docs:
        summary_warnings.append("已查见病理送检单但尚无正式病理报告回报，请勿提前推断病理结论")
        return _make_entry(
            "pathology_reports",
            label,
            "pending_report",
            count=len(master_docs),
            latest_time=latest_time,
            basis=f"存在明确病理送检单（pathology_exam_master）{len(master_docs)} 份，尚未见正式病理诊断回报",
        )

    # 若病程已直接记载了正式病理结论（但病理报告表未同步），不得标 pending_report，标 unknown_coverage
    if draft.has_in_stay_pathology_dx:
        summary_warnings.append("病程中提及病理结果但病理报告表未同步正式报告，请核查病理系统")
        return _make_entry(
            "pathology_reports",
            label,
            "unknown_coverage",
            count=0,
            latest_time="",
            basis="病程文书提及病理诊断结论，但病理报告表未同步正式报告，源表覆盖未知",
        )

    sampling_basis = _find_course_pathology_sampling_basis(valid_docs)
    if sampling_basis:
        summary_warnings.append("手术或病程明确记载标本送检病理且尚未见正式回报，请勿提前推断病理结论")
        return _make_entry(
            "pathology_reports",
            label,
            "pending_report",
            count=0,
            latest_time="",
            basis=f"手术/病程明确记载标本送检病理（依据：{sampling_basis}），尚未见正式病理诊断回报",
        )

    # AC-01 核心防错：病理表为空且无明确送检依据时，绝不可标 pending_report（“已送检待回报”）！
    has_clinical_docs = any(_doc_kind(d) in _SAMPLING_DOC_TYPES for d in valid_docs)
    if has_clinical_docs:
        return _make_entry(
            "pathology_reports",
            label,
            "empty_confirmed",
            count=0,
            latest_time="",
            basis="病理报告表为空，且已读取的手术及病程文书中未见病理送检依据",
        )
    return _make_entry(
        "pathology_reports",
        label,
        "unknown_coverage",
        count=0,
        latest_time="",
        basis="病理报告表为空，且缺乏病程/手术文书，无法确认是否存在病理送检",
    )


def _evaluate_prescriptions_source(
    material: Material,
    draft: Draft,
    label: str,
    summary_warnings: list[str],
) -> dict[str, Any]:
    override = _source_override(material, "discharge_prescriptions")
    if override:
        return _make_entry(
            "discharge_prescriptions",
            label,
            str(override["status"]),
            count=int(override.get("count") or 0),
            latest_time=clean(override.get("latest_time")),
            basis=clean(override.get("basis")),
        )

    rx = material.prescriptions if isinstance(material.prescriptions, Mapping) else {}
    raw_status = clean(rx.get("availability_status"))
    verified_status = clean(draft.meta.get("verification", {}).get("prescription"))

    headers, _items = rx.get("_draft_rows", ([], [])) if isinstance(rx.get("_draft_rows"), tuple) else ([], [])
    latest_dt: datetime | None = None
    latest_str = ""
    for row in headers:
        if not isinstance(row, Mapping):
            continue
        for key in ("reviewed_time", "reviewed_datetime", "prescribed_time", "prescribed_datetime", "order_time"):
            parsed = stamp(row.get(key))
            if parsed is not None:
                dt = instant(parsed)
                if latest_dt is None or dt > latest_dt:
                    latest_dt = dt
                    latest_str = str(parsed)

    item_count = sum(
        len(group.get("items", []))
        for group in (rx.get("prescriptions") or [])
        if isinstance(group, Mapping)
    )

    if raw_status == "unauthorized":
        summary_warnings.append("出院带药处方无读取权限，不可据此确认无带药")
        return _make_entry(
            "discharge_prescriptions",
            label,
            "unauthorized",
            count=0,
            latest_time="",
            basis="当前账号无权读取出院带药处方来源，不可按无带药处理",
        )

    if raw_status == "not_integrated":
        summary_warnings.append("出院带药处方源暂未接入，不可据此确认无带药")
        return _make_entry(
            "discharge_prescriptions",
            label,
            "not_integrated",
            count=0,
            latest_time="",
            basis="出院带药处方表暂未接入当前数据源，不可按无带药处理",
        )

    # 与 verification.py 四态严格一致：
    # 1. available: 处方有效且通过核验
    if verified_status == "available" and raw_status == "available" and not rx.get("is_truncated"):
        return _make_entry(
            "discharge_prescriptions",
            label,
            "available",
            count=item_count,
            latest_time=latest_str,
            basis=f"已核验有效出院带药处方明细 {item_count} 项",
        )

    # 2. empty_confirmed: 处方来源完整核验后确无有效出院带药处方
    if verified_status == "empty" and raw_status == "empty" and not rx.get("is_truncated"):
        return _make_entry(
            "discharge_prescriptions",
            label,
            "empty_confirmed",
            count=0,
            latest_time="",
            basis="已核验出院带药处方来源为空（确无有效处方，但仍须医生在核对区明确确认无带药依据）",
        )

    # 3. query_failed: 处方查询失败/503/超时/服务不可用（sources.py 503 会写入 availability_status="unavailable"）
    if raw_status in {"query_failed", "unavailable", "error", "timeout"} or rx.get("query_failed") is True:
        summary_warnings.append("出院带药处方查询失败，严禁直接确认无带药，请核实院内处方系统")
        return _make_entry(
            "discharge_prescriptions",
            label,
            "query_failed",
            count=0,
            latest_time="",
            basis="出院带药处方查询失败或来源服务不可用，不可据此确认无出院带药",
        )

    # 4. unknown_coverage: 截断、缺表/未保留、有效性无法核验、表头明细冲突等
    reason_detail = (
        "处方记录被截断" if rx.get("is_truncated")
        else f"来源状态为 {raw_status or '未知'} 或未通过有效性核验"
    )
    summary_warnings.append(f"出院带药处方覆盖不完整（{reason_detail}），严禁直接确认无带药")
    return _make_entry(
        "discharge_prescriptions",
        label,
        "unknown_coverage",
        count=item_count,
        latest_time=latest_str,
        basis=f"出院带药处方覆盖未知或未通过核验（{reason_detail}），不可据此确认无出院带药",
    )


def _evaluate_doc_bucket_source(
    material: Material,
    valid_docs: Sequence[Mapping[str, Any]],
    *,
    source_key: str,
    label: str,
    doc_types: frozenset[str],
    available_basis_tpl: str,
    missing_basis: str,
    summary_warnings: list[str],
    warn_on_missing: str = "",
) -> dict[str, Any]:
    override = _source_override(material, source_key)
    if override:
        return _make_entry(
            source_key,
            label,
            str(override["status"]),
            count=int(override.get("count") or 0),
            latest_time=clean(override.get("latest_time")),
            basis=clean(override.get("basis")),
        )

    matched = [d for d in valid_docs if _doc_kind(d) in doc_types]
    if matched:
        return _make_entry(
            source_key,
            label,
            "available",
            count=len(matched),
            latest_time=_latest_time_from_docs(matched),
            basis=available_basis_tpl.format(count=len(matched)),
        )
    if warn_on_missing:
        summary_warnings.append(warn_on_missing)
    return _make_entry(
        source_key,
        label,
        "unknown_coverage",
        count=0,
        latest_time="",
        basis=missing_basis,
    )


def build_material_coverage(
    material: Material,
    draft: Draft,
    *,
    refreshed_at: datetime | str | None = None,
) -> dict[str, Any]:
    """按 7 类材料源逐项生成覆盖预检结构（绝不因已出院或 30 分钟内同步默认标绿）。"""
    if isinstance(refreshed_at, datetime):
        refreshed_iso = refreshed_at.isoformat(timespec="seconds")
    elif isinstance(refreshed_at, str) and refreshed_at.strip():
        refreshed_iso = refreshed_at.strip()
    else:
        refreshed_iso = datetime.now(HOSPITAL_TIMEZONE).isoformat(timespec="seconds")

    raw_valid_docs = [
        doc for doc in material.documents
        if isinstance(doc, Mapping) and valid(doc) and not _is_target_doc(doc)
    ]
    # 已出院回放模式下按住院截点过滤超时文书（与 facts.py 共用同一同日宽限筛选 helper，避免双份口径漂移）。
    discharge_dt = stamp(draft.meta.get("discharge")) if draft.meta.get("mode") == "replay" else None
    if discharge_dt is not None:
        cutoff = instant(discharge_dt, end=True)
        in_window_timed: list[tuple[datetime, str, Mapping[str, Any]]] = []
        post_cutoff_timed: list[tuple[datetime, str, str, Mapping[str, Any]]] = []
        valid_docs: list[Mapping[str, Any]] = []
        for doc in raw_valid_docs:
            dt, _ = _doc_time(doc)
            kind = _doc_kind(doc)
            if dt is not None and dt > cutoff:
                post_cutoff_timed.append((dt, kind, _doc_text(doc), doc))
                continue
            valid_docs.append(doc)
            if dt is not None:
                in_window_timed.append((dt, kind, doc))
        admitted_grace, _ = select_same_day_post_cutoff_grace_items(
            in_window_timed,
            post_cutoff_timed,
            discharge_dt,
        )
        valid_docs.extend(admitted_grace)
    else:
        valid_docs = raw_valid_docs

    summary_warnings: list[str] = []
    sources: list[dict[str, Any]] = []

    for source_key, label in SOURCE_ORDER:
        if source_key == "admission_record":
            entry = _evaluate_doc_bucket_source(
                material,
                valid_docs,
                source_key=source_key,
                label=label,
                doc_types=_ADMISSION_DOC_TYPES,
                available_basis_tpl="已读取有效入院记录/首次病程 {count} 份",
                missing_basis="未查到有效入院记录或首次病程，可能尚未提交或未同步至 CDM",
                summary_warnings=summary_warnings,
                warn_on_missing="未查到有效入院记录或首次病程，请核对入院情况来源",
            )
        elif source_key == "course_records":
            entry = _evaluate_doc_bucket_source(
                material,
                valid_docs,
                source_key=source_key,
                label=label,
                doc_types=_COURSE_DOC_TYPES,
                available_basis_tpl="已读取日常/上级查房及病程记录 {count} 份",
                missing_basis="未查到有效日常/上级查房病程记录，可能尚未书写提交或未同步至 CDM",
                summary_warnings=summary_warnings,
                warn_on_missing="未查到有效病程记录，诊疗经过覆盖情况未知",
            )
        elif source_key == "diagnoses":
            entry = _evaluate_diagnoses_source(material, draft, label, summary_warnings)
        elif source_key == "lab_reports":
            entry = _evaluate_doc_bucket_source(
                material,
                valid_docs,
                source_key=source_key,
                label=label,
                doc_types=_LAB_DOC_TYPES,
                available_basis_tpl="已读取有效检验报告条目 {count} 条（检验结果可能分批回报）",
                missing_basis="未查到有效检验报告，可能未开具、待回报或未同步至 CDM",
                summary_warnings=summary_warnings,
            )
        elif source_key == "pathology_reports":
            entry = _evaluate_pathology_source(material, draft, valid_docs, label, summary_warnings)
        elif source_key == "exam_reports":
            entry = _evaluate_doc_bucket_source(
                material,
                valid_docs,
                source_key=source_key,
                label=label,
                doc_types=_EXAM_DOC_TYPES,
                available_basis_tpl="已读取有效影像/辅助检查报告 {count} 份",
                missing_basis="未查到有效影像/辅助检查报告，可能未开具、待回报或未同步至 CDM",
                summary_warnings=summary_warnings,
            )
        else:  # discharge_prescriptions
            entry = _evaluate_prescriptions_source(material, draft, label, summary_warnings)
        sources.append(entry)

    is_inpatient = draft.meta.get("mode") == "inpatient"
    inpatient_mode_notice = (
        "当前为在院拟出院模式：尚未取得正式出院时间，病程、检验、病理、出院诊断与出院带药处方仍可能继续更新，仅作拟稿参考；"
        "距上次查询时长（如 30 分钟内）仅作查询时效提示，不代表各来源资料齐全。"
        if is_inpatient
        else "当前为已出院回放模式：各来源按实际源表核验结果逐项展示，不因已出院默认资料齐全；"
        "诊断及延迟报告仍可能存在迟到同步或修订，距上次查询时长仅作查询时效提示。"
    )

    return {
        "refreshed_at": refreshed_iso,
        "refresh_mode": "cdm_reread",
        "his_live_sync": {
            "enabled": False,
            "status": "pending_field_validation",
            "label": "从院内系统更新（待现场同步验证，当前仅模拟状态）",
        },
        "inpatient_mode_notice": inpatient_mode_notice,
        "sources": sources,
        "summary_warnings": list(dict.fromkeys(summary_warnings)),
    }

"""运行病历质控核心执行器。

职责边界：
- 只消费已授权、按来源与住院三键隔离的快照材料，绝不回查生产正式库或写入终末评分；
- 严格按精确秒级医院本地时间 ``cutoff = running_as_of``（``Asia/Shanghai``）执行未来信息隔离；
- 医学语义判断完全交由既有 ``luxian_0609`` 执行器与 LLM 链路完成，绝不以正则/关键词替代医学语义；
- 集成严格五条件规则级结果复用缓存（``running_qc_cache.py``），仅复用确定性终态 S01/S02/S03；
- 完整保留既有试评入口（``TrialCase`` / ``load_trial_case`` / ``evaluate_trial`` / ``trial_view``）兼容。
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any, Iterable, Mapping, Sequence

from .case_identity import CaseRef
from .discharge_time import HOSPITAL_TIMEZONE, hospital_business_time
from .luxian_0609.basic_timeliness_facts import resolve_document_completion_time_scheme_b
from .luxian_0609.clinical_material_policy import (
    ADMISSION_R3_SECTION_FIELDS,
    is_valid_admission_record_content,
)
from .luxian_0609.customer_renderer import (
    ensure_seven_state_fields,
    summarize_seven_state_counts,
)
from .luxian_0609.evaluation_horizon import build_record_evaluation_horizon_snapshot
from .luxian_0609.execution import (
    aggregate_luxian_0609_orchestrated_results,
    prepare_luxian_0609_execution,
)
from .luxian_0609.phase_scope import partition_luxian_0609_rule_scope
from .luxian_0609.rule_contracts import load_luxian_0609_rule_contracts
from .luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY,
    CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY,
    CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY,
    CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,
    CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY,
    ROUTINE_LAB_ITEM_SOURCE_KEY,
    SnapshotSourceRows,
    SourceEvidenceUnavailable,
    digest_source_evidence,
    parse_strict_performed_time,
)
from .luxian_0609.source_registry import allowed_source_keys
from .luxian_0609_rule_master import load_luxian_0609_rule_master
from .running_qc_admission_contract import admission_diagnosis_key, admission_document_id
from .running_qc_cache import (
    RunningQcCacheKey,
    RunningQcCacheStore,
    build_maturity_signature,
    compute_evidence_digest,
    compute_model_prompt_digest,
)
from .running_qc_rules import (
    RUNNING_PHASE1_ADAPTED_RULE_IDS,
    get_running_qc_rule_adaptation,
    partition_running_rule_ids,
)
from .validation_material_source import is_explicitly_invalid_document_status

RUNNING_QC_ENGINE_VERSION = "running-qc-engine-v2"

# 仅安排第一阶段基础试评预览；时限结论、医学语义和评分逻辑仍由已有执行器负责。
CONTENT = {
    "LX0609-01-01-02": ("admission_record", "admission_record_diagnosis"),
    "LX0609-01-02-02": ("first_course_record", "first_course_record_diagnosis"),
    "LX0609-12-01-01": ("admission_record", "first_course_record"),
}
_SENIOR = "senior_course_record"
_COURSE_FREQUENCY = frozenset({"LX0609-02-01-03", "LX0609-02-01-04", "LX0609-02-01-05"})
_FIRST_COURSE_TIMER = "LX0609-01-02-01"
TIMERS = {
    _FIRST_COURSE_TIMER: (8, "first_course_record"),
    "LX0609-01-01-01": (24, "admission_record"),
    "LX0609-02-01-01": (48, "senior_course_record"),
    "LX0609-02-01-02": (72, "senior_course_record"),
}
STATUSES = {"VERIFIED", "HIGH", "NEW", "POSSIBLE", "LEAVING", "OUT", "CONFLICT"}

# 保持 clinical_roster_v1 核心 8 源集合完全不变，确保既有试评兼容。
DOCUMENTS = frozenset(
    {
        "admission_record",
        "first_course_record",
        "senior_course_record",
        "daily_course_record",
        "discharge_record",
        "admission_record_diagnosis",
        "first_course_record_diagnosis",
        "diagnosis",
    }
)

# 运行质控 A+B+C+可适配D 完整物理与受控来源集合。
RUNNING_CLINICAL_SOURCES = frozenset(
    {
        *DOCUMENTS,
        "admission_record_tcm_diagnosis",
        "consultation_record",
        "surgery_record",
        "anesthesia_record",
        "presurg_summary",
        "presurg_discussion",
        "postsurg_firstcourse_record",
        "surgery_application",
        "surgery_safecheck_record",
        "consent_form",
        "surgery_inform_consent",
        "preane_surveil_record",
        "postane_surveil_record",
        "summary_record",
        "handoff_record",
        "handover_record",
        "transfer_in_record",
        "transfer_out_record",
        "inpat_nondrug_order",
        "inpat_drug_order",
        "exam_master",
        "exam_item_report",
        "labtest_master",
        "labtest_item_report",
        "pathology_exam_master",
        "pathology_exam_report",
        "rescue_record",
        "crisis_value_record",
        "physician_change_event",
        "nursing_record",
        "death_record",
        "bloodtrans_record",
        CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY,
        CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,
        CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY,
        CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY,
        ROUTINE_LAB_ITEM_SOURCE_KEY,
    }
)

# 同步侧 V5/V6 Cache 原始报告白名单（保留原 source='cache' 归属，严禁重标为 clinical）
RUNNING_CACHE_SOURCES = frozenset(
    {
        "labtest_master",
        "labtest_item_report",
        "exam_item_report",
    }
)

_ROW_TIME_FIELDS = (
    "record_time",
    "record_datetime",
    "submit_time",
    "submit_datetime",
    "report_time",
    "report_datetime",
    "review_datetime",
    "prescribed_datetime",
    "planned_start_datetime",
    "start_time",
    "order_time",
    "surgery_begin_time",
    "surgery_begin_datetime",
    "surgery_end_time",
    "surgery_end_datetime",
    "anesthesia_begin_datetime",
    "anesthesia_end_datetime",
    "last_modified_datetime",
    "update_time",
    "diagnosis_datetime",
    "diagnosis_time",
    "diagnosis_uptime",
    "request_time",
    "request_datetime",
    "consultation_time",
    "sample_datetime",
    "received_datetime",
    "test_datetime",
    "specimen_received_time",
    "at",
    "seen",
    "modified_at",
)
_FUTURE_STOP_FIELDS = (
    "stop_datetime",
    "order_stop_datetime",
    "stop_time",
    "end_datetime",
    "order_end_time",
    "planned_end_datetime",
    "canceled_datetime",
)
_SEVERITY_TERMINAL_MARKERS = ("解除", "停止", "停病危", "停病重")
_SEVERITY_CANCELLED_MARKERS = ("取消", "撤销", "作废")
_EFFECTIVE_ORDER_STATUSES = frozenset({"新开", "执行中", "执行", "核实", "停止", "已停止"})
_STOPPED_ORDER_STATUSES = frozenset({"停止", "已停止"})
_EXCLUDED_ORDER_STATUSES = frozenset(
    {"取消", "撤销", "作废", "已取消", "已撤销", "已作废", "未执行"}
)


def _instant_cutoff(raw: str) -> datetime:
    """校验医院本地（+08:00）整秒级截断/核验时刻（如午夜 00:00:00+08:00）。"""
    if not isinstance(raw, str) or not raw:
        raise ValueError("expected local second precision")
    value = datetime.fromisoformat(raw)
    if (
        value.utcoffset() != timedelta(hours=8)
        or value.isoformat(timespec="seconds") != raw
    ):
        raise ValueError("expected local second precision")
    return value.astimezone(HOSPITAL_TIMEZONE)


def _instant(raw: str) -> datetime:
    """校验医院本地（+08:00）时间戳，兼容 PostgreSQL 整秒与微秒精度且保留完整微秒不做截断。"""
    if not isinstance(raw, str) or not raw or ("T" not in raw and " " not in raw):
        raise ValueError("expected local timestamp")
    value = datetime.fromisoformat(raw)
    if value.utcoffset() != timedelta(hours=8):
        raise ValueError("expected local +08:00 timezone")
    expected = (
        value.isoformat(timespec="microseconds")
        if value.microsecond
        else value.isoformat(timespec="seconds")
    )
    if raw != expected:
        # 允许 1~5 位小数秒的合法 ISO-8601 写法，但必须带完整 +08:00 且无日期缺省
        if not (raw.endswith("+08:00") and "." in raw and value.microsecond >= 0):
            raise ValueError("expected local second or microsecond precision")
    return value.astimezone(HOSPITAL_TIMEZONE)


_CONTENT_ONLY_NON_EVENT_TIME_FIELDS = frozenset(
    {
        "at",
        "round_time",
        "round_datetime",
        "consultation_time",
        "consultation_datetime",
        "completion_time",
        "record_time",
        "record_datetime",
        "submit_time",
        "submit_datetime",
        "seniorphy_sign_datetime",
        "last_modified_datetime",
        "last_modified_time",
        "update_time",
        "modified_at",
        "updated_at",
        "seen",
        "seen_exact",
        "request_time",
        "request_datetime",
    }
)


def _validate_material_status(kind: str, data: Mapping[str, Any]) -> None:
    """统一结构化状态校验：拒绝明确作废/删除状态及非文本异常状态（如 0 / false），禁止猜测编码语义。

    Save、NULL 仅保留原始状态，不视为已审核或已签署。
    """
    for doc_col in ("document_status", "documentstatus", "record_status"):
        if doc_col in data and data[doc_col] is not None:
            val = data[doc_col]
            if not isinstance(val, str) or is_explicitly_invalid_document_status(val):
                raise ValueError("invalid document status")
    if kind in {"exam_item_report", "labtest_item_report"}:
        if "report_status" in data and data["report_status"] is not None:
            val = data["report_status"]
            if not isinstance(val, str) or is_explicitly_invalid_document_status(val):
                raise ValueError("invalid document status")
    elif kind == "labtest_master":
        if "labtest_result_status" in data and data["labtest_result_status"] is not None:
            val = data["labtest_result_status"]
            if not isinstance(val, str) or is_explicitly_invalid_document_status(val):
                raise ValueError("invalid document status")


def _normalize_r3_admission_material(
    data: Mapping[str, Any],
    ref: CaseRef,
    cutoff: datetime,
    *,
    mat_key: str,
    guard_revision: int | None,
) -> tuple[dict[str, Any], str, list[tuple[str, dict[str, Any], tuple[str, str, str]]]]:
    """按 R3 合同逐文书规范化入院记录（完整 document_id、结构化 sections 与独立 diagnoses）。

    红线：
    - 严禁跨文书拼接或从其他病程补齐缺失章节；
    - Save / NULL 保留原始状态且 review_verified=False，绝不视为已审核；
    - data.diagnoses 独立返回并按 (document_id, source_table, diagnosis_id) 去重，绝不拼入正文，也不构造入院依据。
    """
    cutoff_local = hospital_business_time(cutoff)
    merged = {**data, **ref.as_dict()}
    doc_id = admission_document_id(data, mat_key, guard_revision)
    if doc_id:
        merged["document_id"] = doc_id

    origin = merged.get("content_origin")
    if origin is not None and str(origin).strip() not in {"original", "structured"}:
        raise ValueError("invalid admission content_origin")

    raw_status = merged.get("document_status")
    if "review_verified" not in merged:
        merged["review_verified"] = False
    elif raw_status is None or (isinstance(raw_status, str) and raw_status.strip() in {"", "Save"}):
        merged["review_verified"] = False

    raw_sections = merged.get("sections")
    if raw_sections is not None:
        if not isinstance(raw_sections, Mapping):
            raise ValueError("invalid admission sections")
        normalized_sections: dict[str, str] = {}
        for sec_k, sec_v in raw_sections.items():
            if sec_v is None:
                continue
            if not isinstance(sec_v, str):
                raise ValueError("invalid admission sections")
            if not sec_v.strip():
                continue
            normalized_sections[sec_k] = sec_v
            if sec_k in ADMISSION_R3_SECTION_FIELDS:
                existing_val = merged.get(sec_k)
                if isinstance(existing_val, str) and existing_val.strip():
                    if existing_val.strip() != sec_v.strip():
                        raise ValueError("admission section conflict")
                else:
                    merged[sec_k] = sec_v
        merged["sections"] = normalized_sections

    projected_diagnoses: list[tuple[str, dict[str, Any], tuple[str, str, str]]] = []
    raw_diagnoses = merged.get("diagnoses")
    if raw_diagnoses is not None:
        if not isinstance(raw_diagnoses, list):
            raise ValueError("invalid admission diagnoses")
        seen_in_doc: set[tuple[str, str]] = set()
        sanitized_dx_list: list[dict[str, Any]] = []
        for dx in raw_diagnoses:
            if not isinstance(dx, Mapping):
                raise ValueError("invalid admission diagnoses")
            src_table, dx_id = admission_diagnosis_key(dx, doc_id, cutoff)
            if (src_table, dx_id) in seen_in_doc:
                raise ValueError("duplicate admission diagnosis")
            seen_in_doc.add((src_table, dx_id))
            if any(k in dx and dx[k] is not None and str(dx[k]).strip() != v for k, v in ref.as_dict().items()):
                raise ValueError("document identity mismatch")
            dx_del = dx.get("is_deleted")
            if dx_del is True or str(dx_del or "").strip().lower() in {"1", "true", "yes"}:
                raise ValueError("invalid document status")
            _validate_material_status(src_table, dx)
            if _value_after_cutoff(dx.get("last_modified_time"), cutoff_local):
                raise ValueError("invalid frozen material")
            dx_copy = {
                k: v
                for k, v in dx.items()
                if k != "is_deleted" and v is not None
            }
            sanitized_dx_list.append(dx_copy)
            dx_row = {
                **dx_copy,
                **ref.as_dict(),
                "source_table": src_table,
                "diagnosis_id": dx_id,
                "document_id": doc_id,
            }
            projected_diagnoses.append((src_table, dx_row, (doc_id, src_table, dx_id)))
        merged["diagnoses"] = sanitized_dx_list

    return merged, doc_id, projected_diagnoses


def _strip_content_only_non_event_times(row: Mapping[str, Any]) -> dict[str, Any]:
    """清除无事件时间 content_only_materials 中的非事件时间，严禁以记录/提交/修改/观察时间替代实际事件时间。"""
    return {
        k: v
        for k, v in row.items()
        if k not in _CONTENT_ONLY_NON_EVENT_TIME_FIELDS
    }


def _running_surgery_clock(value: Any) -> datetime | None:
    """仅适配独立在院同步的 ISO 格式，已发布格式仍按原解析器校验。"""
    if isinstance(value, str) and "T" in value:
        try:
            stamp = _instant(value)
        except ValueError:
            return None
        # 避免 fromisoformat 静默截断超过六位的小数秒或接受缺少秒的时间。
        if stamp.isoformat() != value:
            return None
        return stamp
    parsed = parse_strict_performed_time(value)
    return parsed.replace(tzinfo=HOSPITAL_TIMEZONE) if parsed is not None else None


def _project_running_surgery_times(row: dict[str, Any]) -> None:
    """仅修改执行器读取的副本，同台时间别名不一致时不择一采信。"""
    for prefix in ("surgery_begin", "surgery_end"):
        keys = (prefix + "_time", prefix + "_datetime")
        stamps = {
            _running_surgery_clock(row[key])
            for key in keys
            if row.get(key) not in (None, "")
        }
        if stamps:
            row[keys[0]] = next(iter(stamps)) if len(stamps) == 1 else None
            row.pop(keys[1], None)


def _split_senior_clocks(
    material: Mapping[str, Any],
    row: dict[str, Any],
    record_times: dict[str, str | None],
    *,
    content_only: bool,
    admission: datetime | None,
    cutoff: datetime,
) -> None:
    """按冻结文书键单独保管记录时钟，实际查房只认已核验的事件 at。"""
    key = str(material["key"])
    if key in record_times:
        raise ValueError("ambiguous document version")
    record_times[key] = None
    at = material.get("at")
    for field_name in ("round_time", "round_datetime"):
        value = row.pop(field_name, None)
        if value and (not at or _parse_local_datetime(value) != _parse_local_datetime(at)):
            raise ValueError("invalid frozen material")
    if not content_only:
        row["round_time"] = at
    recorded = row.get("record_datetime")
    alias = row.pop("record_time", None)
    # 旧快照、仅别名、无观察证明或被亚秒保护排除的文书不得提升为频次证据。
    if not recorded or not material.get("seen") or material.get("source") != "clinical":
        return
    doc_id = row.get("document_id")
    if not isinstance(doc_id, str) or not doc_id.strip() or key != f"{_SENIOR}/{doc_id}":
        raise ValueError("document identity mismatch")
    if content_only and at:
        return
    observed = _parse_instant_relaxed(material.get("seen_exact") or material["seen"])
    modified = material.get("modified_at") or material.get("updated_at")
    if modified and _parse_instant_relaxed(modified).microsecond:
        return
    try:
        stamp = _instant_cutoff(recorded)
        if alias is not None and _instant_cutoff(alias) != stamp:
            return
    except ValueError:
        return
    if admission is None or not admission <= stamp <= min(observed, cutoff):
        return
    record_times[key] = stamp.isoformat()


def _has_first_course_submission(row: Mapping[str, Any]) -> bool:
    """仅证明首程完成时点，不能据此推算记录时间或其他临床事件。"""
    resolution = resolve_document_completion_time_scheme_b(row, prefer_submit_time=True)
    return resolution.time_basis == "submit" and not resolution.issue


def _parse_instant_relaxed(raw: Any) -> datetime:
    """解析 content_only_materials 中允许含亚秒的时间戳，仅用于不晚于截止时刻比较，不赋予秒级时钟资格。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("empty timestamp")
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("expected timezone-aware timestamp")
    return value.astimezone(HOSPITAL_TIMEZONE)


def _parse_local_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return hospital_business_time(value) if value.tzinfo is not None else value
    if isinstance(value, date):
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or (":" not in text and "T" not in text and " " not in text):
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return hospital_business_time(parsed) if parsed.tzinfo is not None else parsed


def _parse_local_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return (hospital_business_time(value) if value.tzinfo is not None else value).date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    dt = _parse_local_datetime(text)
    if dt is not None:
        return dt.date()
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _value_after_cutoff(value: Any, cutoff_local: datetime) -> bool:
    dt = _parse_local_datetime(value)
    if dt is not None:
        return dt > cutoff_local
    day = _parse_local_date(value)
    if day is not None:
        return day > cutoff_local.date()
    return False


def _filter_row_by_cutoff(
    row: Mapping[str, Any],
    *,
    cutoff_local: datetime,
    strip_future_stops: bool = False,
) -> dict[str, Any] | None:
    if strip_future_stops:
        has_future_stop = any(
            _value_after_cutoff(row.get(field_name), cutoff_local)
            for field_name in _FUTURE_STOP_FIELDS
        )
        time_fields = (
            tuple(
                f
                for f in _ROW_TIME_FIELDS
                if f not in {"last_modified_datetime", "update_time"}
            )
            if has_future_stop
            else _ROW_TIME_FIELDS
        )
    else:
        time_fields = _ROW_TIME_FIELDS
    if any(_value_after_cutoff(row.get(field_name), cutoff_local) for field_name in time_fields):
        return None
    copied = dict(row)
    if strip_future_stops:
        cleared_stop = False
        for field_name in _FUTURE_STOP_FIELDS:
            if _value_after_cutoff(copied.get(field_name), cutoff_local):
                copied[field_name] = None
                cleared_stop = True
        if cleared_stop:
            if copied.get("lifecycle_state") == "stopped":
                copied["lifecycle_state"] = "active"
            if str(copied.get("order_status") or "").strip() in _STOPPED_ORDER_STATUSES:
                copied["order_status"] = "执行中"
            for mod_field in ("last_modified_datetime", "update_time"):
                if _value_after_cutoff(copied.get(mod_field), cutoff_local):
                    copied[mod_field] = None
    return copied


def _native(value: Any) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or len(value) != 3
        or not all(isinstance(k, str) and k.strip() == k and k for k in value)
    ):
        raise ValueError("invalid roster identity")
    return tuple(value)


def _derive_severity_order_rows(
    nondrug_rows: Sequence[Mapping[str, Any]],
    *,
    cutoff_local: datetime,
) -> list[dict[str, Any]]:
    derived: list[dict[str, Any]] = []
    for row in nondrug_rows:
        filtered = _filter_row_by_cutoff(
            row, cutoff_local=cutoff_local, strip_future_stops=True
        )
        if filtered is None:
            continue
        order_name = str(filtered.get("order_name") or "")
        if any(marker in order_name for marker in _SEVERITY_CANCELLED_MARKERS):
            continue
        has_critical = "病危" in order_name
        has_serious = "病重" in order_name
        if not has_critical and not has_serious:
            continue
        severity = (
            "critical"
            if has_critical and not has_serious
            else "serious" if has_serious and not has_critical else "unknown"
        )
        raw_status = str(filtered.get("order_status") or "").strip()
        if raw_status in _EXCLUDED_ORDER_STATUSES or str(filtered.get("canceled_datetime") or "").strip():
            status_state = "excluded"
        elif raw_status in _EFFECTIVE_ORDER_STATUSES:
            status_state = "effective"
        else:
            status_state = "unresolved"
        lifecycle_state = ""
        if status_state == "effective":
            lifecycle_state = "stopped" if raw_status in _STOPPED_ORDER_STATUSES else "active"
        event_kind = (
            "end"
            if any(marker in order_name for marker in _SEVERITY_TERMINAL_MARKERS)
            else "start"
        )
        derived.append(
            {
                "severity": severity,
                "event_kind": event_kind,
                "status_state": status_state,
                "lifecycle_state": lifecycle_state,
                "prescribed_datetime": filtered.get("prescribed_datetime"),
                "planned_start_datetime": filtered.get("planned_start_datetime"),
                "planned_end_datetime": filtered.get("planned_end_datetime"),
                **(
                    {"stop_datetime": filtered.get("stop_datetime")}
                    if filtered.get("stop_datetime")
                    else {}
                ),
                "row_ref": digest_source_evidence(
                    (
                        CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,
                        filtered.get("order_id"),
                        severity,
                        event_kind,
                        status_state,
                        lifecycle_state,
                        raw_status,
                        filtered.get("prescribed_datetime"),
                        filtered.get("planned_start_datetime"),
                        filtered.get("planned_end_datetime"),
                    )
                ),
            }
        )
    return derived


def _derive_unstable_order_rows(
    nondrug_rows: Sequence[Mapping[str, Any]],
    *,
    cutoff_local: datetime,
) -> list[dict[str, Any]]:
    severity_rows = _derive_severity_order_rows(nondrug_rows, cutoff_local=cutoff_local)
    has_active_unstable = any(
        row["status_state"] == "effective"
        and row["event_kind"] == "start"
        and row["severity"] in {"serious", "critical"}
        for row in severity_rows
    )
    return [{"present": True}] if has_active_unstable else []


def _derive_exam_lab_order_rows(
    nondrug_rows: Sequence[Mapping[str, Any]],
    *,
    cutoff_local: datetime,
) -> list[dict[str, Any]]:
    derived: list[dict[str, Any]] = []
    for row in nondrug_rows:
        filtered = _filter_row_by_cutoff(
            row, cutoff_local=cutoff_local, strip_future_stops=True
        )
        if filtered is None:
            continue
        order_type = str(filtered.get("order_type") or "").strip()
        order_name = str(filtered.get("order_name") or "").upper()
        if order_type in {"检查", "检验"} or any(
            token in order_name for token in ("CT", "MRI", "磁共振", "培养", "血常规", "尿常规")
        ):
            derived.append(filtered)
    return derived


def _derive_rescue_order_rows(
    nondrug_rows: Sequence[Mapping[str, Any]],
    *,
    cutoff_local: datetime,
) -> list[dict[str, Any]]:
    derived: list[dict[str, Any]] = []
    for row in nondrug_rows:
        filtered = _filter_row_by_cutoff(
            row, cutoff_local=cutoff_local, strip_future_stops=True
        )
        if filtered is None:
            continue
        order_name = str(filtered.get("order_name") or "")
        if "抢救" not in order_name:
            continue
        raw_status = str(filtered.get("order_status") or "").strip()
        if raw_status in _EXCLUDED_ORDER_STATUSES:
            continue
        status_state = (
            "verified_unconfirmed"
            if raw_status == "核实"
            else "effective" if raw_status in _EFFECTIVE_ORDER_STATUSES else "unresolved"
        )
        derived.append({**filtered, "status_state": status_state})
    return derived


@dataclass(frozen=True)
class TrialCase:
    """运行病历快照（兼容原有 TrialCase 构造签名，扩展支持完整 A+B+C+D 来源与精确隔离）。"""

    ref: CaseRef
    status: str
    cutoff: datetime
    admission: datetime | None
    documents: dict[str, list[dict[str, Any]]]
    complete: bool
    source_id: str = "default"
    complete_sources: frozenset[str] = field(default_factory=frozenset)
    coverage_through_by_source: Mapping[str, datetime | None] = field(
        default_factory=dict
    )
    material_revisions: Mapping[str, tuple[Mapping[str, Any], ...]] = field(
        default_factory=dict
    )
    verified_inpatient: bool = False
    is_trial: bool = True
    admission_basis_type: str = "AB"
    has_admission_basis: bool = True
    has_registration_source: bool = True
    content_eligible: bool = True
    time_eligible: bool = True
    admission_gate_reason: str = ""
    content_only_sources: frozenset[str] = field(default_factory=frozenset)
    content_only_documents: Mapping[str, tuple[dict[str, Any], ...]] = field(
        default_factory=dict
    )
    excluded_materials: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    guard_revision: int | None = None
    senior_record_times: Mapping[str, str | None] = field(default_factory=dict)

    def has_missing_event_time_exclusion(self, source_key: str) -> bool:
        """判断某来源是否存在因缺少事件时间（at=null）而转入 content_only / excluded 的文书。"""
        c_docs = self.content_only_documents.get(source_key) or ()
        if any(row.get("_event_time_missing") is True for row in c_docs):
            return True
        prefix = f"{source_key}/"
        for item in self.excluded_materials:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("reason") or "").strip() == "missing_event_time":
                key = str(item.get("key") or "").strip()
                if key == source_key or key.startswith(prefix):
                    return True
        return False

    def is_source_complete(self, source_key: str) -> bool:
        """精确核验指定来源在 ``cutoff`` 时刻是否已获完整覆盖证明。"""

        if source_key == "inpat_registration":
            return bool(self.has_registration_source and self.admission is not None)
        if source_key in {
            CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY,
            "discharge_record",
        }:
            return True
        if source_key in self.complete_sources:
            return True
        if source_key in {
            CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY,
            CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,
            CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY,
            CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY,
        }:
            return (
                source_key in self.complete_sources
                or "inpat_nondrug_order" in self.complete_sources
                or (self.complete and "inpat_nondrug_order" in self.documents)
            )
        if source_key == ROUTINE_LAB_ITEM_SOURCE_KEY:
            return (
                source_key in self.complete_sources
                or "labtest_item_report" in self.complete_sources
            )
        if source_key in DOCUMENTS:
            return self.complete
        return False

    def source_coverage_through(self, source_key: str) -> datetime | None:
        if source_key in self.coverage_through_by_source:
            return self.coverage_through_by_source[source_key]
        if self.is_source_complete(source_key):
            return self.cutoff
        return None

    def schedule(self) -> list[dict[str, Any]]:
        if self.status not in {"HIGH", "NEW"}:
            return []
        checks: list[dict[str, Any]] = []
        for rule, sources in CONTENT.items():
            ready = (
                self.status == "HIGH"
                and self.has_admission_basis
                and self.content_eligible
                and all(self.documents.get(key) for key in sources)
            )
            checks.append(
                {"rule_id": rule, "phase": "ready" if ready else "need_document"}
            )
        for rule, (hours, _) in TIMERS.items():
            due = (
                self.admission + timedelta(hours=hours)
                if (self.admission and self.time_eligible)
                else None
            )
            if not due:
                phase = "need_clock"
            elif self.cutoff < due:
                phase = "not_due"
            else:
                phase = (
                    "ready"
                    if self.complete and self.status == "HIGH" and self.has_admission_basis
                    else "need_coverage"
                )
            checks.append(
                {
                    "rule_id": rule,
                    "phase": phase,
                    "due": due.isoformat() if due else None,
                }
            )
        return checks

    def _filtered_rows_for_source(
        self,
        source_key: str,
        *,
        strip_future_stops: bool = False,
        exclude_untimed_content_only: bool = False,
        allow_first_submission: bool = False,
        course_frequency: bool = False,
    ) -> list[dict[str, Any]]:
        cutoff_local = hospital_business_time(self.cutoff)
        raw_rows = self.documents.get(source_key, [])
        filtered: list[dict[str, Any]] = []
        for row in raw_rows:
            if not isinstance(row, Mapping):
                continue
            if course_frequency and source_key == _SENIOR and self.senior_record_times:
                stamp = self.senior_record_times.get(str(row.get("_material_key") or ""))
                if not stamp:
                    continue
                # 专用副本只向病程频次执行器提供记录时间，不改原文或事件时钟。
                row = {**_strip_content_only_non_event_times(row), "record_datetime": stamp}
            elif exclude_untimed_content_only and row.get("_event_time_missing") is True:
                if not (
                    allow_first_submission
                    and source_key == "first_course_record"
                    and _has_first_course_submission(row)
                ):
                    continue
            item = _filter_row_by_cutoff(
                row,
                cutoff_local=cutoff_local,
                strip_future_stops=strip_future_stops,
            )
            if item is not None:
                if source_key == _SENIOR and self.senior_record_times and not course_frequency:
                    # 保留快照记录时间供审计，但不让通用解析器把它解释为查房事件。
                    item.pop("record_datetime", None)
                filtered.append(item)
        return filtered

    def read_for_timeliness(
        self,
        *,
        source_key: str,
        institute_id: str,
        patient_id: str,
        visit_id: str,
        source_schema: str | None,
        allow_first_submission: bool = False,
        course_frequency: bool = False,
    ) -> SnapshotSourceRows:
        """排除缺事件时钟材料，首程完成时限可单独核实提交证据，仍保留覆盖降级。"""
        return self.read(
            source_key=source_key,
            institute_id=institute_id,
            patient_id=patient_id,
            visit_id=visit_id,
            source_schema=source_schema,
            exclude_untimed_content_only=True,
            allow_first_submission=allow_first_submission,
            course_frequency=course_frequency,
        )

    def read(
        self,
        *,
        source_key: str,
        institute_id: str,
        patient_id: str,
        visit_id: str,
        source_schema: str | None,
        exclude_untimed_content_only: bool = False,
        allow_first_submission: bool = False,
        course_frequency: bool = False,
    ) -> SnapshotSourceRows:
        if (
            institute_id,
            patient_id,
            visit_id,
        ) != self.ref or source_schema is not None:
            raise ValueError("cross-case trial read")

        cutoff_local = hospital_business_time(self.cutoff)

        if source_key == "inpat_registration":
            if not self.has_registration_source or not self.admission:
                raise SourceEvidenceUnavailable()
            rows = [
                {
                    **self.ref.as_dict(),
                    "admission_datetime": hospital_business_time(self.admission),
                }
            ]
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=False,
                limit_rows=1,
                material_scope={
                    "status": "available",
                    "coverage": "complete",
                    "can_judge_clinical_absence": True,
                },
            )

        if source_key in {
            CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY,
            "discharge_record",
        }:
            # 运行在院场景严禁泄露未来出院记录或未来出院终点，恒返回受控空集。
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=[],
                truncated=False,
                limit_rows=1,
                material_scope={
                    "status": "empty",
                    "coverage": "complete",
                    "can_judge_clinical_absence": True,
                },
            )

        if source_key == CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY:
            has_unresolved_severity = False
            if source_key in self.documents:
                rows = self._filtered_rows_for_source(source_key, strip_future_stops=True)
            elif "inpat_nondrug_order" in self.documents or self.is_source_complete("inpat_nondrug_order"):
                nondrug_rows = self.documents.get("inpat_nondrug_order", [])
                sev_rows = _derive_severity_order_rows(
                    nondrug_rows,
                    cutoff_local=cutoff_local,
                )
                has_unresolved_severity = any(
                    r.get("severity") == "unknown" or r.get("status_state") == "unresolved"
                    for r in sev_rows
                )
                rows = _derive_unstable_order_rows(
                    nondrug_rows,
                    cutoff_local=cutoff_local,
                )
            else:
                raise SourceEvidenceUnavailable()
            source_complete = self.is_source_complete(source_key) and not has_unresolved_severity
            if (has_unresolved_severity or not source_complete) and not rows:
                raise SourceEvidenceUnavailable()
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=False,
                limit_rows=1,
                material_scope={
                    "status": "available" if rows else "empty",
                    "coverage": "complete" if source_complete else "unknown",
                    "can_judge_clinical_absence": source_complete,
                },
            )

        if source_key == CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY:
            if source_key in self.documents:
                rows = self._filtered_rows_for_source(source_key, strip_future_stops=True)
            elif "inpat_nondrug_order" in self.documents or self.is_source_complete("inpat_nondrug_order"):
                rows = _derive_severity_order_rows(
                    self.documents.get("inpat_nondrug_order", []),
                    cutoff_local=cutoff_local,
                )
            else:
                raise SourceEvidenceUnavailable()
            source_complete = self.is_source_complete(source_key)
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=False,
                limit_rows=max(1, len(rows)),
                material_scope={
                    "status": "available" if rows else "empty",
                    "coverage": "complete" if source_complete else "unknown",
                    "can_judge_clinical_absence": source_complete,
                },
            )

        if source_key == CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY:
            if source_key in self.documents:
                rows = self._filtered_rows_for_source(source_key, strip_future_stops=True)
            elif "inpat_nondrug_order" in self.documents or self.is_source_complete("inpat_nondrug_order"):
                rows = _derive_exam_lab_order_rows(
                    self.documents.get("inpat_nondrug_order", []),
                    cutoff_local=cutoff_local,
                )
            else:
                raise SourceEvidenceUnavailable()
            source_complete = self.is_source_complete(source_key)
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=False,
                limit_rows=max(1, len(rows)),
                material_scope={
                    "status": "available" if rows else "empty",
                    "coverage": "complete" if source_complete else "unknown",
                    "can_judge_clinical_absence": source_complete,
                },
            )

        if source_key == CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY:
            if source_key in self.documents:
                rows = self._filtered_rows_for_source(source_key, strip_future_stops=True)
            elif "inpat_nondrug_order" in self.documents or self.is_source_complete("inpat_nondrug_order"):
                rows = _derive_rescue_order_rows(
                    self.documents.get("inpat_nondrug_order", []),
                    cutoff_local=cutoff_local,
                )
            else:
                raise SourceEvidenceUnavailable()
            source_complete = self.is_source_complete(source_key)
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=False,
                limit_rows=max(1, len(rows)),
                material_scope={
                    "status": "available" if rows else "empty",
                    "coverage": "complete" if source_complete else "unknown",
                    "can_judge_clinical_absence": source_complete,
                },
            )

        if source_key == ROUTINE_LAB_ITEM_SOURCE_KEY:
            if source_key in self.documents:
                rows = self._filtered_rows_for_source(source_key)
            elif "labtest_item_report" in self.documents or self.is_source_complete("labtest_item_report"):
                rows = self._filtered_rows_for_source("labtest_item_report")
            else:
                raise SourceEvidenceUnavailable()
            source_complete = self.is_source_complete(source_key)
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=False,
                limit_rows=max(1, len(rows)),
                material_scope={
                    "status": "available" if rows else "empty",
                    "coverage": "complete" if source_complete else "unknown",
                    "can_judge_clinical_absence": source_complete,
                },
            )

        if source_key in RUNNING_CLINICAL_SOURCES and (
            source_key in self.documents
            or self.is_source_complete(source_key)
            or source_key in self.coverage_through_by_source
            or self.has_missing_event_time_exclusion(source_key)
        ):
            strip_stops = source_key in {"inpat_nondrug_order", "inpat_drug_order"}
            rows = self._filtered_rows_for_source(
                source_key,
                strip_future_stops=strip_stops,
                exclude_untimed_content_only=exclude_untimed_content_only,
                allow_first_submission=allow_first_submission,
                course_frequency=course_frequency,
            )
            if source_key == "surgery_record":
                for surgery in rows:
                    _project_running_surgery_times(surgery)
            source_complete = self.is_source_complete(source_key)
            if course_frequency and source_key == _SENIOR and None in self.senior_record_times.values():
                source_complete = False
            if exclude_untimed_content_only and self.has_missing_event_time_exclusion(source_key):
                # 存在因缺少事件时间而排除时限评价的文书时，禁止凭空集推定临床缺失
                source_complete = False
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=False,
                limit_rows=max(1, len(rows)),
                material_scope={
                    "status": "available" if rows else "empty",
                    "coverage": "complete" if source_complete else "unknown",
                    "can_judge_clinical_absence": source_complete,
                    **({"record_scene": "running"} if source_key == "surgery_record" else {}),
                },
            )

        raise SourceEvidenceUnavailable()


# 显式别名，便于调度与追踪侧使用语义更清晰的 RunningCaseSnapshot 名称。
RunningCaseSnapshot = TrialCase


def build_running_case_snapshot(
    *,
    ref: CaseRef,
    cutoff: datetime | str,
    admission: datetime | str | None,
    documents: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    status: str = "HIGH",
    source_id: str = "default",
    complete_sources: Iterable[str] | None = None,
    coverage_through_by_source: Mapping[str, datetime | str | None] | None = None,
    verified_inpatient: bool = False,
    is_trial: bool = True,
) -> RunningCaseSnapshot:
    """便捷构造经过严格 cutoff 隔离的 ``RunningCaseSnapshot``。"""

    if status not in STATUSES:
        raise ValueError("invalid roster status")
    if isinstance(cutoff, str):
        cutoff_dt = _instant(cutoff)
    elif cutoff.tzinfo is None:
        cutoff_dt = cutoff.replace(tzinfo=HOSPITAL_TIMEZONE)
    else:
        cutoff_dt = cutoff.astimezone(HOSPITAL_TIMEZONE)
    cutoff_local = hospital_business_time(cutoff_dt)
    if isinstance(admission, str):
        admission_dt: datetime | None = _instant(admission)
    elif isinstance(admission, datetime):
        admission_dt = (
            admission.replace(tzinfo=HOSPITAL_TIMEZONE)
            if admission.tzinfo is None
            else admission.astimezone(HOSPITAL_TIMEZONE)
        )
    else:
        admission_dt = None
    if admission_dt is not None and admission_dt > cutoff_dt:
        raise ValueError("future admission")

    normalized_docs: dict[str, list[dict[str, Any]]] = {}
    revisions: dict[str, list[dict[str, Any]]] = {}
    for source_key, raw_rows in (documents or {}).items():
        if source_key == "discharge_record":
            continue
        if source_key not in RUNNING_CLINICAL_SOURCES:
            continue
        strip_stops = source_key in {
            "inpat_nondrug_order",
            "inpat_drug_order",
            CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY,
            CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY,
        }
        kept: list[dict[str, Any]] = []
        meta_list: list[dict[str, Any]] = []
        for idx, raw_row in enumerate(raw_rows or ()):
            if not isinstance(raw_row, Mapping):
                continue
            if is_explicitly_invalid_document_status(raw_row.get("document_status")):
                continue
            filtered = _filter_row_by_cutoff(
                raw_row, cutoff_local=cutoff_local, strip_future_stops=strip_stops
            )
            if filtered is None:
                continue
            merged = {**filtered, **ref.as_dict()}
            kept.append(merged)
            meta_list.append(
                {
                    "key": str(
                        merged.get("document_id")
                        or merged.get("order_id")
                        or merged.get("report_id")
                        or merged.get("test_id")
                        or f"{source_key}:{idx}"
                    ),
                    "version": str(merged.get("version") or "1"),
                    "state": str(merged.get("document_status") or "active"),
                    "at": str(
                        merged.get("record_time")
                        or merged.get("record_datetime")
                        or merged.get("report_time")
                        or merged.get("prescribed_datetime")
                        or ""
                    ),
                    "seen": str(merged.get("seen") or ""),
                    "modified_at": str(merged.get("last_modified_datetime") or ""),
                    "data": merged,
                }
            )
        normalized_docs[source_key] = kept
        revisions[source_key] = meta_list

    parsed_through: dict[str, datetime | None] = {}
    for src, raw_val in (coverage_through_by_source or {}).items():
        if isinstance(raw_val, str):
            parsed_through[src] = _instant(raw_val)
        elif isinstance(raw_val, datetime):
            parsed_through[src] = raw_val.astimezone(HOSPITAL_TIMEZONE)
        else:
            parsed_through[src] = None

    complete_set = frozenset(complete_sources or ())
    # 若某来源在 coverage_through_by_source 中显式声明了截止时间（含 None），必须满足 >= cutoff_dt 才认可完整
    verified_complete_sources = frozenset(
        src
        for src in complete_set
        if (
            (parsed_through[src] is not None and parsed_through[src] >= cutoff_dt)
            if src in parsed_through
            else True
        )
    )
    core_complete = DOCUMENTS.issubset(verified_complete_sources)
    return RunningCaseSnapshot(
        ref=ref,
        status=status,
        cutoff=cutoff_dt,
        admission=admission_dt,
        documents=normalized_docs,
        complete=core_complete,
        source_id=str(source_id or "default").strip() or "default",
        complete_sources=verified_complete_sources,
        coverage_through_by_source=parsed_through,
        material_revisions={k: tuple(v) for k, v in revisions.items()},
        verified_inpatient=verified_inpatient,
        is_trial=is_trial,
    )


def load_running_case(
    snapshot: Mapping[str, Any],
    ref: CaseRef,
    *,
    allow_verified: bool = True,
) -> RunningCaseSnapshot:
    """权威在院（VERIFIED）与试评（HIGH）共用同一套严格材料核验、绑定校验与覆盖证明逻辑。"""

    if snapshot.get("contract") != "clinical_roster_v1" or not all(ref):
        raise ValueError("invalid roster contract")
    cutoff = _instant_cutoff(snapshot["as_of"])
    source_id = str(snapshot.get("source_id") or "default").strip() or "default"
    rows = snapshot["rows"]
    matches = [r for r in rows if all(r.get(k) == v for k, v in ref.as_dict().items())]
    if len(matches) != 1:
        raise ValueError("roster binding unavailable")
    row = matches[0]
    native = _native(row["native"])
    if sum(r.get("native") == row["native"] for r in rows) != 1:
        raise ValueError("ambiguous native binding")
    status = str(row.get("status") or "").strip().upper()
    verified_flag = row.get("verified_inpatient")
    top_trial_only = snapshot.get("trial_only") is True
    top_official_eligible = snapshot.get("official_eligible")
    row_official_eligible = row.get("official_eligible")
    non_official_enforced = bool(
        top_trial_only
        or top_official_eligible is False
        or row_official_eligible is False
    )
    if status not in STATUSES or _instant_cutoff(row["checked_at"]) != cutoff:
        raise ValueError("invalid roster status")
    if status == "VERIFIED":
        if not allow_verified or verified_flag is not True or non_official_enforced:
            raise ValueError("invalid roster status")
        is_trial = False
        verified_inpatient = True
    else:
        if verified_flag is not False:
            raise ValueError("invalid roster status")
        is_trial = True
        verified_inpatient = False
    if status in {"OUT", "CONFLICT", "LEAVING"}:
        return TrialCase(
            ref,
            status,
            cutoff,
            None,
            {},
            False,
            source_id=source_id,
            verified_inpatient=verified_inpatient,
            is_trial=is_trial,
        )
    admission = (
        _instant(row["admission_at"])
        if row.get("admission_precision") in {"second", "microsecond"} and row.get("admission_at")
        else None
    )
    if admission and admission > cutoff:
        raise ValueError("future admission")
    documents: dict[str, list[dict[str, Any]]] = {}
    material_revisions: dict[str, list[dict[str, Any]]] = {}
    content_only_sources: set[str] = set()
    content_only_documents: dict[str, list[dict[str, Any]]] = {}
    senior_record_times: dict[str, str | None] = {}
    seen_admission_doc_ids: set[str] = set()
    seen_diagnosis_keys: set[tuple[str, str, str]] = set()
    raw_excluded = row.get("excluded")
    excluded_materials: list[dict[str, Any]] = []
    if isinstance(raw_excluded, Sequence) and not isinstance(raw_excluded, (str, bytes)):
        for ex_item in raw_excluded:
            if isinstance(ex_item, Mapping):
                excluded_materials.append(dict(ex_item))
    guard_revision_raw = snapshot.get("guard_revision")
    guard_revision = (
        int(guard_revision_raw)
        if isinstance(guard_revision_raw, int) and not isinstance(guard_revision_raw, bool)
        else None
    )
    keys: set[tuple[str, str]] = set()
    unrecognized_clinical_material = False
    cutoff_local = hospital_business_time(cutoff)
    for material in row["materials"]:
        modified_raw = material.get("modified_at") or material.get("updated_at")
        seen_exact_raw = material.get("seen_exact")
        if (
            _native(material["native"]) != native
            or _instant(material["seen"]) > cutoff
            or (seen_exact_raw and _instant(seen_exact_raw) > cutoff)
            or _instant(material["at"]) > cutoff
            or (modified_raw and _instant(modified_raw) > cutoff)
            or material["state"] != "active"
        ):
            raise ValueError("invalid frozen material")
        key = (material["source"], material["key"])
        if not key[1] or not material.get("version") or key in keys:
            raise ValueError("ambiguous document version")
        keys.add(key)
        # admit/round/note 是活动线索，不能直接当作完整文书。
        mat_source = str(material.get("source") or "").strip().lower()
        kind = material["kind"]
        if mat_source == "clinical":
            if kind not in RUNNING_CLINICAL_SOURCES:
                unrecognized_clinical_material = True
                continue
        elif mat_source == "cache":
            if kind not in RUNNING_CACHE_SOURCES:
                continue
        else:
            continue
        data = material["data"]
        if not isinstance(data, Mapping) or not data:
            raise ValueError("document identity mismatch")
        _validate_material_status(kind, data)
        if kind == "discharge_record":
            raise ValueError("discharge evidence needs review")
        if any(
            k in data and data[k] != v for k, v in ref.as_dict().items()
        ):
            raise ValueError("document identity mismatch")
        if any(
            _value_after_cutoff(data.get(field_name), cutoff_local)
            for field_name in _ROW_TIME_FIELDS
        ):
            raise ValueError("invalid frozen material")
        projected_diagnoses: list[tuple[str, dict[str, Any], tuple[str, str, str]]] = []
        if kind == "admission_record":
            merged_row, doc_id, projected_diagnoses = _normalize_r3_admission_material(
                data,
                ref,
                cutoff,
                mat_key=str(material["key"]),
                guard_revision=guard_revision,
            )
            if doc_id:
                if doc_id in seen_admission_doc_ids:
                    raise ValueError("ambiguous document version")
                seen_admission_doc_ids.add(doc_id)
        else:
            merged_row = {**data, **ref.as_dict()}
            if kind == _SENIOR:
                _split_senior_clocks(
                    material, merged_row, senior_record_times,
                    content_only=False, admission=admission, cutoff=cutoff,
                )
            elif kind == "consultation_record" and not merged_row.get("consultation_time"):
                merged_row["consultation_time"] = str(material["at"])
        merged_row["_material_key"] = str(material["key"])
        merged_row["_material_version"] = str(material["version"])
        if kind == "admission_record_diagnosis":
            standalone_dx_key = (
                str(merged_row.get("document_id") or "").strip(),
                str(merged_row.get("source_table") or "admission_record_diagnosis").strip(),
                str(merged_row.get("diagnosis_id") or material["key"]).strip(),
            )
            if standalone_dx_key in seen_diagnosis_keys:
                continue
            seen_diagnosis_keys.add(standalone_dx_key)
        documents.setdefault(kind, []).append(merged_row)
        material_revisions.setdefault(kind, []).append(
            {
                "source": mat_source,
                "key": str(material["key"]),
                "version": str(material["version"]),
                "state": str(material["state"]),
                "at": str(material["at"]),
                "seen": str(material["seen"]),
                "modified_at": str(modified_raw or ""),
                "data": merged_row,
            }
        )
        for dx_target, dx_row, dx_uid in projected_diagnoses:
            if dx_uid in seen_diagnosis_keys:
                continue
            seen_diagnosis_keys.add(dx_uid)
            documents.setdefault(dx_target, []).append(dx_row)
            material_revisions.setdefault(dx_target, []).append(
                {
                    "source": mat_source,
                    "key": f"{dx_target}/{dx_uid[0]}:{dx_uid[2]}",
                    "version": str(material["version"]),
                    "state": str(material["state"]),
                    "at": str(material["at"]),
                    "seen": str(material["seen"]),
                    "modified_at": str(modified_raw or ""),
                    "data": dx_row,
                }
            )

    # 消费同步 V5/V6/R3 无时刻或亚秒内容试评材料 content_only_materials：
    # - admission_record 仅用于内容试评与结构化章节/诊断核验，严禁推算入院时钟；
    # - first_course_record 缺记录时间仅允许 8h 规则核验独立的首次有效提交；
    # - 缺时查房不得进入实际查房时限规则，独立核验的记录时间仅供病程频次使用。
    raw_content_only = row.get("content_only_materials") or ()
    if isinstance(raw_content_only, Sequence) and not isinstance(raw_content_only, (str, bytes)):
        for cmat in raw_content_only:
            if not isinstance(cmat, Mapping):
                continue
            c_state = str(cmat.get("state") or "active").strip().lower()
            c_seen_raw = cmat.get("seen")
            c_seen_exact_raw = cmat.get("seen_exact")
            c_at_raw = cmat.get("at")
            c_mod_raw = cmat.get("modified_at") or cmat.get("updated_at")
            if _native(cmat["native"]) != native or c_state != "active":
                raise ValueError("invalid frozen material")
            if c_seen_raw and _parse_instant_relaxed(c_seen_raw) > cutoff:
                raise ValueError("invalid frozen material")
            if c_seen_exact_raw and _parse_instant_relaxed(c_seen_exact_raw) > cutoff:
                raise ValueError("invalid frozen material")
            if c_at_raw and _parse_instant_relaxed(c_at_raw) > cutoff:
                raise ValueError("invalid frozen material")
            if c_mod_raw and _parse_instant_relaxed(c_mod_raw) > cutoff:
                raise ValueError("invalid frozen material")
            c_key = ("content_only", str(cmat.get("key") or ""))
            if not c_key[1] or not cmat.get("version") or c_key in keys:
                raise ValueError("ambiguous document version")
            keys.add(c_key)
            c_kind = str(cmat.get("kind") or "").strip()
            if c_kind == "discharge_record":
                raise ValueError("discharge evidence needs review")
            if c_kind not in RUNNING_CLINICAL_SOURCES:
                continue
            c_data = cmat.get("data")
            if not isinstance(c_data, Mapping) or not c_data:
                raise ValueError("document identity mismatch")
            _validate_material_status(c_kind, c_data)
            if any(k in c_data and c_data[k] != v for k, v in ref.as_dict().items()):
                raise ValueError("document identity mismatch")
            if any(
                _value_after_cutoff(c_data.get(field_name), cutoff_local)
                for field_name in _ROW_TIME_FIELDS
            ):
                raise ValueError("invalid frozen material")
            c_projected_diagnoses: list[tuple[str, dict[str, Any], tuple[str, str, str]]] = []
            if c_kind == "admission_record":
                merged_c_row, c_doc_id, c_projected_diagnoses = _normalize_r3_admission_material(
                    c_data,
                    ref,
                    cutoff,
                    mat_key=c_key[1],
                    guard_revision=guard_revision,
                )
                if c_doc_id:
                    if c_doc_id in seen_admission_doc_ids:
                        raise ValueError("ambiguous document version")
                    seen_admission_doc_ids.add(c_doc_id)
            else:
                merged_c_row = {**c_data, **ref.as_dict()}
            event_time_missing = c_at_raw is None or not str(c_at_raw).strip()
            c_source = str(cmat.get("source") or "clinical").strip().lower()
            if c_kind == _SENIOR:
                _split_senior_clocks(
                    cmat, merged_c_row, senior_record_times,
                    content_only=True, admission=admission, cutoff=cutoff,
                )
                # at 有亚秒或修订时间不精确的仅内容文书也不能进入事件时限规则。
                event_time_missing = True
            if event_time_missing or c_kind == "first_course_record":
                merged_c_row = _strip_content_only_non_event_times(merged_c_row)
                if c_kind == _SENIOR and "record_datetime" in c_data:
                    merged_c_row["record_datetime"] = c_data["record_datetime"]
                if (
                    c_kind == "first_course_record"
                    and c_source == "clinical"
                    and c_seen_raw
                    and event_time_missing
                    and not (c_data.get("record_time") or c_data.get("record_datetime"))
                    and _has_first_course_submission(c_data)
                ):
                    # 仅保留已通过修订、别名一致性与截面核验的提交证据，绝不补写记录时间。
                    for field_name in ("submit_time", "submit_datetime"):
                        if c_data.get(field_name) is not None:
                            merged_c_row[field_name] = c_data[field_name]
            merged_c_row["_content_only_material"] = True
            merged_c_row["_event_time_missing"] = event_time_missing
            merged_c_row["_material_key"] = c_key[1]
            merged_c_row["_material_version"] = str(cmat["version"])
            documents.setdefault(c_kind, []).append(merged_c_row)
            content_only_sources.add(c_kind)
            content_only_documents.setdefault(c_kind, []).append(merged_c_row)
            material_revisions.setdefault(c_kind, []).append(
                {
                    "source": c_source,
                    "content_only": True,
                    "event_time_missing": event_time_missing,
                    "key": c_key[1],
                    "version": str(cmat["version"]),
                    "state": c_state,
                    "at": str(c_at_raw or ""),
                    "seen": str(c_seen_raw or ""),
                    "modified_at": str(c_mod_raw or ""),
                    "data": merged_c_row,
                }
            )
            for dx_target, dx_row, dx_uid in c_projected_diagnoses:
                if dx_uid in seen_diagnosis_keys:
                    continue
                seen_diagnosis_keys.add(dx_uid)
                documents.setdefault(dx_target, []).append(dx_row)
                material_revisions.setdefault(dx_target, []).append(
                    {
                        "source": c_source,
                        "content_only": True,
                        "key": f"{dx_target}/{dx_uid[0]}:{dx_uid[2]}",
                        "version": str(cmat["version"]),
                        "state": c_state,
                        "at": str(c_at_raw or ""),
                        "seen": str(c_seen_raw or ""),
                        "modified_at": str(c_mod_raw or ""),
                        "data": dx_row,
                    }
                )

    # 业务侧独立强制入院依据准入核验（不盲信上游 status=VERIFIED/HIGH，也不把文书时间当作独立登记证明）：
    # - A 依据必须实际存在有效非空 admission_record（materials 或 content_only_materials）；
    # - B 依据在显式提供 admission_basis 时必须声明 inpat_registration 来源且时间可信（time_trusted & time_eligible & 秒级）；
    # - 时限资格（time_eligible）与登记来源（has_registration_source）分离，严禁为仅 A 类病例虚构 inpat_registration 行。
    has_valid_a = any(
        isinstance(d, Mapping) and is_valid_admission_record_content(d)
        for d in documents.get("admission_record", [])
    )
    raw_basis = row.get("admission_basis")
    has_explicit_basis = isinstance(raw_basis, Mapping)
    basis_time_trusted = (
        raw_basis.get("time_trusted") is not False if has_explicit_basis else True
    )
    time_eligible = bool(
        admission is not None
        and basis_time_trusted
        and row.get("time_eligible") is not False
    )
    if has_explicit_basis:
        raw_sources = raw_basis.get("sources")
        declared_sources = (
            {str(s or "").strip().lower() for s in raw_sources}
            if isinstance(raw_sources, Sequence) and not isinstance(raw_sources, (str, bytes))
            else set()
        )
        raw_time_sources = raw_basis.get("time_source")
        has_time_source_field = isinstance(raw_time_sources, Sequence) and not isinstance(
            raw_time_sources, (str, bytes)
        )
        declared_time_sources = (
            {str(s or "").strip().lower() for s in raw_time_sources}
            if has_time_source_field
            else set()
        )
        # sources 与 time_source 分开核验：A 仅含文书时即便自带时间也不是登记；
        # 仅 B 依据时（无有效入院文书），若显式声明 time_source 则必须包含 inpat_registration。
        reg_time_supported = (
            "inpat_registration" in declared_time_sources
            if (has_time_source_field and not has_valid_a)
            else True
        )
        has_registration_source = bool(
            "inpat_registration" in declared_sources
            and time_eligible
            and reg_time_supported
        )
        has_valid_b = has_registration_source
    else:
        has_registration_source = bool(admission is not None and time_eligible)
        has_valid_b = has_registration_source

    explicit_ineligible = has_explicit_basis and (
        raw_basis.get("eligible") is False
        or str(raw_basis.get("type") or "").strip().lower() == "none"
    )
    if explicit_ineligible:
        has_admission_basis = False
        admission_basis_type = "none"
    else:
        has_admission_basis = has_valid_a or has_valid_b
        admission_basis_type = (
            "AB"
            if (has_valid_a and has_valid_b)
            else "A"
            if has_valid_a
            else "B"
            if has_valid_b
            else "none"
        )
    content_eligible = has_admission_basis and (
        row.get("content_eligible") is not False
    )
    admission_gate_reason = "" if has_admission_basis else "missing_admission_basis"

    coverage_map = row["coverage"]
    coverage = coverage_map["clinical"]
    declared_complete_sources = frozenset(coverage.get("complete_sources", ()))
    through_dt = _instant(coverage["through"]) if coverage.get("through") else None
    coverage_is_complete_through_cutoff = bool(
        coverage.get("completeness") == "complete"
        and through_dt is not None
        and through_dt == cutoff
    )
    # clinical 与 cache 来源覆盖分开核验：cache 为 partial 时严禁把缺失检查/检验报告直接视为临床缺陷
    cache_coverage = coverage_map.get("cache") if isinstance(coverage_map, Mapping) else None
    cache_complete_sources: frozenset[str] = frozenset()
    cache_through_dt: datetime | None = None
    if isinstance(cache_coverage, Mapping):
        cache_declared = frozenset(cache_coverage.get("complete_sources", ()))
        cache_through_dt = _instant(cache_coverage["through"]) if cache_coverage.get("through") else None
        if (
            cache_coverage.get("completeness") == "complete"
            and cache_through_dt is not None
            and cache_through_dt == cutoff
        ):
            cache_complete_sources = frozenset(
                s for s in cache_declared if s in RUNNING_CACHE_SOURCES
            )
    # 兼容既有 clinical_roster_v1 校验：核心 8 源完整且无未识别线索时 core_complete=True
    complete = bool(
        coverage_is_complete_through_cutoff
        and DOCUMENTS.issubset(declared_complete_sources)
        and (
            declared_complete_sources == DOCUMENTS
            or declared_complete_sources.issubset(RUNNING_CLINICAL_SOURCES | RUNNING_CACHE_SOURCES)
        )
    )
    if unrecognized_clinical_material:
        complete = False
    verified_clinical_complete = (
        frozenset(
            s
            for s in declared_complete_sources
            if (
                s not in RUNNING_CACHE_SOURCES
                or not isinstance(cache_coverage, Mapping)
            )
        )
        if coverage_is_complete_through_cutoff and not unrecognized_clinical_material
        else frozenset()
    )
    verified_complete_sources = verified_clinical_complete | cache_complete_sources
    coverage_through_map: dict[str, datetime | None] = {
        src: through_dt for src in verified_clinical_complete
    }
    for src in cache_complete_sources:
        coverage_through_map[src] = cache_through_dt
    return TrialCase(
        ref=ref,
        status=status,
        cutoff=cutoff,
        admission=admission if time_eligible else None,
        documents=documents,
        complete=complete,
        source_id=source_id,
        complete_sources=verified_complete_sources,
        coverage_through_by_source=coverage_through_map,
        material_revisions={k: tuple(v) for k, v in material_revisions.items()},
        verified_inpatient=verified_inpatient,
        is_trial=is_trial,
        admission_basis_type=admission_basis_type,
        has_admission_basis=has_admission_basis,
        has_registration_source=has_registration_source,
        content_eligible=content_eligible,
        time_eligible=time_eligible,
        admission_gate_reason=admission_gate_reason,
        content_only_sources=frozenset(content_only_sources),
        content_only_documents={k: tuple(v) for k, v in content_only_documents.items()},
        excluded_materials=tuple(excluded_materials),
        guard_revision=guard_revision,
        senior_record_times=senior_record_times if time_eligible else dict.fromkeys(senior_record_times),
    )


def load_trial_case(snapshot: Mapping[str, Any], ref: CaseRef) -> TrialCase:
    """仅接受服务端试评快照。NEW/POSSIBLE 仅展示核验信息。身份歧义不得拼接材料。"""

    return load_running_case(snapshot, ref, allow_verified=False)


def compute_running_maturity_signature(
    case: TrialCase,
    rule_id: str,
) -> str:
    """条件 5：每次运行基于当前 ``case.cutoff`` 确定性计算时限与适用性签名。

    设计不变量：
    - 未到期跨越到期时刻（或滚动周期跨越自然日/新阶段）时，签名必变化，强制重评；
    - 一次性规则在到期并形成有效终态（或已按时完成）后，只要依赖证据不变，跨日签名保持稳定，允许命中缓存。
    """

    normalized_rule = str(rule_id or "").strip().upper()
    cutoff_local = hospital_business_time(case.cutoff)
    admission_local = hospital_business_time(case.admission) if case.admission else None

    # B 组 4 条：入院后小时级一次性时限（8h / 24h / 48h / 72h）
    if normalized_rule in TIMERS:
        hours, target_source = TIMERS[normalized_rule]
        due_local = admission_local + timedelta(hours=hours) if admission_local else None
        matured = bool(due_local is not None and cutoff_local >= due_local)
        target_rows = case._filtered_rows_for_source(
            target_source, exclude_untimed_content_only=True,
            allow_first_submission=normalized_rule == _FIRST_COURSE_TIMER,
        )
        return build_maturity_signature(
            {
                "rule_id": normalized_rule,
                "kind": "first_submission_v1" if normalized_rule == _FIRST_COURSE_TIMER else "admission_timer",
                "admission": admission_local.isoformat() if admission_local else None,
                "due": due_local.isoformat() if due_local else None,
                "matured": matured,
                "has_target_doc": bool(target_rows),
                "source_complete": case.is_source_complete(target_source)
                and not case.has_missing_event_time_exclusion(target_source),
            }
        )

    # C 组滚动查房类：02-01-03（3天稳定）/ 02-01-04（2天病重）/ 02-01-05（每日病危）
    if normalized_rule == "LX0609-02-01-03":
        unstable = _derive_unstable_order_rows(
            case.documents.get("inpat_nondrug_order", []),
            cutoff_local=cutoff_local,
        )
        # 72h 精确间隔依赖最新病程到 cutoff_local 的秒级差值，必须把超过 72h 边界纳入签名
        course_times: list[datetime] = []
        for c_src in ("first_course_record", "daily_course_record", "senior_course_record"):
            for r in case._filtered_rows_for_source(
                c_src, exclude_untimed_content_only=True, course_frequency=True,
            ):
                dt = _parse_local_datetime(
                    r.get("record_time")
                    or r.get("record_datetime")
                    or r.get("submit_time")
                    or r.get("submit_datetime")
                )
                if dt is not None:
                    course_times.append(dt)
        last_course = max(course_times) if course_times else admission_local
        tail_exceeded_72h = bool(
            last_course is not None and (cutoff_local - last_course) > timedelta(hours=72)
        )
        return build_maturity_signature(
            {
                "rule_id": normalized_rule,
                "kind": "rolling_stable_course",
                "admission": admission_local.isoformat() if admission_local else None,
                "unstable_present": bool(unstable),
                "cutoff_date": cutoff_local.date().isoformat(),
                "last_course": last_course.isoformat() if last_course else None,
                "tail_exceeded_72h": tail_exceeded_72h,
            }
        )

    if normalized_rule in {"LX0609-02-01-04", "LX0609-02-01-05"}:
        severity = "serious" if normalized_rule == "LX0609-02-01-04" else "critical"
        sev_rows = [
            r
            for r in (
                case._filtered_rows_for_source(
                    CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY, strip_future_stops=True
                )
                if CURRENT_VISIT_SEVERITY_ORDER_SOURCE_KEY in case.documents
                else _derive_severity_order_rows(
                    case.documents.get("inpat_nondrug_order", []),
                    cutoff_local=cutoff_local,
                )
            )
            if r.get("severity") == severity and r.get("status_state") in {None, "effective"}
        ]
        has_open_order = any(r.get("lifecycle_state") != "stopped" for r in sev_rows)
        return build_maturity_signature(
            {
                "rule_id": normalized_rule,
                "kind": "rolling_severity_course",
                "order_count": len(sev_rows),
                "has_open_order": has_open_order,
                # 有生效中病重/病危医嘱时绑定精确自然日及是否已越 48h，确保新一天必重评
                "cutoff_bucket": (
                    cutoff_local.date().isoformat()
                    if has_open_order
                    else "closed_or_absent"
                ),
            }
        )

    # C 组术后规则族：04-05-01 / 04-05-02 / 04-05-03 / 04-04-03 / 04-02-01
    if normalized_rule in {
        "LX0609-04-05-01",
        "LX0609-04-05-02",
        "LX0609-04-05-03",
        "LX0609-04-04-03",
        "LX0609-04-02-01",
    }:
        surgery_rows = case._filtered_rows_for_source("surgery_record")
        milestones: list[dict[str, Any]] = []
        for row in surgery_rows:
            end_dt = _parse_local_datetime(
                row.get("surgery_end_time") or row.get("surgery_end_datetime")
            )
            if end_dt is None:
                milestones.append({"end": None, "state": "missing_end"})
                continue
            if normalized_rule == "LX0609-04-05-01":
                matured_days = [
                    (end_dt + timedelta(days=offset)).date().isoformat()
                    for offset in (1, 2, 3)
                    if cutoff_local
                    >= datetime.combine(
                        (end_dt + timedelta(days=offset)).date() + timedelta(days=1),
                        datetime.min.time(),
                    )
                ]
                milestones.append(
                    {
                        "end": end_dt.isoformat(),
                        "matured_days": matured_days,
                        "postop_24h_matured": cutoff_local >= end_dt + timedelta(hours=24),
                        "all_three_matured": len(matured_days) == 3,
                    }
                )
            elif normalized_rule == "LX0609-04-05-02":
                milestones.append(
                    {
                        "end": end_dt.isoformat(),
                        "matured_72h": cutoff_local >= end_dt + timedelta(hours=72),
                    }
                )
            elif normalized_rule == "LX0609-04-05-03":
                milestones.append(
                    {
                        "end": end_dt.isoformat(),
                        "archive_grace_matured": cutoff_local >= end_dt + timedelta(hours=6),
                    }
                )
            else:
                # 04-02-01 / 04-04-03：24h 窗口
                milestones.append(
                    {
                        "end": end_dt.isoformat(),
                        "matured_24h": cutoff_local >= end_dt + timedelta(hours=24),
                    }
                )
        milestones.sort(key=lambda item: str(item.get("end") or ""))
        return build_maturity_signature(
            {
                "rule_id": normalized_rule,
                "kind": "postoperative_milestones",
                "milestones": milestones,
            }
        )

    # C 组阶段小结：10-04-01（每 30 天周期，严格按小结/交接班/转科重置锚点与 >30d 边界）
    if normalized_rule == "LX0609-10-04-01":
        reset_times: list[datetime] = []
        for reset_src in (
            "summary_record",
            "handoff_record",
            "handover_record",
            "transfer_in_record",
            "transfer_out_record",
        ):
            for r in case._filtered_rows_for_source(reset_src):
                dt = _parse_local_datetime(
                    r.get("record_time")
                    or r.get("record_datetime")
                    or r.get("submit_time")
                    or r.get("submit_datetime")
                )
                if dt is not None:
                    reset_times.append(dt)
        latest_anchor = max(reset_times) if reset_times else admission_local
        past_admission_30d = bool(
            admission_local is not None and (cutoff_local - admission_local) > timedelta(days=30)
        )
        past_anchor_30d = bool(
            latest_anchor is not None and (cutoff_local - latest_anchor) > timedelta(days=30)
        )
        anchor_cycles = (
            max(0, int((cutoff_local - latest_anchor).total_seconds() // (30 * 86400)))
            if latest_anchor is not None and cutoff_local > latest_anchor
            else 0
        )
        return build_maturity_signature(
            {
                "rule_id": normalized_rule,
                "kind": "stage_summary_30d",
                "admission": admission_local.isoformat() if admission_local else None,
                "latest_anchor": latest_anchor.isoformat() if latest_anchor else None,
                "past_admission_30d": past_admission_30d,
                "past_anchor_30d": past_anchor_30d,
                "anchor_cycles": anchor_cycles,
            }
        )

    # D 组住院 48h 常规检验：06-03-05 / 06-03-06
    if normalized_rule in {"LX0609-06-03-05", "LX0609-06-03-06"}:
        due_local = admission_local + timedelta(hours=48) if admission_local else None
        return build_maturity_signature(
            {
                "rule_id": normalized_rule,
                "kind": "routine_lab_48h",
                "admission": admission_local.isoformat() if admission_local else None,
                "matured_48h": bool(due_local is not None and cutoff_local >= due_local),
            }
        )

    # D 组报告后 24h 时限：06-01-04 / 06-01-05 / 06-03-03 / 06-03-04
    if normalized_rule in {
        "LX0609-06-01-04",
        "LX0609-06-01-05",
        "LX0609-06-03-03",
        "LX0609-06-03-04",
    }:
        report_source = (
            "exam_item_report"
            if normalized_rule.startswith("LX0609-06-01-")
            else "labtest_master"
        )
        report_rows = case._filtered_rows_for_source(report_source)
        report_flags = sorted(
            (
                str(r.get("exam_id") or r.get("test_id") or r.get("document_id") or ""),
                bool(
                    (rt := _parse_local_datetime(r.get("report_time") or r.get("report_datetime")))
                    is not None
                    and cutoff_local >= rt + timedelta(hours=24)
                ),
            )
            for r in report_rows
        )
        return build_maturity_signature(
            {
                "rule_id": normalized_rule,
                "kind": "report_24h",
                "report_maturity": report_flags,
            }
        )

    # D 组抗菌药时限：05-01-03 (48-72h) / 05-01-06 (24h)
    if normalized_rule in {"LX0609-05-01-03", "LX0609-05-01-06"}:
        hours = 72 if normalized_rule == "LX0609-05-01-03" else 24
        drug_rows = case._filtered_rows_for_source("inpat_drug_order", strip_future_stops=True)
        order_flags = sorted(
            (
                str(r.get("order_id") or ""),
                bool(
                    (st := _parse_local_datetime(r.get("planned_start_datetime") or r.get("prescribed_datetime")))
                    is not None
                    and cutoff_local >= st + timedelta(hours=hours)
                ),
            )
            for r in drug_rows
        )
        return build_maturity_signature(
            {
                "rule_id": normalized_rule,
                "kind": "antimicrobial_window",
                "hours": hours,
                "order_maturity": order_flags,
            }
        )

    # 其他规则（A 组内容、12-01-02、03-01-*、04-01-* 等）：
    # 对非时限内容规则使用稳定适用签名；对含时限的事件规则绑定当前日期以确保事件窗口推进必重评。
    adaptation = get_running_qc_rule_adaptation(normalized_rule)
    is_timeliness = bool(adaptation.is_timeliness) if adaptation is not None else False
    return build_maturity_signature(
        {
            "rule_id": normalized_rule,
            "kind": "event_timeliness" if is_timeliness else "content_static",
            **(
                {"cutoff_date": cutoff_local.date().isoformat()}
                if is_timeliness
                else {"static": True}
            ),
        }
    )


def build_rule_cache_key(
    case: TrialCase,
    rule_id: str,
    *,
    model_name: str = "",
    engine_version: str = RUNNING_QC_ENGINE_VERSION,
) -> RunningQcCacheKey:
    """为单条规则构造严格五条件缓存键（自动隔离无关来源）。"""

    normalized_rule = str(rule_id or "").strip().upper()
    contracts_by_id = {c.rule_id: c for c in load_luxian_0609_rule_contracts()}
    contract = contracts_by_id.get(normalized_rule)
    if contract is None:
        raise ValueError(f"unknown LX0609 rule id: {normalized_rule}")

    dep_sources = tuple(sorted(allowed_source_keys(normalized_rule)))
    materials_by_source: dict[str, Any] = {}
    coverage_by_source: dict[str, dict[str, Any]] = {}
    for src in dep_sources:
        if src == "evaluation_context.horizon":
            continue
        if src == "inpat_registration":
            has_reg = bool(case.has_registration_source and case.admission is not None)
            materials_by_source[src] = (
                [
                    {
                        "key": "inpat_registration",
                        "version": "1",
                        "state": "active",
                        "at": case.admission.isoformat() if case.admission else "",
                        "data": {
                            "admission_datetime": (
                                hospital_business_time(case.admission).isoformat()
                                if case.admission
                                else None
                            )
                        },
                    }
                ]
                if has_reg
                else []
            )
            coverage_by_source[src] = {"complete": has_reg, "status": "complete" if has_reg else "empty"}
            continue
        if src in case.material_revisions:
            materials_by_source[src] = case.material_revisions[src]
        elif src in case.documents:
            materials_by_source[src] = case._filtered_rows_for_source(src)
        elif "." in src:
            parent_src = src.split(".", 1)[0]
            if parent_src in case.material_revisions:
                materials_by_source[src] = case.material_revisions[parent_src]
            else:
                materials_by_source[src] = case._filtered_rows_for_source(
                    parent_src,
                    strip_future_stops=parent_src in {"inpat_nondrug_order", "inpat_drug_order"},
                )
        else:
            materials_by_source[src] = []
        src_complete = case.is_source_complete(src)
        coverage_by_source[src] = {
            "complete": src_complete,
            "status": "complete" if src_complete else "partial",
        }

    evidence_digest = compute_evidence_digest(
        rule_id=normalized_rule,
        dependent_source_keys=dep_sources,
        materials_by_source=materials_by_source,
        coverage_by_source=coverage_by_source,
    )
    model_prompt_digest = compute_model_prompt_digest(
        rule_id=normalized_rule,
        decision_authority=contract.decision_authority,
        model_name=model_name,
        prompt_version=contract.prompt_version,
        contract_version=contract.contract_version,
        rule_version=contract.rule_version,
    )
    maturity_signature = compute_running_maturity_signature(case, normalized_rule)
    if "surgery_record" in dep_sources:
        # 旧版可能按开始时间或无效 ISO 时间产出可缓存结论，禁止跨版本复用。
        maturity_signature = build_maturity_signature({
            "maturity": maturity_signature, "surgery_clock": "actual-end-v1",
        })
    if normalized_rule in _COURSE_FREQUENCY and case.senior_record_times:
        maturity_signature = build_maturity_signature({
            "maturity": maturity_signature,
            "senior_record_times": sorted(case.senior_record_times.items()),
        })

    return RunningQcCacheKey(
        source_id=case.source_id,
        institute_id=case.ref.institute_id,
        patient_id=case.ref.patient_id,
        visit_id=case.ref.visit_id,
        rule_id=normalized_rule,
        rule_version=contract.rule_version,
        engine_version=engine_version,
        evidence_digest=evidence_digest,
        model_prompt_digest=model_prompt_digest,
        maturity_signature=maturity_signature,
    )


async def evaluate_running_case(
    case: TrialCase,
    *,
    rule_ids: Iterable[str] | None = None,
    llm_client: Any,
    settings: Any,
    cache: RunningQcCacheStore | None = None,
    include_contract_rules: bool = True,
    model_name: str = "",
    engine_version: str = RUNNING_QC_ENGINE_VERSION,
) -> dict[str, Any]:
    """运行病历质控统一入口（供调度、手动复查与千例压测直接调用）。

    保证：
    1. 拦截 ``OUT`` / ``CONFLICT`` / ``LEAVING`` / 未达 ``HIGH`` 准入状态；
    2. 自动过滤 E 组 6 条终末规则、全部暂停规则与阻断规则；
    3. 启用 ``cache`` 时，先按当前 ``case.cutoff`` 确定性计算 5 条件键并查缓存，
       仅对未命中规则调用底层 ``luxian_0609`` 执行引擎，并仅缓存确定性终态 S01/S02/S03；
    4. 完整透出七态投影（S01–S07）、缓存命中统计及模型调用量统计。
    """

    if case.status not in {"HIGH", "VERIFIED"}:
        raise ValueError(f"pending or blocked roster verification: {case.status}")
    if not case.has_admission_basis:
        raise ValueError(case.admission_gate_reason or "missing_admission_basis")

    requested_rule_ids = (
        RUNNING_PHASE1_ADAPTED_RULE_IDS if rule_ids is None else rule_ids
    )
    partitioned = partition_running_rule_ids(
        requested_rule_ids,
        include_contract_rules=include_contract_rules,
        include_blocked=False,
    )
    selected = partitioned["executable"]
    resolved_model_name = (
        str(model_name or "").strip()
        or str(getattr(settings, "LLM_MODEL", "") or getattr(settings, "DEEPSEEK_MODEL", "") or "").strip()
        or "default"
    )

    cached_results_by_rule: dict[str, dict[str, Any]] = {}
    cache_keys_by_rule: dict[str, RunningQcCacheKey] = {}
    uncached_rule_ids: list[str] = []
    skipped_llm_calls = 0

    if cache is not None:
        for rid in selected:
            cache_key = build_rule_cache_key(
                case,
                rid,
                model_name=resolved_model_name,
                engine_version=engine_version,
            )
            cache_keys_by_rule[rid] = cache_key
            hit = cache.get(cache_key)
            if hit is not None:
                reused = deepcopy(hit.result)
                reused["cache_hit"] = True
                reused.update(ensure_seven_state_fields(reused))
                cached_results_by_rule[rid] = reused
                skipped_llm_calls += hit.llm_call_count
            else:
                uncached_rule_ids.append(rid)
    else:
        uncached_rule_ids = list(selected)

    fresh_results_by_rule: dict[str, dict[str, Any]] = {}
    llm_call_count = 0
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0

    if uncached_rule_ids:
        uncached_tuple = tuple(uncached_rule_ids)
        active, paused = partition_luxian_0609_rule_scope(uncached_tuple)
        if paused or set(active) != set(uncached_tuple):
            raise ValueError("running scope drift")
        day = hospital_business_time(case.cutoff).date().isoformat()
        (horizon,) = build_record_evaluation_horizon_snapshot(
            [
                {
                    **case.ref.as_dict(),
                    "scope": "running",
                    "admission_datetime": case.admission,
                }
            ],
            task_frozen_date=day,
        )
        horizon["running_as_of"] = case.cutoff.astimezone(HOSPITAL_TIMEZONE).isoformat()

        has_untimed_content_only = any(
            any(row.get("_event_time_missing") is True for row in docs)
            for docs in case.content_only_documents.values()
        ) or any(
            isinstance(ex, Mapping) and str(ex.get("reason") or "").strip() == "missing_event_time"
            for ex in case.excluded_materials
        )

        execution_batches: list[tuple[tuple[str, ...], Any]] = []
        if case.senior_record_times:
            frequency_ids = tuple(rid for rid in uncached_tuple if rid in _COURSE_FREQUENCY)
            if frequency_ids:
                execution_batches.append((
                    frequency_ids,
                    partial(case.read_for_timeliness, course_frequency=True),
                ))
                uncached_tuple = tuple(rid for rid in uncached_tuple if rid not in _COURSE_FREQUENCY)
        if has_untimed_content_only:
            timeliness_ids = tuple(
                rid
                for rid in uncached_tuple
                if (spec := get_running_qc_rule_adaptation(rid)) is not None and spec.is_timeliness
            )
            content_ids = tuple(rid for rid in uncached_tuple if rid not in set(timeliness_ids))
            if _FIRST_COURSE_TIMER in timeliness_ids and case.content_only_documents.get("first_course_record"):
                # 仅首程 8h 可使用独立提交证据，其他规则继续排除缺事件时钟的材料。
                execution_batches.append((
                    (_FIRST_COURSE_TIMER,),
                    partial(case.read_for_timeliness, allow_first_submission=True),
                ))
                timeliness_ids = tuple(rid for rid in timeliness_ids if rid != _FIRST_COURSE_TIMER)
            if timeliness_ids:
                execution_batches.append((timeliness_ids, case.read_for_timeliness))
            if content_ids:
                execution_batches.append((content_ids, case.read))
        elif uncached_tuple:
            execution_batches.append((uncached_tuple, case.read))

        rule_llm_calls: dict[str, int] = {}
        rule_tokens: dict[str, int] = {}
        aggregated_rows: list[dict[str, Any]] = []

        for batch_rule_ids, row_reader in execution_batches:
            other, context = await prepare_luxian_0609_execution(
                rule_set_key="luxian_0609_qc_v1",
                prepared_rules=[],
                **case.ref.as_dict(),
                selected_customer_rule_ids=batch_rule_ids,
                medical_text="",
                evidence_payload={},
                llm_client=llm_client,
                settings=settings,
                evaluation_as_of_date=day,
                evaluation_horizon_snapshot=horizon,
                trial_row_reader=row_reader,
            )
            if other or not context.enabled or not context.unified_engine_used:
                raise ValueError("running execution unavailable")
            aggregated = aggregate_luxian_0609_orchestrated_results(
                orchestrated={},
                context=context,
                visit_id=case.ref.visit_id,
                model_name=resolved_model_name,
                evidence_payload={},
                execution_rule_count=len(batch_rule_ids),
            )
            if Counter(row["rule_id"] for row in aggregated["results"]) != Counter(batch_rule_ids):
                raise ValueError("incomplete running result")

            llm_call_count += int(context.native_llm_call_count or 0)
            prompt_tokens += int(context.native_prompt_tokens or 0)
            completion_tokens += int(context.native_completion_tokens or 0)
            total_tokens += int(context.native_total_tokens or 0)

            for attr in context.native_usage_attributions:
                covered = tuple(attr.covered_customer_rule_ids or ())
                if not covered:
                    continue
                per_rule_calls = max(1, attr.llm_call_count // len(covered)) if attr.llm_call_count > 0 else 0
                per_rule_tokens = attr.total_tokens // len(covered) if attr.total_tokens > 0 else 0
                for rid in covered:
                    rule_llm_calls[rid] = rule_llm_calls.get(rid, 0) + per_rule_calls
                    rule_tokens[rid] = rule_tokens.get(rid, 0) + per_rule_tokens
            aggregated_rows.extend(aggregated["results"])

        for row in aggregated_rows:
            rid = str(row["rule_id"]).upper()
            enriched = {**row, **ensure_seven_state_fields(row), "cache_hit": False}
            fresh_results_by_rule[rid] = enriched
            if cache is not None and rid in cache_keys_by_rule:
                cache.put(
                    cache_keys_by_rule[rid],
                    enriched,
                    llm_call_count=rule_llm_calls.get(rid, 0),
                    total_tokens=rule_tokens.get(rid, 0),
                )

    ordered_results = [
        cached_results_by_rule[rid]
        if rid in cached_results_by_rule
        else fresh_results_by_rule[rid]
        for rid in selected
    ]
    hits = len(cached_results_by_rule)
    misses = len(uncached_rule_ids)
    total_lookups = hits + misses

    return {
        "formal": not case.is_trial,
        "is_trial": case.is_trial,
        "scene": "running",
        "source_id": case.source_id,
        "case_ref": case.ref.as_dict(),
        "roster_status": case.status,
        "verified_inpatient": case.verified_inpatient,
        "evaluation_cutoff": case.cutoff.isoformat(),
        "as_of": case.cutoff.isoformat(),
        "selected_rule_ids": list(selected),
        "excluded_rule_ids": {
            "terminal_only": list(partitioned["excluded_terminal_only"]),
            "paused": list(partitioned["excluded_paused"]),
            "blocked": list(partitioned["excluded_blocked"]),
            "contract_excluded": list(partitioned["excluded_contract"]),
            "unknown": list(partitioned["unknown"]),
        },
        "results": ordered_results,
        "seven_state_counts": summarize_seven_state_counts(ordered_results),
        "cache_summary": {
            "enabled": cache is not None,
            "hits": hits,
            "misses": misses,
            "hit_rate": round(hits / total_lookups, 6) if total_lookups > 0 else 0.0,
            "skipped_llm_calls": skipped_llm_calls,
        },
        "usage": {
            "llm_call_count": llm_call_count,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        },
    }


async def evaluate_trial(case: TrialCase, *, llm_client: Any, settings: Any) -> list[dict[str, Any]]:
    """结果仅供本次预览，无 batch job、终末结果、扣分、跨院缓存。"""

    if case.status != "HIGH":
        raise ValueError("pending roster verification")
    if not case.has_admission_basis:
        raise ValueError(case.admission_gate_reason or "missing_admission_basis")
    checks = case.schedule()
    selected = tuple(item["rule_id"] for item in checks if item["phase"] == "ready")
    if not selected:
        return checks
    active, paused = partition_luxian_0609_rule_scope(selected)
    if paused or set(active) != set(selected):
        raise ValueError("trial scope drift")
    day = hospital_business_time(case.cutoff).date().isoformat()
    (horizon,) = build_record_evaluation_horizon_snapshot(
        [
            {
                **case.ref.as_dict(),
                "scope": "running",
                "admission_datetime": case.admission,
            }
        ],
        task_frozen_date=day,
    )
    horizon["running_as_of"] = case.cutoff.astimezone(HOSPITAL_TIMEZONE).isoformat()
    other, context = await prepare_luxian_0609_execution(
        rule_set_key="luxian_0609_qc_v1",
        prepared_rules=[],
        **case.ref.as_dict(),
        selected_customer_rule_ids=selected,
        medical_text="",
        evidence_payload={},
        llm_client=llm_client,
        settings=settings,
        evaluation_as_of_date=day,
        evaluation_horizon_snapshot=horizon,
        trial_row_reader=case.read,
    )
    if other or not context.enabled or not context.unified_engine_used:
        raise ValueError("trial execution unavailable")
    result = aggregate_luxian_0609_orchestrated_results(
        orchestrated={},
        context=context,
        visit_id=case.ref.visit_id,
        model_name="",
        evidence_payload={},
        execution_rule_count=len(selected),
    )
    if Counter(row["rule_id"] for row in result["results"]) != Counter(selected):
        raise ValueError("incomplete trial result")
    states = {r["rule_id"]: ensure_seven_state_fields(r) for r in result["results"]}
    for item in checks:
        state = states.get(item["rule_id"])
        if state:
            item.update(
                phase="evaluated",
                code=state["business_status_code"],
                label=state["business_status_label"],
            )
    return checks


def trial_view(case: TrialCase, checks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    names = {r.rule_id: r.qc_point for r in load_luxian_0609_rule_master()}
    return {
        "formal": False,
        "status": case.status,
        "as_of": case.cutoff.isoformat(),
        "checks": [
            dict(item, title=names[item["rule_id"]])
            for item in (case.schedule() if checks is None else checks)
        ],
    }


__all__ = [
    "CONTENT",
    "DOCUMENTS",
    "RUNNING_CACHE_SOURCES",
    "RUNNING_CLINICAL_SOURCES",
    "RUNNING_QC_ENGINE_VERSION",
    "STATUSES",
    "TIMERS",
    "RunningCaseSnapshot",
    "TrialCase",
    "build_rule_cache_key",
    "build_running_case_snapshot",
    "compute_running_maturity_signature",
    "evaluate_running_case",
    "evaluate_trial",
    "load_running_case",
    "load_trial_case",
    "trial_view",
]

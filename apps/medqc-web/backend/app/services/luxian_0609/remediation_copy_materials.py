"""LX0609 质控结果修改建议与一键复制的历史材料只读读取与受控提取器。

硬边界：
- 查看历史质控结果时，优先且仅读取与原 job_id 绑定的冻结材料快照（case_material_snapshot）；
- 当历史任务未保留冻结材料时，绝不回查实时 EMR 伪造历史证据，只降级为 saved_result_only；
- 所有提取函数严格只读、确定性、零 LLM 调用、零数据库写入。
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from datetime import date, datetime
import re
import threading
import time
from typing import Any

from fastapi import HTTPException

from .. import case_material_snapshot as case_material
from ..qc_workspace.canonical_result_store import customer_safe_projection_key, keyed_ref

_FROZEN_MATERIAL_CACHE_MAX_SIZE = 64
_FROZEN_MATERIAL_CACHE_TTL_SECONDS = 120.0
_FROZEN_MATERIAL_CACHE_LOCK = threading.Lock()
_FROZEN_MATERIAL_CACHE: OrderedDict[
    tuple[str, str, str, str, bool, str], tuple[float, dict[str, Any]]
] = OrderedDict()
_FROZEN_MATERIAL_STRIPE_LOCKS = tuple(threading.Lock() for _ in range(64))


def clear_frozen_material_cache() -> None:
    """清空冻结材料快照短时只读缓存（供测试隔离或维护调用）。"""
    with _FROZEN_MATERIAL_CACHE_LOCK:
        _FROZEN_MATERIAL_CACHE.clear()


_TIME_NORM_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::(\d{2}))?")
_PACKAGE_SPEC_RE = re.compile(
    r"(?:\*|×|x\s*\d+|/\s*(?:盒|瓶|支|板|袋|粒|片|丸|贴|罐)|"
    r"\d+\s*(?:片|粒|袋|支|丸|贴)\s*/\s*(?:盒|瓶|板|袋)|"
    r"^\s*\d+(?:\.\d+)?\s*(?:盒|瓶|板|罐)\s*$)",
    re.IGNORECASE,
)
_DOUBTFUL_UNIT_RE = re.compile(
    r"(?:盒|瓶|板|罐|箱|打|套|规格|包装)",
    re.IGNORECASE,
)
_KNOWN_DOSE_UNIT_RE = re.compile(
    r"(?:mg|g|ug|μg|mcg|ml|mL|L|IU|U|万U|片|粒|袋|支|丸|滴|喷|贴|吸|次|mmol|g/d)",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(
    r"(?:\d+\s*(?:天|日|周|月)|连用\s*\d+\s*(?:天|日|周|月)|共\s*\d+\s*(?:天|日|周|月)|"
    r"每日\s*\d+\s*次|bid|tid|qid|qd|qn|q\d+h|st|prn|早晚各)",
    re.IGNORECASE,
)
_DURATION_DAYS_RE = re.compile(
    r"(?:(\d+\s*(?:天|日|周|月|小时|h|年))|(?:反复|持续|间断)?[^，。；;\n]{0,12}?\d+\s*(?:天|日|周|月|小时|年))",
    re.IGNORECASE,
)
_NON_AUTHORITATIVE_TIME_FIELDS = frozenset(
    {
        "record_time",
        "record_datetime",
        "submit_time",
        "submitted_at",
        "sign_time",
        "signed_time",
        "create_time",
        "created_at",
        "update_time",
        "updated_at",
    }
)
_IDENTITY_FIELDS = (
    "source_version_key",
    "document_id",
    "exam_id",
    "test_id",
    "labtest_id",
    "report_id",
    "pathology_exam_id",
    "pathology_id",
    "order_id",
    "prescription_item_id",
    "prescription_id",
    "application_id",
    "event_id",
    "diagnosis_id",
    "surgery_id",
    "id",
)


def clean_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return re.sub(r"\s+", " ", str(value)).strip()


def first_text(row: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = clean_text(row.get(key))
        if value:
            return value
    return ""


def normalize_timestamp(value: Any) -> str:
    text = clean_text(value)
    if not text:
        return ""
    match = _TIME_NORM_RE.search(text)
    if match:
        sec = match.group(3) or "00"
        return f"{match.group(1)} {match.group(2)}:{sec}"
    return text


def is_deleted_row(row: Mapping[str, Any]) -> bool:
    raw = str(row.get("is_deleted") or "").strip().lower()
    return raw in {"1", "true", "yes"}


def row_source_ref(row: Mapping[str, Any]) -> str:
    existing = clean_text(row.get("source_ref"))
    if existing.startswith("src_"):
        return existing
    doc_id = first_text(row, *_IDENTITY_FIELDS)
    if not doc_id:
        return ""
    try:
        key = customer_safe_projection_key()
        return keyed_ref("src", doc_id, hmac_key=key)
    except Exception:
        return ""


def load_job_bound_frozen_material(
    *,
    job_id: str,
    identity: tuple[str, str, str],
    needs_donghua_proof: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """按原任务谱系读取绑定到该 job_id 的冻结材料快照；缺失时不回退实时 EMR。"""

    normalized_job_id = clean_text(job_id)
    if not normalized_job_id or not all(clean_text(part) for part in identity):
        return None, "saved_result_only"

    from ...database import clinical_connection as clinical
    from ...database.connection import SessionLocal
    from ..custom_qc_workspace_service import _batch_jobs_table
    from ..saved_result_access import (
        _saved_job_material_owner,
        require_selected_donghua_job,
    )

    if SessionLocal is None:
        return None, "saved_result_only"
    jobs_table = _batch_jobs_table()
    if jobs_table is None:
        return None, "saved_result_only"

    norm_identity = (
        clean_text(identity[0]),
        clean_text(identity[1]),
        clean_text(identity[2]),
    )
    active_binding = str((clinical.current_selection() or {}).get("binding") or "").strip()
    cache_key = (
        normalized_job_id,
        norm_identity[0],
        norm_identity[1],
        norm_identity[2],
        bool(needs_donghua_proof),
        active_binding,
    )
    now = time.monotonic()
    with _FROZEN_MATERIAL_CACHE_LOCK:
        cached = _FROZEN_MATERIAL_CACHE.get(cache_key)
        if cached is not None:
            expires_at, cached_snapshot = cached
            if now < expires_at:
                _FROZEN_MATERIAL_CACHE.move_to_end(cache_key)
                return cached_snapshot, "frozen_job_snapshot"
            _FROZEN_MATERIAL_CACHE.pop(cache_key, None)
        inflight_lock = _FROZEN_MATERIAL_STRIPE_LOCKS[hash(cache_key) % len(_FROZEN_MATERIAL_STRIPE_LOCKS)]

    with inflight_lock:
        now = time.monotonic()
        with _FROZEN_MATERIAL_CACHE_LOCK:
            cached = _FROZEN_MATERIAL_CACHE.get(cache_key)
            if cached is not None:
                expires_at, cached_snapshot = cached
                if now < expires_at:
                    _FROZEN_MATERIAL_CACHE.move_to_end(cache_key)
                    return cached_snapshot, "frozen_job_snapshot"
                _FROZEN_MATERIAL_CACHE.pop(cache_key, None)

        try:
            with SessionLocal() as session:
                if needs_donghua_proof:
                    snapshot = require_selected_donghua_job(
                        session, jobs_table, normalized_job_id, identity
                    )
                else:
                    source, material_job_id = _saved_job_material_owner(
                        session, jobs_table, normalized_job_id, identity
                    )
                    with clinical.selected(source):
                        snapshot = case_material.load(material_job_id, identity)
        except (HTTPException, case_material.MaterialSnapshotError):
            return None, "saved_result_only"
        except Exception:
            return None, "saved_result_only"

        if isinstance(snapshot, dict) and (
            isinstance(snapshot.get("tables"), Mapping)
            or isinstance(snapshot.get("documents"), Mapping)
            or isinstance(snapshot.get("optional_views"), Mapping)
        ):
            with _FROZEN_MATERIAL_CACHE_LOCK:
                _FROZEN_MATERIAL_CACHE[cache_key] = (
                    time.monotonic() + _FROZEN_MATERIAL_CACHE_TTL_SECONDS,
                    snapshot,
                )
                _FROZEN_MATERIAL_CACHE.move_to_end(cache_key)
                while len(_FROZEN_MATERIAL_CACHE) > _FROZEN_MATERIAL_CACHE_MAX_SIZE:
                    _FROZEN_MATERIAL_CACHE.popitem(last=False)
            return snapshot, "frozen_job_snapshot"
        return None, "saved_result_only"


def table_rows(
    frozen_material: Mapping[str, Any] | None,
    *table_names: str,
) -> list[dict[str, Any]]:
    if not isinstance(frozen_material, Mapping):
        return []
    tables = frozen_material.get("tables")
    if not isinstance(tables, Mapping):
        return []
    rows: list[dict[str, Any]] = []
    for name in table_names:
        raw_rows = tables.get(name)
        if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
            continue
        for entry in raw_rows:
            if isinstance(entry, Mapping) and not is_deleted_row(entry):
                row = dict(entry)
                row.setdefault("_source_table", name)
                rows.append(row)
    return rows


def frozen_documents(
    frozen_material: Mapping[str, Any] | None,
    *source_tables: str,
) -> list[dict[str, Any]]:
    if not isinstance(frozen_material, Mapping):
        return []
    docs_container = frozen_material.get("documents")
    raw_docs: Any = None
    if isinstance(docs_container, Mapping):
        raw_docs = docs_container.get("documents")
    elif isinstance(docs_container, Sequence) and not isinstance(docs_container, (str, bytes)):
        raw_docs = docs_container
    if not isinstance(raw_docs, Sequence) or isinstance(raw_docs, (str, bytes)):
        return []
    wanted = {name.strip().lower() for name in source_tables if name.strip()}
    results: list[dict[str, Any]] = []
    for doc in raw_docs:
        if not isinstance(doc, Mapping):
            continue
        src = clean_text(doc.get("source_table") or doc.get("doc_type")).lower()
        if wanted and src not in wanted:
            continue
        results.append(dict(doc))
    return results


def extract_admission_facts(
    frozen_material: Mapping[str, Any] | None,
) -> dict[str, Any]:
    rows = table_rows(frozen_material, "admission_record")
    diag_rows = table_rows(frozen_material, "admission_record_diagnosis", "diagnosis")
    if not rows:
        return {}
    row = rows[0]
    first_diag = first_text(
        row,
        "primary_diagnosis",
        "first_diagnosis",
        "admission_diagnosis",
        "initial_diagnosis",
    )
    if not first_diag and diag_rows:
        sorted_diags = sorted(
            diag_rows,
            key=lambda item: int(item.get("diagnosis_order") or item.get("seq") or 999)
            if str(item.get("diagnosis_order") or item.get("seq") or "").isdigit()
            else 999,
        )
        first_diag = first_text(sorted_diags[0], "diagnosis_name", "diagnosis")
    return {
        "chief_complaint": first_text(row, "chief_complaint", "main_suit"),
        "present_illness": first_text(
            row,
            "present_illness_history",
            "history_of_present_illness",
            "hpi",
            "present_illness",
        ),
        "physical_exam": first_text(row, "physical_exam", "physical_examination", "specialty_exam"),
        "auxiliary_exam": first_text(row, "auxiliary_exam", "auxiliary_examination"),
        "first_diagnosis": first_diag,
        "record_time": normalize_timestamp(first_text(row, "record_time", "record_datetime")),
        "source_ref": row_source_ref(row),
    }


def extract_authoritative_death_times(
    frozen_material: Mapping[str, Any] | None,
    facts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """提取当前就诊所有权威死亡时间，严格排除记录/提交/签名时间。"""
    candidates: list[dict[str, str]] = []
    sources = (
        ("inpat_registration", "住院登记", ("death_datetime", "death_time", "clinical_death_time")),
        ("death_record", "死亡记录", ("death_datetime", "death_time", "clinical_death_time")),
        ("discharge_record", "出院记录", ("death_datetime", "death_time")),
        ("rescue_record", "抢救记录", ("death_datetime", "death_time")),
    )
    for table_name, label, fields in sources:
        for row in table_rows(frozen_material, table_name):
            for field in fields:
                if field in _NON_AUTHORITATIVE_TIME_FIELDS:
                    continue
                raw_val = first_text(row, field)
                if not raw_val:
                    continue
                norm = normalize_timestamp(raw_val)
                candidates.append(
                    {
                        "source_table": table_name,
                        "source_label": label,
                        "field": field,
                        "raw_value": raw_val,
                        "normalized": norm,
                        "source_ref": row_source_ref(row),
                    }
                )
    if not candidates and isinstance(facts, Mapping):
        fact_time = clean_text(facts.get("death_time") or facts.get("authoritative_death_time"))
        if fact_time:
            candidates.append(
                {
                    "source_table": "saved_facts",
                    "source_label": "质控已核验死亡时间",
                    "field": "death_time",
                    "raw_value": fact_time,
                    "normalized": normalize_timestamp(fact_time),
                    "source_ref": "",
                }
            )

    distinct_times = list(dict.fromkeys(entry["normalized"] for entry in candidates if entry["normalized"]))
    has_conflict = len(distinct_times) > 1
    if isinstance(facts, Mapping) and facts.get("death_time_conflict") is True:
        has_conflict = True
    return {
        "candidates": candidates,
        "distinct_times": distinct_times,
        "has_conflict": has_conflict,
        "authoritative_time": distinct_times[0] if len(distinct_times) == 1 and not has_conflict else "",
    }


def _evaluate_medication_dose_doubt(
    *,
    dose_text: str,
    dose_unit: str,
    specification: str,
) -> tuple[bool, str]:
    """检测剂量/单位疑点，只标疑点提醒医生核对，绝不自动换算或改写。"""
    reasons: list[str] = []
    compact_dose = clean_text(dose_text)
    compact_unit = clean_text(dose_unit)
    compact_spec = clean_text(specification)
    combined_dose = f"{compact_dose}{compact_unit}".strip()

    if not compact_dose:
        reasons.append("剂量缺失，请核对原处方")
    if compact_dose and compact_spec and compact_dose.replace(" ", "") == compact_spec.replace(" ", ""):
        reasons.append("剂量字段与药品包装规格一致，严禁将包装规格直接当作单次剂量，请医师核对")
    if compact_dose and _PACKAGE_SPEC_RE.search(compact_dose):
        reasons.append("剂量疑似包含包装规格或换算乘号，系统不自动换算，请医师核对单次用量")
    if compact_unit and _DOUBTFUL_UNIT_RE.search(compact_unit):
        reasons.append("剂量单位疑似包装单位而非给药剂量单位，请医师核对")
    if compact_dose and not compact_unit and not _KNOWN_DOSE_UNIT_RE.search(compact_dose):
        reasons.append("剂量缺少明确单位，系统不自动补齐或换算，请医师核对")
    if combined_dose and ("/" in combined_dose or "*" in combined_dose or "×" in combined_dose):
        msg = "剂量包含复合规格符号，请医师核对实际单次剂量与单位"
        if msg not in reasons and not any("包装规格" in item for item in reasons):
            reasons.append(msg)

    return bool(reasons), "；".join(dict.fromkeys(reasons))


def _is_discharge_rx_header(row: Mapping[str, Any]) -> bool:
    order_type = first_text(row, "order_type", "prescription_type", "rx_type").lower()
    status = first_text(row, "order_status", "status").lower()
    if any(bad in status for bad in ("cancel", "作废", "撤销", "停用", "无效", "退药")):
        return False
    if not order_type:
        return True
    return any(tok in order_type for tok in ("出院", "带药", "discharge", "take_home"))


def extract_discharge_prescription_items(
    frozen_material: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """严格按正式出院带药处方逐行提取药品字段，绝不跨行借用相邻药品字段。"""
    results: list[dict[str, Any]] = []
    if not isinstance(frozen_material, Mapping):
        return results

    # 1. 优先读取冻结快照中的 optional_views.discharge_prescriptions
    #    同时兼容嵌套结构（prescriptions/groups 每项含 items）与真实冻结快照的扁平结构（prescriptions 头列表 + 顶层 items 列表）
    optional_views = frozen_material.get("optional_views")
    if isinstance(optional_views, Mapping):
        rx_view = optional_views.get("discharge_prescriptions")
        if isinstance(rx_view, Mapping):
            groups = rx_view.get("prescriptions") or rx_view.get("groups") or []
            flat_items = rx_view.get("items")
            has_nested_items = (
                isinstance(groups, Sequence)
                and not isinstance(groups, (str, bytes))
                and any(
                    isinstance(group, Mapping)
                    and isinstance(group.get("items"), Sequence)
                    and not isinstance(group.get("items"), (str, bytes))
                    and bool(group.get("items"))
                    for group in groups
                )
            )
            if has_nested_items:
                for group in groups:
                    if not isinstance(group, Mapping) or is_deleted_row(group):
                        continue
                    if not _is_discharge_rx_header(group):
                        continue
                    rx_time = normalize_timestamp(
                        first_text(group, "prescribed_datetime", "order_time", "prescribe_time")
                    )
                    group_ref = row_source_ref(group)
                    items = group.get("items") or []
                    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
                        continue
                    for idx, item in enumerate(items, start=1):
                        if not isinstance(item, Mapping) or is_deleted_row(item):
                            continue
                        name = first_text(item, "generic_name", "drug_name", "brand_name")
                        if not name:
                            continue
                        spec = first_text(item, "drug_specification", "specification", "spec")
                        dose_val = first_text(item, "single_dose", "dose", "dosage")
                        dose_unit = first_text(item, "single_dose_unit", "dose_unit")
                        route = first_text(item, "drug_apply_method", "route", "administration_route")
                        freq = first_text(item, "drug_frequency", "frequency")
                        duration = first_text(item, "duration", "medication_duration", "course_days", "use_days")
                        doubtful, doubt_reason = _evaluate_medication_dose_doubt(
                            dose_text=dose_val,
                            dose_unit=dose_unit,
                            specification=spec,
                        )
                        results.append(
                            {
                                "id": first_text(item, "prescription_item_id", "item_id", "id")
                                or f"rx_opt_{len(results) + 1}_{idx}",
                                "drug_name": name,
                                "specification": spec,
                                "dose": dose_val,
                                "dose_unit": dose_unit,
                                "route": route,
                                "frequency": freq,
                                "duration": duration,
                                "record_time": rx_time,
                                "source_label": "出院带药处方",
                                "source_ref": row_source_ref(item) or group_ref,
                                "doubtful": doubtful,
                                "doubt_reason": doubt_reason,
                            }
                        )
                if results:
                    return results
            elif isinstance(flat_items, Sequence) and not isinstance(flat_items, (str, bytes)):
                flat_headers = (
                    [h for h in groups if isinstance(h, Mapping) and not is_deleted_row(h)]
                    if isinstance(groups, Sequence) and not isinstance(groups, (str, bytes))
                    else []
                )
                valid_opt_rx_ids: dict[str, Mapping[str, Any]] = {}
                for header in flat_headers:
                    if not _is_discharge_rx_header(header):
                        continue
                    rx_id = first_text(header, "prescription_id", "id")
                    if rx_id:
                        valid_opt_rx_ids[rx_id] = header
                if flat_headers and not valid_opt_rx_ids:
                    return []
                for idx, item in enumerate(flat_items, start=1):
                    if not isinstance(item, Mapping) or is_deleted_row(item):
                        continue
                    rx_id = first_text(item, "prescription_id")
                    if flat_headers and (not rx_id or rx_id not in valid_opt_rx_ids):
                        continue
                    header = valid_opt_rx_ids.get(rx_id, {})
                    name = first_text(item, "generic_name", "drug_name", "brand_name")
                    if not name:
                        continue
                    spec = first_text(item, "drug_specification", "specification", "spec")
                    dose_val = first_text(item, "single_dose", "dose", "dosage")
                    dose_unit = first_text(item, "single_dose_unit", "dose_unit")
                    route = first_text(item, "drug_apply_method", "route", "administration_route")
                    freq = first_text(item, "drug_frequency", "frequency")
                    duration = first_text(item, "duration", "medication_duration", "course_days", "use_days")
                    rx_time = normalize_timestamp(
                        first_text(header, "prescribed_datetime", "order_time", "prescribe_time", "record_time")
                        or first_text(item, "prescribed_datetime", "order_time", "record_time")
                    )
                    doubtful, doubt_reason = _evaluate_medication_dose_doubt(
                        dose_text=dose_val,
                        dose_unit=dose_unit,
                        specification=spec,
                    )
                    results.append(
                        {
                            "id": first_text(item, "prescription_item_id", "item_id", "id")
                            or f"rx_opt_flat_{idx}",
                            "drug_name": name,
                            "specification": spec,
                            "dose": dose_val,
                            "dose_unit": dose_unit,
                            "route": route,
                            "frequency": freq,
                            "duration": duration,
                            "record_time": rx_time,
                            "source_label": "出院带药处方",
                            "source_ref": row_source_ref(item) or row_source_ref(header),
                            "doubtful": doubtful,
                            "doubt_reason": doubt_reason,
                        }
                    )
                if results:
                    return results

    # 2. 回退读取冻结表中的 inpat_prescription + inpat_prescription_item
    headers = table_rows(frozen_material, "inpat_prescription")
    valid_rx_ids: dict[str, dict[str, Any]] = {}
    for header in headers:
        if not _is_discharge_rx_header(header):
            continue
        rx_id = first_text(header, "prescription_id", "id")
        if rx_id:
            valid_rx_ids[rx_id] = header
    if headers and not valid_rx_ids:
        return []

    item_rows = table_rows(frozen_material, "inpat_prescription_item")
    for idx, item in enumerate(item_rows, start=1):
        rx_id = first_text(item, "prescription_id")
        if headers and (not rx_id or rx_id not in valid_rx_ids):
            continue
        header = valid_rx_ids.get(rx_id, {})
        name = first_text(item, "generic_name", "drug_name", "brand_name")
        if not name:
            continue
        spec = first_text(item, "drug_specification", "specification", "spec")
        dose_val = first_text(item, "single_dose", "dose", "dosage")
        dose_unit = first_text(item, "single_dose_unit", "dose_unit")
        route = first_text(item, "drug_apply_method", "route", "administration_route")
        freq = first_text(item, "drug_frequency", "frequency")
        duration = first_text(item, "duration", "medication_duration", "course_days", "use_days")
        rx_time = normalize_timestamp(
            first_text(header, "prescribed_datetime", "order_time", "prescribe_time")
            or first_text(item, "prescribed_datetime", "order_time")
        )
        doubtful, doubt_reason = _evaluate_medication_dose_doubt(
            dose_text=dose_val,
            dose_unit=dose_unit,
            specification=spec,
        )
        results.append(
            {
                "id": first_text(item, "prescription_item_id", "item_id", "id")
                or f"rx_item_{idx}",
                "drug_name": name,
                "specification": spec,
                "dose": dose_val,
                "dose_unit": dose_unit,
                "route": route,
                "frequency": freq,
                "duration": duration,
                "record_time": rx_time,
                "source_label": "出院带药处方",
                "source_ref": row_source_ref(item) or row_source_ref(header),
                "doubtful": doubtful,
                "doubt_reason": doubt_reason,
            }
        )
    return results


def extract_imaging_reports(
    frozen_material: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    rows = table_rows(frozen_material, "exam_item_report", "exam_master")
    reports: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        conclusion = first_text(
            row,
            "exam_conclusion",
            "exam_impression",
            "conclusion",
            "impression",
            "exam_result",
            "result_content",
            "report_content",
        )
        item_name = first_text(row, "exam_item_name", "item_name", "exam_name", "order_name")
        site = first_text(row, "exam_part", "body_part", "site", "exam_site")
        report_time = normalize_timestamp(
            first_text(row, "report_datetime", "report_time", "exam_datetime", "exam_time")
        )
        finding = first_text(row, "exam_description", "description", "finding", "exam_finding")
        # 正式影像报告必须具备报告结论或影像所见；绝不把无报告结论的 exam_master 医嘱行当作正式报告
        if not (conclusion or finding):
            continue
        reports.append(
            {
                "id": first_text(row, "report_id", "exam_id", "id") or f"exam_{idx}",
                "item_name": item_name,
                "site": site,
                "report_time": report_time,
                "conclusion": conclusion or finding,
                "finding": finding,
                "is_positive": str(row.get("is_positive") or row.get("abnormal_flag") or "").strip().lower()
                in {"1", "true", "positive", "阳性", "h", "l", "ph", "pl"},
                "source_label": "检查报告",
                "source_ref": row_source_ref(row),
            }
        )
    return reports


def extract_pathology_sampling_facts(
    frozen_material: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """严格区分拟取材、已取材与已送检状态。"""
    records: list[dict[str, Any]] = []
    for table_name, default_label in (
        ("pathology_exam_master", "病理送检记录"),
        ("pathology_order", "病理申请/医嘱"),
        ("surgery_record", "手术记录"),
        ("daily_course_record", "病程记录"),
    ):
        for idx, row in enumerate(table_rows(frozen_material, table_name), start=1):
            site = first_text(row, "specimen_site", "sampling_site", "site", "body_part")
            specimen = first_text(row, "specimen_name", "specimen", "sample_name", "exam_item_name")
            status_raw = first_text(
                row,
                "sampling_status",
                "submission_status",
                "exam_status",
                "order_status",
                "status",
            )
            content = first_text(row, "surgery_process", "record_content", "description")
            rec_time = normalize_timestamp(
                first_text(
                    row,
                    "submission_time",
                    "sampling_time",
                    "request_datetime",
                    "order_time",
                    "surgery_end_time",
                    "record_time",
                )
            )
            combined = f"{status_raw} {content}"
            explicit_status = status_raw.strip()
            if explicit_status in {"拟取材", "计划取材", "待取材", "拟送检", "待送检"} or (
                table_name != "pathology_exam_master"
                and any(kw in combined for kw in ("拟取材", "拟行活检", "拟送检", "计划取材", "待取材", "待送检"))
            ):
                fact_stage = "拟取材"
            elif table_name == "pathology_exam_master" or explicit_status == "已送检" or any(
                kw in combined for kw in ("已送检", "已送病理", "送检病理", "送病理检查", "送检时间", "病理科接收")
            ):
                fact_stage = "已送检"
            elif explicit_status == "已取材" or any(
                kw in combined for kw in ("已取材", "取活检", "切取标本", "标本已取", "取材完成")
            ):
                fact_stage = "已取材"
            else:
                if table_name in {"surgery_record", "daily_course_record"} and not (site or specimen):
                    continue
                fact_stage = status_raw or "状态待核实"
            if not (site or specimen or fact_stage != "状态待核实"):
                continue
            records.append(
                {
                    "id": first_text(row, "pathology_exam_id", "pathology_id", "order_id", "id")
                    or f"path_sample_{table_name}_{idx}",
                    "site": site,
                    "specimen": specimen,
                    "stage": fact_stage,
                    "record_time": rec_time,
                    "source_label": default_label,
                    "source_ref": row_source_ref(row),
                }
            )
    return records


def extract_pathology_reports(
    frozen_material: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    rows = table_rows(frozen_material, "pathology_exam_report", "pathology_report")
    reports: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        site = first_text(row, "specimen_site", "specimen_name", "specimen", "site", "body_part")
        diagnosis = first_text(
            row,
            "pathology_diagnosis",
            "exam_conclusion",
            "conclusion",
            "diagnosis",
            "report_content",
            "result_content",
        )
        report_time = normalize_timestamp(
            first_text(row, "report_datetime", "report_time", "report_date")
        )
        if not diagnosis:
            continue
        reports.append(
            {
                "id": first_text(row, "pathology_exam_id", "pathology_id", "report_id", "id")
                or f"path_rpt_{idx}",
                "site": site or f"标本{idx}",
                "report_date": report_time,
                "diagnosis": diagnosis,
                "source_label": "病理报告",
                "source_ref": row_source_ref(row),
            }
        )
    return reports


def extract_culture_reports(
    frozen_material: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    rows = table_rows(
        frozen_material,
        "microbiology_report",
        "bacteria_culture_report",
        "labtest_item_report",
        "labtest_master",
    )
    reports: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        item_name = first_text(row, "test_name", "item_name", "lab_name", "exam_item_name")
        specimen = first_text(row, "specimen_name", "specimen", "sample_type", "sample_name")
        result = first_text(
            row,
            "culture_result",
            "organism_name",
            "bacteria_name",
            "result_value",
            "result_content",
            "result",
            "conclusion",
        )
        susceptibility = first_text(
            row,
            "susceptibility_result",
            "drug_sensitivity",
            "antimicrobial_susceptibility",
            "susceptibility",
        )
        report_date = normalize_timestamp(
            first_text(row, "report_datetime", "report_time", "submission_time", "sample_time")
        )
        # 过滤非培养检验项（来自通用 labtest 表时）
        if row.get("_source_table") in {"labtest_item_report", "labtest_master"}:
            combined = f"{item_name} {specimen} {result}"
            if not any(kw in combined for kw in ("培养", "细菌", "真菌", "药敏", "菌", "球菌", "杆菌")):
                continue
        if not (specimen or result):
            continue
        reports.append(
            {
                "id": first_text(row, "report_id", "labtest_id", "test_id", "id")
                or f"culture_{idx}",
                "specimen": specimen or item_name,
                "report_date": report_date,
                "result": result,
                "susceptibility": susceptibility,
                "source_label": "细菌培养报告",
                "source_ref": row_source_ref(row),
            }
        )
    return reports


_CONSULT_ANCHOR_RE = re.compile(
    r"(?:"
    r"(?:[\u4e00-\u9fffA-Za-z0-9()（）]{1,16}(?:科|组|中心|室|ICU))?"
    r"[\u4e00-\u9fff]{1,5}(?:副主任|主任|主治|住院|主诊|主管)?(?:医师|医生|药师|教授|专家|护士)"
    r"(?:会诊后?|查看(?:病人|患者)后?|查房后?|阅片后?|床旁查看后?)?"
    r"(?:指示|意见|建议|认为|指出|回复|答复|会诊|查房)?"
    r"|(?:请[\u4e00-\u9fffA-Za-z0-9()（）]{1,16}(?:科|组|中心|室|ICU)会诊(?:查房|协助诊治)?)"
    r"|(?:专科|专家)?(?:会诊后?)?(?:会诊意见|会诊建议|会诊指示|会诊回复|处理意见|治疗建议|诊疗意见|我科意见)(?:如下)?"
    r")\s*[:：]"
)
_CONSULT_ADVICE_INTRO_RE = re.compile(
    r"(?:"
    r"(?:(?:我科|本科室?)?(?:治疗|诊疗|处理|康复|用药|后续)?建议(?:如下)?)"
    r"|(?:(?:我科|本科室?)(?:处理|治疗|诊疗)?意见)"
    r"|(?:(?:处理|治疗|诊疗|处置|会诊)意见)"
    r"|(?:(?:处理|处置)(?:措施|方案)?)"
    r"|(?:(?:肠内|肠外|口服)?营养(?:支持|补充)?方案)"
    r")\s*[:：]"
)
_CONSULT_TRAILING_FEEDBACK_RE = re.compile(
    r"(?:"
    r"(?:[。；;！!，,\s]*(?:我科处理|本科室反馈|本科室处理|申请科室处置|执行情况|会诊执行)\s*[:：].*$)"
    r"|(?:[。；;！!，,\s]*(?:处理)\s*[;；:：]\s*(?:遵|尊|与|患者|已|拟|暂|密切|观察).*$)"
    r"|(?:(?:^|[。；;！!\n])\s*(?:以上|上述)?(?:会诊)?(?:意见|建议)?(?:均|已|予以|予|现|全部|一律)?(?:医嘱已执行|已执行|遵嘱|尊嘱|遵照|遵医嘱|遵会诊意见|尊会诊意见|按会诊意见|按建议|遵执).*$)"
    r"|(?:[，,\s]*(?:以上|上述)?(?:会诊)?(?:意见|建议)?(?:均|已|予以|予|现|全部|一律)?(?:医嘱已执行|已执行|遵嘱|尊嘱|遵照|遵医嘱|遵会诊意见|尊会诊意见|按会诊意见|按建议|遵执)(?:执行|落实|办理|照办)?[。！!\s]*$)"
    r"|(?:[。；;！!\n]\s*(?:(?:与)?患者(?:及)?家属|患方|向患者(?:及)?家属)[^。；;]*?(?:不考虑|不愿意|拒绝|同意|表示|沟通|商量).*$)"
    r"|(?:[。；;！!，,\s]*(?:医生|医师|记录者|记录医师)签名\s*[:：]?.*$)"
    r")"
)
_CONSULT_COURTESY_CLAUSE_RE = re.compile(
    r"^(?:"
    r"(?:如有(?:不适|病情变化|需要|疑问|异常|变化)[^。；;]*?(?:随访|联系|再请|复诊|告知|就诊|复查))"
    r"|(?:(?:请)?(?:随时)?(?:联系我科|再请我科|我科(?:愿)?随访|我科随诊|专科随访|不适随诊|谢邀|谢谢邀请|随诊|随访|余同贵科|余治疗同贵科|余遵贵科|余无特殊(?:处理)?))"
    r"|(?:(?:若|如|如果|必要时|视情况)[^。；;]*?(?:可转我科|转我科|转入我科|转入本科|再请我科|再请会诊|联系我科|我科随访|再评估)[^。；;]*)"
    r")$"
)
_CONSULT_RECAP_PREFIX_RE = re.compile(
    r"(?:查体|体检|专科检查|专科查体|肛查|神经系统查体|CT|MRI|DR|彩超|B超|超声|心电图|检验|化验|辅查|辅助检查|"
    r"血常规|血脂|肾功|肝功|凝血|糖化|proBNP|病史敬悉|病史已悉|病史据悉|"
    r"结合病史|我科诊断|我科考虑|中医诊断|西医诊断|诊断\s*[:：]|考虑\s*[:：]|印象\s*[:：]|辨证\s*[:：]|"
    r"患者呈|神志|气管插管|呼吸机|保留胃管|持续胃肠减压|请[\u4e00-\u9fff]{1,12}科?会诊)"
)
_CONSULT_ACTION_CUE_RE = re.compile(
    r"(?:(?:我科|本科室?)?(?:可(?:暂)?(?:予|予以|给予|行|口服|静滴|加用|使用|继续|加强|完善|复查|调整|停用|考虑予|配合)|"
    r"建议(?:予|予以|给予|行|口服|静滴|加用|使用|继续|加强|完善|复查|调整|停用|抗|补|控|监测|保持|禁食|流质|低盐|吸氧|雾化|引流|手术|置管|导尿|止痛|营养|康复|理疗|定期|请)|"
    r"(?:暂)?(?:予以|给予)(?:[\u4e00-\u9fffA-Za-z0-9])|"
    r"(?:嘱|加用|口服|静滴|静脉|皮下注射|外用|涂|滴眼|灌肠|监测|动态复查|定期复查|完善|方选|方药|同意(?:继续)?使用)|"
    r"(?:拟|需|应)(?:予|予以|给予|行|加用|完善|复查|调整|停用)))"
)
_CONSULT_NON_ACTION_HEAD_RE = re.compile(
    r"^(?:患者|患儿|病史|查体|体检|专科检查|专科查体|肛查|神经系统查体|神志|生命体征|目前|现患者|结合病史|综上|"
    r"膳食调查|近期检查|实验室检查|血常规|血脂|常规心电图|心脏彩超|血管彩超|腹部彩超|胸部螺旋CT|上腹部螺旋CT|颅脑螺旋CT|"
    r"本病人建议使用|故请|特请|请[\u4e00-\u9fff]{1,12}科?会诊|"
    r"我科(?:诊断|考虑|拟诊|印象|辨证)|(?:中医|西医)?诊断\s*[:：]|考虑\s*[:：]|印象\s*[:：]|"
    r"\d{4}[-./]\d{1,2}[-./]\d{1,2}|"
    r"[^，,。；;]{0,20}(?:CT|MRI|DR|彩超|B超|超声|心电图|检验|化验|辅查|辅助检查)(?:示|提示|结果|回报|见|诊断意见))"
)
_CONSULT_EXAM_FINDING_NOISE_RE = re.compile(
    r"(?:诊断意见\s*[:：]|请结合临床|建议随诊复查|mmol/l|mmol/L|μmol/L|umol/L|pg/ml|pg/mL|10~|10TSS|"
    r"左房增大|右房增大|瓣退行性改变|瓣反流|心影增大|壁钙化|退行性改变|骨皮质欠光整|囊肿\?|钙化灶|"
    r"肺气肿|肺大泡|纤维灶|胸膜增厚|含气不良|淋巴结显示|胸椎退变|腰椎退变|腹主动脉及其分支钙化|扫及|胸腔(?:少量|中量|大量)?积液|"
    r"与\d{4}-\d{2}-\d{2}片|请会诊协助诊治|请会诊以协助诊治|故请[^。；;]{1,16}会诊)"
)


def _strip_consult_trailing_noise(text: str) -> str:
    cleaned = clean_text(text)
    if not cleaned:
        return ""
    # 循环剥离末尾签名、本科室笼统“遵嘱执行”/“我科处理”
    prev = None
    while cleaned and cleaned != prev:
        prev = cleaned
        cleaned = _CONSULT_TRAILING_FEEDBACK_RE.sub("", cleaned).strip(" ；;。，,")
    # 剥离尾部的“如有不适,我科随访”、“若...可转我科治疗”、“谢邀”等非执行性结语
    trailing_tail_patterns = (
        r"[，,；;。]\s*如有(?:不适|病情变化|需要|疑问|异常)[^。；;]*?(?:随访|联系|再请|复诊|告知|就诊)\s*$",
        r"[，,；;。]\s*(?:请)?(?:随时)?(?:联系我科|再请我科|我科(?:愿)?随访|我科随诊|不适随诊|谢邀|谢谢邀请)\s*$",
        r"[，,；;。]\s*(?:若|如|如果|必要时|视情况)[^。；;]*?(?:可转我科|转我科|转入我科|转入本科|再请我科|再请会诊|联系我科|我科随访|再评估)[^。；;]*$",
    )
    prev = None
    while cleaned and cleaned != prev:
        prev = cleaned
        for pat in trailing_tail_patterns:
            cleaned = re.sub(pat, "", cleaned).strip(" ；;。，,")
    return cleaned


def _extract_consulting_physician_advice(raw_text: str) -> list[str]:
    """从请会诊执行记录或会诊意见中精准提取会诊医师的具体可执行建议。

    严格剥离：
    1. 前文申请科室的诊断清单（如 1.脓毒症...29.糖尿病足?）、现病史、影像检查复述及请会诊背景；
    2. 会诊医师段落中的患者状态、查体、肛查、影像复述及“我科诊断/我科考虑”等诊断判断；
    3. 末尾“如有不适我科随访”“若...可转我科治疗”“以上会诊意见遵嘱执行”“医生签名”等客套/笼统回应。
    """
    compact = clean_text(raw_text)
    if not compact:
        return []

    # 1. 先切掉本科室反馈和签名，避免锚点误匹配反馈段落
    body = _strip_consult_trailing_noise(compact)
    if not body:
        return []

    # 2. 定位会诊医师发言起点（取最后一个匹配的指示/会诊意见锚点）
    anchor_matches = list(_CONSULT_ANCHOR_RE.finditer(body))
    if anchor_matches:
        speech = body[anchor_matches[-1].end():].strip(" ；;。，,")
    else:
        speech = body
    speech = _strip_consult_trailing_noise(speech)
    if not speech:
        return []

    # 3. 若会诊医师发言内另有显式“建议：/治疗建议：/处理意见：”小节，直接切入该小节
    advice_intro_matches = list(_CONSULT_ADVICE_INTRO_RE.finditer(speech))
    if advice_intro_matches:
        after_intro = speech[advice_intro_matches[-1].end():].strip(" ；;。，,")
        if len(after_intro) >= 4:
            speech = after_intro

    # 4. 按句末标点切句，过滤非建议性查体/辅查/诊断句；同行混合句切到可执行建议起始词
    sentences = [
        seg.strip(" ；;。，,")
        for seg in re.split(r"[。；;]+", speech)
        if seg and seg.strip(" ；;。，,")
    ]
    cue_blocks: list[str] = []
    plain_blocks: list[str] = []
    for sent in sentences:
        sent = _strip_consult_trailing_noise(sent)
        if not sent or _CONSULT_COURTESY_CLAUSE_RE.fullmatch(sent):
            continue

        # 跳过纯检查报告/影像所见/申请背景句（即使含“建议随诊复查/建议增强检查”等影像模板语）
        if _CONSULT_EXAM_FINDING_NOISE_RE.search(sent) and not _CONSULT_ACTION_CUE_RE.search(
            re.sub(r"建议(?:随诊复查|进一步检查|结合临床|增强检查|治疗后复查|随诊)", "", sent)
        ):
            continue

        # 先检查句内是否带显式编号建议（如“1.加用... 2.复查...”）且不是诊断列表
        if re.match(r"^(?:\d+[.、)）]|（\d+）)", sent) and not _CONSULT_NON_ACTION_HEAD_RE.match(
            re.sub(r"^(?:\d+[.、)）]|（\d+）)\s*", "", sent)
        ):
            cue_blocks.append(sent)
            continue

        # 查找句中可执行建议锚点
        cue_match = _CONSULT_ACTION_CUE_RE.search(sent)
        if cue_match:
            prefix = sent[: cue_match.start()]
            if prefix and (_CONSULT_RECAP_PREFIX_RE.search(prefix) or _CONSULT_EXAM_FINDING_NOISE_RE.search(prefix)):
                sent = sent[cue_match.start():].strip(" ；;。，,")
            # 去掉冗余说话者自称“我科可/我科建议”前缀中紧贴“予以/给予”的“我科可”
            sent = re.sub(r"^(?:我科|本科室?)可(?=予以|给予)", "", sent).strip(" ；;。，,")
            sent = _strip_consult_trailing_noise(sent)
            if sent and not _CONSULT_COURTESY_CLAUSE_RE.fullmatch(sent) and not _CONSULT_EXAM_FINDING_NOISE_RE.search(sent):
                cue_blocks.append(sent)
            continue

        # 无显式动作锚点时，若是纯查体/辅查/诊断/影像复述句则直接跳过
        if _CONSULT_NON_ACTION_HEAD_RE.match(sent) or _CONSULT_EXAM_FINDING_NOISE_RE.search(sent):
            continue
        plain_blocks.append(sent)

    action_blocks = cue_blocks if cue_blocks else plain_blocks

    # 5. 对提取出的可执行建议块做编号拆分与去重
    extracted: list[str] = []
    seen: set[str] = set()
    for block in action_blocks:
        parts = _split_numbered_opinions(block)
        for part in parts:
            cleaned_part = re.sub(
                r"^(?:\d+[.、)）]|（\d+）)\s*", "", _strip_consult_trailing_noise(part)
            ).strip(" ；;。，,")
            if len(cleaned_part) < 3:
                continue
            if _CONSULT_COURTESY_CLAUSE_RE.fullmatch(cleaned_part):
                continue
            norm_key = re.sub(r"\s+", "", cleaned_part)
            if norm_key in seen:
                continue
            seen.add(norm_key)
            extracted.append(cleaned_part)

    if extracted:
        return extracted

    # 保底：仍保持已剥离前文诊断与“遵嘱执行”的发言原文（截断至200字），不返回空列表
    fallback = speech[:200].strip(" ；;。，,")
    return [fallback] if len(fallback) >= 3 else []


def extract_consultation_opinions(
    frozen_material: Mapping[str, Any] | None,
    facts: Mapping[str, Any] | None = None,
    evidence: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    opinions: list[dict[str, Any]] = []
    # 1. 优先从受控 facts 提取已分段意见
    if isinstance(facts, Mapping):
        for key in ("consultation_opinions", "opinions", "recommendations", "recommendation_evidence"):
            raw = facts.get(key)
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                for idx, entry in enumerate(raw, start=1):
                    if isinstance(entry, str) and entry.strip():
                        for part in _extract_consulting_physician_advice(entry):
                            opinions.append(
                                {
                                    "index": len(opinions) + 1,
                                    "text": part,
                                    "source_label": "会诊意见",
                                    "record_time": "",
                                    "source_ref": "",
                                }
                            )
                    elif isinstance(entry, Mapping):
                        txt = first_text(
                            entry,
                            "recommendation_text",
                            "opinion_text",
                            "opinion",
                            "text",
                            "content",
                        )
                        if txt:
                            for part in _extract_consulting_physician_advice(txt):
                                opinions.append(
                                    {
                                        "index": int(entry.get("recommendation_index") or (len(opinions) + 1)),
                                        "text": part,
                                        "source_label": first_text(entry, "source_label") or "会诊记录",
                                        "record_time": normalize_timestamp(
                                            first_text(entry, "opinion_time", "record_time")
                                        ),
                                        "source_ref": first_text(entry, "source_ref"),
                                    }
                                )
                if opinions:
                    return opinions

    # 2. 从冻结材料会诊记录拆分逐条意见：若 evidence 已定位具体缺陷会诊文书，优先仅提取命中证据的文书
    all_rows = table_rows(frozen_material, "consultation_record", "consultation_execution_record")
    ev_refs = {
        clean_text(ev.get("source_document_id") or ev.get("source_ref"))
        for ev in evidence
        if isinstance(ev, Mapping) and clean_text(ev.get("source_document_id") or ev.get("source_ref"))
    }
    ev_times = {
        normalize_timestamp(ev.get("record_time"))
        for ev in evidence
        if isinstance(ev, Mapping) and normalize_timestamp(ev.get("record_time"))
    }
    if ev_refs:
        matched_rows = [
            row
            for row in all_rows
            if clean_text(row.get("document_id")) in ev_refs or row_source_ref(row) in ev_refs
        ]
    else:
        matched_rows = []
    if not matched_rows and ev_times:
        matched_rows = [
            row
            for row in all_rows
            if normalize_timestamp(first_text(row, "consultation_time", "record_time")) in ev_times
        ]
    target_rows = matched_rows if matched_rows else all_rows

    seen_texts: set[str] = set()
    for row in target_rows:
        raw_opinion = first_text(row, "consultation_opinion", "consultation_advice", "record_content")
        if not raw_opinion:
            continue
        parts = _extract_consulting_physician_advice(raw_opinion)
        rec_time = normalize_timestamp(first_text(row, "consultation_time", "record_time"))
        sref = row_source_ref(row)
        dept = first_text(row, "consult_dept_name", "consultation_dept", "dept_name")
        label = f"{dept}会诊意见" if dept else "会诊记录"
        for part in parts:
            norm_part = re.sub(r"\s+", "", part)
            key = f"{rec_time}|{norm_part}"
            if key in seen_texts:
                continue
            seen_texts.add(key)
            opinions.append(
                {
                    "index": len(opinions) + 1,
                    "text": part,
                    "source_label": label,
                    "record_time": rec_time,
                    "source_ref": sref,
                }
            )
    if opinions:
        return opinions

    # 3. 回退从已展示 evidence 摘录提取
    for ev in evidence:
        if not isinstance(ev, Mapping):
            continue
        excerpt = first_text(ev, "evidence_excerpt", "excerpt")
        if not excerpt:
            continue
        for part in _extract_consulting_physician_advice(excerpt):
            opinions.append(
                {
                    "index": len(opinions) + 1,
                    "text": part,
                    "source_label": first_text(ev, "source_label") or "会诊记录",
                    "record_time": normalize_timestamp(first_text(ev, "record_time")),
                    "source_ref": first_text(ev, "source_ref"),
                }
            )
    return opinions


def _split_numbered_opinions(text: str) -> list[str]:
    compact = clean_text(text)
    if not compact:
        return []
    # 尝试按编号 1. / 1、 / （1） / ； 拆分逐条意见
    numbered = re.split(r"(?=(?:^|\s|；|。)(?:\d+[.、)）]|（\d+）))", compact)
    cleaned = [
        re.sub(r"^(?:[；。]\s*)?(?:\d+[.、)）]|（\d+）)\s*", "", seg).strip(" ；;。")
        for seg in numbered
        if seg and seg.strip(" ；;。")
    ]
    cleaned = [seg for seg in cleaned if len(seg) >= 2]
    if len(cleaned) > 1:
        return cleaned
    semi = [seg.strip(" ；;。") for seg in re.split(r"[；;]", compact) if len(seg.strip(" ；;。")) >= 3]
    return semi if len(semi) > 1 else [compact]


def extract_course_records(
    frozen_material: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    rows = table_rows(
        frozen_material,
        "first_course_record",
        "daily_course_record",
        "senior_course_record",
    )
    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        records.append(
            {
                "id": first_text(row, "document_id", "id") or f"course_{idx}",
                "source_table": str(row.get("_source_table") or ""),
                "title": first_text(row, "document_title", "record_title", "title")
                or ("首次病程记录" if row.get("_source_table") == "first_course_record" else "病程记录"),
                "record_time": normalize_timestamp(first_text(row, "record_time", "record_datetime")),
                "doctor": first_text(row, "doctor_name", "physician_name", "senior_doctor", "signer"),
                "doctor_title": first_text(row, "doctor_title", "physician_title", "title_level"),
                "content": first_text(row, "record_content", "content", "case_characteristic"),
                "case_characteristic": first_text(row, "case_characteristic"),
                "first_diagnosis": first_text(row, "primary_diagnosis", "first_diagnosis", "preliminary_diagnosis"),
                "differential_diagnosis": first_text(row, "differential_diagnosis"),
                "source_ref": row_source_ref(row),
            }
        )
    records.sort(key=lambda item: item["record_time"] or "9999")
    return records


def extract_surgery_records(
    frozen_material: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    rows = table_rows(frozen_material, "surgery_record", "operation_record", "surgery_master")
    items: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        items.append(
            {
                "id": first_text(row, "surgery_id", "document_id", "id") or f"surg_{idx}",
                "surgery_name": first_text(row, "surgery_name", "operation_name", "planned_surgery_name"),
                "preop_diagnosis": first_text(row, "preop_diagnosis", "preoperative_diagnosis"),
                "postop_diagnosis": first_text(row, "postop_diagnosis", "postoperative_diagnosis"),
                "begin_time": normalize_timestamp(
                    first_text(row, "surgery_begin_time", "surgery_begin_datetime", "start_time")
                ),
                "end_time": normalize_timestamp(
                    first_text(row, "surgery_end_time", "surgery_end_datetime", "end_time")
                ),
                "operator": first_text(row, "operator_name", "surgeon_name", "chief_surgeon"),
                "process": first_text(row, "surgery_process", "intraop_findings", "record_content"),
                "source_label": "手术记录",
                "source_ref": row_source_ref(row),
            }
        )
    return items


def extract_transfer_facts(
    frozen_material: Mapping[str, Any] | None,
) -> dict[str, Any]:
    orders = table_rows(frozen_material, "inpat_nondrug_order", "transfer_order")
    transfer_orders = [
        row
        for row in orders
        if row.get("_source_table") == "transfer_order"
        or any(kw in first_text(row, "order_name", "order_content") for kw in ("转科", "转入", "转出"))
    ]
    out_records = table_rows(frozen_material, "transfer_out_record")
    in_records = table_rows(frozen_material, "transfer_in_record")
    exec_records = table_rows(frozen_material, "transfer_execution", "dept_transfer_record")
    has_actual_proof = bool(out_records or in_records or exec_records)
    return {
        "orders": transfer_orders,
        "out_records": out_records,
        "in_records": in_records,
        "exec_records": exec_records,
        "has_actual_proof": has_actual_proof,
    }


def extract_invasive_procedure_facts(
    frozen_material: Mapping[str, Any] | None,
) -> dict[str, Any]:
    exec_rows = table_rows(
        frozen_material,
        "invasive_procedure_record",
        "procedure_record",
        "procedure_execution",
        "operation_execution",
    )
    order_rows = [
        row
        for row in table_rows(frozen_material, "inpat_nondrug_order", "procedure_order")
        if row.get("_source_table") == "procedure_order"
        or any(
            kw in first_text(row, "order_name", "order_content")
            for kw in ("穿刺", "置管", "活检", "镜", "引流", "插管", "造影", "有创", "操作")
        )
    ]
    # 某些实现会在 order 行上带明确的 execution_time / executor_name 表示已执行
    executed_orders = [
        row
        for row in order_rows
        if first_text(row, "execution_time", "executed_datetime", "performed_time")
        and str(row.get("execution_status") or row.get("order_status") or "").strip().lower()
        not in {"cancelled", "作废", "撤销", "未执行"}
    ]
    return {
        "execution_records": exec_rows + executed_orders,
        "orders": order_rows,
        "has_execution_proof": bool(exec_rows or executed_orders),
    }


def extract_chemotherapy_facts(
    frozen_material: Mapping[str, Any] | None,
) -> dict[str, Any]:
    drug_orders = table_rows(frozen_material, "inpat_drug_order", "chemotherapy_order")
    chemo_orders = [
        row
        for row in drug_orders
        if row.get("_source_table") == "chemotherapy_order"
        or row.get("is_chemotherapy") is True
        or any(
            kw in first_text(row, "order_name", "generic_name", "drug_category", "order_content")
            for kw in ("化疗", "铂", "紫杉", "氟尿嘧啶", "环磷酰胺", "多柔比星", "表柔比星", "吉西他滨", "培美曲塞", "伊立替康", "依托泊苷", "替吉奥", "卡培他滨")
        )
    ]
    exec_rows = table_rows(frozen_material, "drug_execution_record", "chemotherapy_execution", "order_execution")
    courses = [
        row
        for row in extract_course_records(frozen_material)
        if any(kw in row.get("content", "") for kw in ("化疗", "方案", "周期", "静脉滴注", "铂", "紫杉", "卡培他滨"))
    ]
    return {
        "orders": chemo_orders,
        "executions": exec_rows,
        "courses": courses,
        "has_execution_proof": bool(exec_rows),
    }


def extract_antimicrobial_facts(
    frozen_material: Mapping[str, Any] | None,
) -> dict[str, Any]:
    drug_orders = table_rows(frozen_material, "inpat_drug_order", "antimicrobial_order")
    abx_orders = [
        row
        for row in drug_orders
        if row.get("_source_table") == "antimicrobial_order"
        or row.get("is_antimicrobial") is True
        or any(
            kw in first_text(row, "order_name", "generic_name", "drug_category")
            for kw in ("头孢", "青霉素", "左氧氟沙星", "莫西沙星", "美罗培南", "亚胺培南", "哌拉西林", "万古霉素", "阿奇霉素", "甲硝唑", "奥硝唑", "抗菌", "抗生素")
        )
    ]
    vitals = table_rows(frozen_material, "vital_signs", "nursing_vital_signs", "temperature_record")
    labs = table_rows(frozen_material, "labtest_item_report")
    infection_labs = [
        row
        for row in labs
        if any(
            kw in first_text(row, "item_name", "test_name")
            for kw in ("白细胞", "WBC", "中性粒", "CRP", "C反应蛋白", "降钙素原", "PCT")
        )
    ]
    return {
        "orders": abx_orders,
        "vitals": vitals,
        "infection_labs": infection_labs,
    }


def extract_critical_value_facts(
    frozen_material: Mapping[str, Any] | None,
) -> dict[str, Any]:
    reports = table_rows(frozen_material, "critical_value_record", "critical_value_report", "labtest_item_report")
    critical_items = [
        row
        for row in reports
        if row.get("_source_table") in {"critical_value_record", "critical_value_report"}
        or str(row.get("critical_flag") or row.get("abnormal_flag") or "").strip().upper() in {"PL", "PH"}
    ]
    dispositions = table_rows(frozen_material, "critical_value_disposition", "order_execution")
    return {
        "reports": critical_items,
        "dispositions": dispositions,
    }

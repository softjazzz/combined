"""冻结覆盖合同：由受控供给与取材事实共同证明单病例来源覆盖范围。"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import re
from typing import Any
from zoneinfo import ZoneInfo

from . import case_material_snapshot as material

COVERAGE_CONTRACT_VERSION = "coverage-contract-v1"
DEFAULT_TIMEZONE = "Asia/Shanghai"
DATE_COVERAGE_SEMANTICS = "inclusive_whole_local_day"

READ_OUTCOME_VERIFIED = "verified"
READ_OUTCOME_TABLE_MISSING = "table_missing"
READ_OUTCOME_COLUMNS_MISSING = "columns_missing"
READ_OUTCOME_QUERY_ERROR = "query_error"
READ_OUTCOME_TRUNCATED = "truncated"

VIRTUAL_SOURCE_KEYS = frozenset({"evaluation_context.horizon"})

# 仅锁定本阶段两个试点（LX0609-06-01-03 与 LX0609-06-04-01）的来源及投影业务时间语义契约；
# 不扩展到 52 条规则；未纳入本最小契约的来源及增量更新时间列（如 last_modified_datetime / update_time）一律拒签。
PILOT_SOURCE_BUSINESS_TIME_FIELDS: dict[str, frozenset[str]] = {
    "inpat_nondrug_order": frozenset({"prescribed_datetime", "order_time", "start_time"}),
    "exam_master": frozenset({"exam_time", "exam_datetime"}),
    "exam_item_report": frozenset({"report_time", "report_datetime"}),
    "labtest_master": frozenset({"report_datetime", "request_datetime"}),
    "labtest_item_report": frozenset({"report_datetime", "report_time"}),
    "crisis_value_record": frozenset(
        {"record_time", "record_datetime", "submit_time", "submit_datetime", "disposition_time", "disposition_datetime"}
    ),
    "daily_course_record": frozenset({"record_time", "record_datetime", "submit_time", "submit_datetime"}),
    "senior_course_record": frozenset({"record_time", "record_datetime", "submit_time", "submit_datetime"}),
}

FIELD_TIME_AXIS: dict[str, str] = {
    "prescribed_datetime": "order_time",
    "order_time": "order_time",
    "start_time": "order_time",
    "exam_time": "execution_time",
    "exam_datetime": "execution_time",
    "report_time": "report_time",
    "report_datetime": "report_time",
    "request_datetime": "request_time",
    "record_time": "document_record_time",
    "record_datetime": "document_record_time",
    "submit_time": "document_submit_time",
    "submit_datetime": "document_submit_time",
    "disposition_time": "disposition_time",
    "disposition_datetime": "disposition_time",
}
KNOWN_TIME_AXES = frozenset(FIELD_TIME_AXIS.values())

_ADMISSION_ANCHOR_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("inpat_registration", ("admission_datetime", "admission_time", "admission_date", "in_hospital_date")),
    ("admission_record", ("admission_datetime", "admission_time", "admission_date")),
    ("discharge_record", ("admission_datetime", "admission_date")),
)
_DISCHARGE_ANCHOR_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("inpat_registration", ("discharge_datetime", "discharge_time", "discharge_date", "out_hospital_date")),
    ("discharge_record", ("discharge_datetime", "discharge_time", "discharge_date")),
)

_PURE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class TableCoverageCredential:
    """单院区单来源的冻结覆盖凭据；不得由客户参数或环境变量伪造。"""

    institute_id: str
    source_key: str
    business_time_field: str
    effective_start: date | datetime
    effective_end: date | datetime
    watermark: date | datetime
    receipt_ref: str
    timezone: str = DEFAULT_TIMEZONE
    contract_version: str = COVERAGE_CONTRACT_VERSION
    gaps: tuple[tuple[date | datetime, date | datetime], ...] = ()
    healthy: bool = True
    verified_on: date | None = None
    # 仅允许表存在性与主键等基础列，禁止放入样本采集时间、检验编号等规则字段。
    required_base_columns: tuple[str, ...] = ()
    # 默认空：记录/提交时间不自动等价于临床处置发生时间，必须由签发方显式声明映射才允许跨轴使用。
    attested_time_axes: tuple[str, ...] = ()


CoverageCredentialProvider = Callable[[tuple[str, str, str], str], TableCoverageCredential | None]

_coverage_provider: ContextVar[CoverageCredentialProvider | None] = ContextVar(
    "frozen_coverage_credential_provider",
    default=None,
)


def current_coverage_provider() -> CoverageCredentialProvider | None:
    """返回当前受控覆盖凭据供给器；生产默认始终为 None（全 unknown）。"""
    return _coverage_provider.get()


@contextmanager
def controlled_coverage_provider(
    provider: CoverageCredentialProvider | Mapping[str, TableCoverageCredential] | None,
):
    """仅在受控测试或离线合成验证入口注入凭据供给器，绝不读取环境变量或请求开关。"""
    if provider is None:
        callable_provider: CoverageCredentialProvider | None = None
    elif isinstance(provider, Mapping):
        normalized = {str(key).strip().lower(): value for key, value in provider.items()}

        def _lookup(_identity: tuple[str, str, str], source_key: str) -> TableCoverageCredential | None:
            key = str(source_key or "").strip().lower()
            if key in normalized:
                return normalized[key]
            if "." in key:
                return normalized.get(key.split(".")[0])
            return None

        callable_provider = _lookup
    elif callable(provider):
        callable_provider = provider
    else:
        raise TypeError("coverage provider must be callable, mapping, or None")

    token = _coverage_provider.set(callable_provider)
    try:
        yield
    finally:
        _coverage_provider.reset(token)


def _format_bound(value: date | datetime) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("coverage time bound must be date or datetime")


def credential_to_frozen_dict(credential: TableCoverageCredential) -> dict[str, Any]:
    """将冻结凭据转换为确定性的 JSON 安全字典，确保完整进入快照哈希。"""
    field_name = str(credential.business_time_field or "").strip()
    intrinsic_axis = FIELD_TIME_AXIS.get(field_name)
    return {
        "institute_id": credential.institute_id,
        "source_key": credential.source_key.strip().lower(),
        "business_time_field": credential.business_time_field,
        "time_axis": intrinsic_axis,
        "attested_time_axes": list(credential.attested_time_axes),
        "timezone": credential.timezone,
        "effective_start": _format_bound(credential.effective_start),
        "effective_end": _format_bound(credential.effective_end),
        "watermark": _format_bound(credential.watermark),
        "receipt_ref": credential.receipt_ref,
        "contract_version": credential.contract_version,
        "date_coverage_semantics": DATE_COVERAGE_SEMANTICS,
        "gaps": [[_format_bound(start), _format_bound(end)] for start, end in credential.gaps],
        "healthy": bool(credential.healthy),
        "verified_on": credential.verified_on.isoformat() if credential.verified_on is not None else None,
        "required_base_columns": list(credential.required_base_columns),
    }


def _localize_bound(value: date | datetime, tz: ZoneInfo, *, is_end: bool) -> datetime | None:
    """将 date 或 datetime 按目标时区标准化；纯 date 按整自然日语义展开。"""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(tz)
        return value.replace(tzinfo=tz)
    if isinstance(value, date):
        boundary = time(23, 59, 59, 999999) if is_end else time.min
        return datetime.combine(value, boundary, tzinfo=tz)
    return None


def _parse_clinical_instant(
    raw_value: Any,
    tz: ZoneInfo,
    *,
    is_end: bool,
) -> tuple[datetime, bool] | None:
    """解析临床时间锚点；返回 (目标时区 aware datetime, 是否包含精确时刻)。"""
    if raw_value is None or raw_value == "":
        return None
    if isinstance(raw_value, datetime):
        localized = raw_value.astimezone(tz) if raw_value.tzinfo is not None else raw_value.replace(tzinfo=tz)
        return localized, True
    if isinstance(raw_value, date):
        boundary = time(23, 59, 59, 999999) if is_end else time.min
        return datetime.combine(raw_value, boundary, tzinfo=tz), False
    if isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            return None
        if _PURE_DATE_RE.match(text):
            try:
                parsed_date = date.fromisoformat(text)
            except ValueError:
                return None
            boundary = time(23, 59, 59, 999999) if is_end else time.min
            return datetime.combine(parsed_date, boundary, tzinfo=tz), False
        try:
            parsed_dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        localized = parsed_dt.astimezone(tz) if parsed_dt.tzinfo is not None else parsed_dt.replace(tzinfo=tz)
        return localized, True
    return None


def _reconcile_anchors(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    candidates: tuple[tuple[str, tuple[str, ...]], ...],
    tz: ZoneInfo,
    *,
    is_end: bool,
) -> tuple[datetime | None, bool, str | None, str | None]:
    """收集并核对同一临床锚点的多源记录；冲突时立即返回 clinical_anchor_conflict。"""
    collected: list[tuple[datetime, bool, str]] = []
    for table_name, fields in candidates:
        rows = tables.get(table_name) or ()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            for field_name in fields:
                parsed = _parse_clinical_instant(row.get(field_name), tz, is_end=is_end)
                if parsed is not None:
                    dt_val, has_time = parsed
                    collected.append((dt_val, has_time, f"{table_name}.{field_name}"))
    if not collected:
        return None, False, None, None

    first_dt, first_has_time, first_src = collected[0]
    chosen_dt, chosen_has_time, chosen_src = first_dt, first_has_time, first_src
    for dt_val, has_time, src_label in collected[1:]:
        if dt_val.date() != chosen_dt.date():
            return None, False, None, "clinical_anchor_conflict"
        if chosen_has_time and has_time and dt_val != chosen_dt:
            return None, False, None, "clinical_anchor_conflict"
        if has_time and not chosen_has_time:
            chosen_dt, chosen_has_time, chosen_src = dt_val, True, src_label

    return chosen_dt, chosen_has_time, chosen_src, None


def extract_case_business_window(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    timezone_name: str = DEFAULT_TIMEZONE,
    evaluation_as_of: date | datetime | str | None = None,
) -> tuple[dict[str, str] | None, str | None]:
    """仅依据权威入院/出院锚点或显式 evaluation_as_of 计算住院时间窗；绝不用已读行倒推。"""
    try:
        tz = ZoneInfo(timezone_name)
    except Exception:
        return None, "invalid_timezone"

    start_dt, start_has_time, start_src, start_err = _reconcile_anchors(
        tables, _ADMISSION_ANCHOR_CANDIDATES, tz, is_end=False
    )
    if start_err is not None:
        return None, start_err

    end_dt, end_has_time, end_src, end_err = _reconcile_anchors(
        tables, _DISCHARGE_ANCHOR_CANDIDATES, tz, is_end=True
    )
    if end_err is not None:
        return None, end_err

    if end_dt is None and evaluation_as_of is not None:
        parsed_as_of = _parse_clinical_instant(evaluation_as_of, tz, is_end=True)
        if parsed_as_of is not None:
            end_dt, end_has_time = parsed_as_of
            end_src = "evaluation_as_of"

    if start_dt is None or end_dt is None:
        return None, "visit_window_unproven"
    if end_dt < start_dt:
        return None, "visit_window_invalid"

    return (
        {
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "start_precision": "datetime" if start_has_time else "date",
            "end_precision": "datetime" if end_has_time else "date",
            "timezone": timezone_name,
            "date_coverage_semantics": DATE_COVERAGE_SEMANTICS,
            "source": f"{start_src}..{end_src}",
        },
        None,
    )


def _evaluate_credential(
    *,
    identity: tuple[str, str, str],
    source_key: str,
    columns: Sequence[str],
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    credential: TableCoverageCredential | None,
    evaluation_as_of: date | datetime | str | None,
) -> tuple[str, str, dict[str, str] | None]:
    if credential is None:
        return READ_OUTCOME_VERIFIED, "unissued", None
    if not isinstance(credential, TableCoverageCredential):
        return READ_OUTCOME_VERIFIED, "invalid_credential", None
    if credential.contract_version != COVERAGE_CONTRACT_VERSION:
        return READ_OUTCOME_VERIFIED, "unsupported_contract_version", None
    if credential.institute_id != identity[0]:
        return READ_OUTCOME_VERIFIED, "institute_mismatch", None
    if credential.source_key.strip().lower() != source_key.strip().lower():
        return READ_OUTCOME_VERIFIED, "source_mismatch", None
    if not credential.healthy:
        return READ_OUTCOME_VERIFIED, "credential_unhealthy", None

    business_time_field = str(credential.business_time_field or "").strip()
    if not business_time_field or not str(credential.receipt_ref or "").strip():
        return READ_OUTCOME_VERIFIED, "invalid_credential", None

    base_source = source_key.strip().lower().split(".")[0]
    allowed_fields = PILOT_SOURCE_BUSINESS_TIME_FIELDS.get(base_source)
    if allowed_fields is None:
        return READ_OUTCOME_VERIFIED, "business_time_semantic_unproven", None
    if business_time_field not in allowed_fields:
        return READ_OUTCOME_VERIFIED, "business_time_field_mismatch", None
    if business_time_field not in set(columns):
        return READ_OUTCOME_VERIFIED, "business_time_column_missing", None
    if any(axis not in KNOWN_TIME_AXES for axis in credential.attested_time_axes):
        return READ_OUTCOME_VERIFIED, "invalid_time_axis", None

    try:
        tz = ZoneInfo(credential.timezone)
    except Exception:
        return READ_OUTCOME_VERIFIED, "invalid_timezone", None

    eff_start_dt = _localize_bound(credential.effective_start, tz, is_end=False)
    eff_end_dt = _localize_bound(credential.effective_end, tz, is_end=True)
    if eff_start_dt is None or eff_end_dt is None or eff_start_dt > eff_end_dt:
        return READ_OUTCOME_VERIFIED, "invalid_effective_window", None

    if credential.required_base_columns and not set(credential.required_base_columns).issubset(set(columns)):
        return READ_OUTCOME_COLUMNS_MISSING, "columns_missing", None

    visit_window, window_error = extract_case_business_window(
        tables,
        timezone_name=credential.timezone,
        evaluation_as_of=evaluation_as_of,
    )
    if window_error is not None or visit_window is None:
        return READ_OUTCOME_VERIFIED, window_error or "visit_window_unproven", None

    visit_start_dt = datetime.fromisoformat(visit_window["start"])
    visit_end_dt = datetime.fromisoformat(visit_window["end"])
    if visit_start_dt < eff_start_dt or visit_end_dt > eff_end_dt:
        return READ_OUTCOME_VERIFIED, "outside_effective_window", visit_window

    watermark_dt = _localize_bound(credential.watermark, tz, is_end=True)
    if watermark_dt is None or watermark_dt < visit_end_dt:
        return READ_OUTCOME_VERIFIED, "watermark_insufficient", visit_window

    for gap_start, gap_end in credential.gaps:
        g_start_dt = _localize_bound(gap_start, tz, is_end=False)
        g_end_dt = _localize_bound(gap_end, tz, is_end=True)
        if g_start_dt is None or g_end_dt is None or g_start_dt > g_end_dt:
            return READ_OUTCOME_VERIFIED, "invalid_gap_range", visit_window
        if g_start_dt <= visit_end_dt and g_end_dt >= visit_start_dt:
            return READ_OUTCOME_VERIFIED, "date_gap", visit_window

    return READ_OUTCOME_VERIFIED, "verified", visit_window


def evaluate_source_coverage(
    *,
    identity: tuple[str, str, str],
    source_key: str,
    columns: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    base_scope: Mapping[str, Any],
    read_status: str,
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    credential: TableCoverageCredential | None,
    evaluation_as_of: date | datetime | str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """融合实际读取结果与受控凭据，输出单个来源的冻结范围描述及合同明细。"""
    scope = dict(base_scope)
    normalized_source = str(source_key or "").strip().lower()
    visit_window: dict[str, str] | None = None

    if read_status == READ_OUTCOME_TABLE_MISSING or not columns:
        read_outcome = READ_OUTCOME_TABLE_MISSING
        coverage_reason = "table_missing"
        scope["status"] = "table_missing"
        scope["coverage"] = "unknown"
        scope["can_judge_clinical_absence"] = False
    elif read_status == READ_OUTCOME_COLUMNS_MISSING:
        read_outcome = READ_OUTCOME_COLUMNS_MISSING
        coverage_reason = "columns_missing"
        scope["status"] = "columns_missing"
        scope["coverage"] = "unknown"
        scope["can_judge_clinical_absence"] = False
    elif read_status == READ_OUTCOME_QUERY_ERROR:
        read_outcome = READ_OUTCOME_QUERY_ERROR
        coverage_reason = "query_error"
        scope["coverage"] = "unknown"
        scope["can_judge_clinical_absence"] = False
    elif read_status == READ_OUTCOME_TRUNCATED:
        read_outcome = READ_OUTCOME_TRUNCATED
        coverage_reason = "truncated"
        scope["coverage"] = "unknown"
        scope["can_judge_clinical_absence"] = False
    else:
        read_outcome, coverage_reason, visit_window = _evaluate_credential(
            identity=identity,
            source_key=normalized_source,
            columns=columns,
            tables=tables,
            credential=credential,
            evaluation_as_of=evaluation_as_of,
        )
        if coverage_reason == "verified":
            scope["coverage"] = "complete"
            scope["can_judge_clinical_absence"] = True
            scope["publication"] = "coverage_contract_verified"
            if scope.get("status") == "empty_unconfirmed":
                scope["status"] = "empty"
        elif read_outcome == READ_OUTCOME_COLUMNS_MISSING:
            scope["status"] = "columns_missing"
            scope["coverage"] = "unknown"
            scope["can_judge_clinical_absence"] = False
        else:
            scope["coverage"] = "unknown"
            scope["can_judge_clinical_absence"] = False
            if scope.get("status") == "empty":
                scope["status"] = "empty_unconfirmed"

    scope["read_outcome"] = read_outcome
    scope["coverage_reason"] = coverage_reason
    scope["coverage_contract_version"] = COVERAGE_CONTRACT_VERSION
    frozen_credential = (
        credential_to_frozen_dict(credential)
        if isinstance(credential, TableCoverageCredential)
        else None
    )
    if frozen_credential is not None:
        scope["coverage_credential"] = frozen_credential
        if frozen_credential.get("time_axis") is not None:
            scope["time_axis"] = frozen_credential["time_axis"]
            scope["covered_time_axes"] = sorted(
                {
                    frozen_credential["time_axis"],
                    *(axis for axis in frozen_credential.get("attested_time_axes") or () if axis in KNOWN_TIME_AXES),
                }
            )
    if visit_window is not None:
        scope["visit_window"] = visit_window

    contract_entry = {
        "source_key": normalized_source,
        "read_outcome": read_outcome,
        "status": scope.get("status"),
        "coverage": scope["coverage"],
        "can_judge_clinical_absence": scope["can_judge_clinical_absence"],
        "coverage_reason": coverage_reason,
        "row_count": len(rows),
        **({"covered_time_axes": scope["covered_time_axes"]} if "covered_time_axes" in scope else {}),
        **({"visit_window": visit_window} if visit_window is not None else {}),
        **({"credential": frozen_credential} if frozen_credential is not None else {}),
    }
    return scope, contract_entry


def describe_event_window_block(
    scope: Mapping[str, Any] | None,
    *,
    window_start: datetime,
    window_end: datetime,
    required_time_axis: str | None = None,
    default_timezone: str = DEFAULT_TIMEZONE,
) -> dict[str, Any]:
    """返回事件窗覆盖核验的结构化诊断信息（含所需窗口、实际覆盖上限与具体阻断原因）。"""
    try:
        fallback_tz = ZoneInfo(default_timezone)
    except Exception:
        fallback_tz = ZoneInfo(DEFAULT_TIMEZONE)

    req_start_fallback = window_start.replace(tzinfo=fallback_tz) if window_start.tzinfo is None else window_start
    req_end_fallback = window_end.replace(tzinfo=fallback_tz) if window_end.tzinfo is None else window_end
    default_window = {
        "start": req_start_fallback.isoformat(),
        "end": req_end_fallback.isoformat(),
    }

    if scope is None:
        state = material.context()
        if isinstance(state, Mapping) and state.get("automatic_material") is not None:
            return {
                "covered": False,
                "reason": "scope_entry_missing",
                "required_window": default_window,
                "covered_until": None,
            }
        return {
            "covered": True,
            "reason": "legacy_unscoped",
            "required_window": default_window,
            "covered_until": None,
        }

    cred = scope.get("coverage_credential") if isinstance(scope.get("coverage_credential"), Mapping) else None
    covered_until: str | None = None
    cred_tz = fallback_tz
    if isinstance(cred, Mapping):
        try:
            cred_tz = ZoneInfo(str(cred.get("timezone") or default_timezone))
        except Exception:
            return {
                "covered": False,
                "reason": "invalid_timezone",
                "required_window": default_window,
                "covered_until": None,
            }
        eff_end_parsed = _parse_clinical_instant(cred.get("effective_end"), cred_tz, is_end=True)
        wm_parsed = _parse_clinical_instant(cred.get("watermark"), cred_tz, is_end=True)
        candidates = [item[0] for item in (eff_end_parsed, wm_parsed) if item is not None]
        if candidates:
            covered_until = min(candidates).isoformat()

    w_start = req_start_fallback.astimezone(cred_tz)
    w_end = req_end_fallback.astimezone(cred_tz)
    localized_window = {"start": w_start.isoformat(), "end": w_end.isoformat()}

    if scope.get("can_judge_clinical_absence") is not True:
        return {
            "covered": False,
            "reason": str(scope.get("coverage_reason") or "coverage_unproven"),
            "required_window": localized_window,
            "covered_until": covered_until,
        }
    if not scope.get("coverage_contract_version"):
        return {
            "covered": True,
            "reason": "pre_contract_scope",
            "required_window": localized_window,
            "covered_until": covered_until,
        }
    if not isinstance(cred, Mapping):
        return {
            "covered": False,
            "reason": "credential_missing",
            "required_window": localized_window,
            "covered_until": covered_until,
        }

    if required_time_axis is not None:
        covered_axes = scope.get("covered_time_axes")
        if covered_axes is None and cred.get("time_axis"):
            covered_axes = [cred["time_axis"], *(cred.get("attested_time_axes") or ())]
        if not isinstance(covered_axes, Sequence) or isinstance(covered_axes, (str, bytes)) or required_time_axis not in covered_axes:
            return {
                "covered": False,
                "reason": "time_axis_unmapped",
                "required_window": localized_window,
                "covered_until": covered_until,
            }

    if w_end < w_start:
        return {
            "covered": False,
            "reason": "invalid_event_window",
            "required_window": localized_window,
            "covered_until": covered_until,
        }

    eff_start_parsed = _parse_clinical_instant(cred.get("effective_start"), cred_tz, is_end=False)
    eff_end_parsed = _parse_clinical_instant(cred.get("effective_end"), cred_tz, is_end=True)
    watermark_parsed = _parse_clinical_instant(cred.get("watermark"), cred_tz, is_end=True)
    if eff_start_parsed is None or eff_end_parsed is None or watermark_parsed is None:
        return {
            "covered": False,
            "reason": "invalid_credential",
            "required_window": localized_window,
            "covered_until": covered_until,
        }

    if w_start < eff_start_parsed[0] or w_end > eff_end_parsed[0]:
        return {
            "covered": False,
            "reason": "event_window_outside_effective_window",
            "required_window": localized_window,
            "covered_until": covered_until,
        }
    if watermark_parsed[0] < w_end:
        return {
            "covered": False,
            "reason": "event_window_watermark_insufficient",
            "required_window": localized_window,
            "covered_until": covered_until,
        }

    for gap in cred.get("gaps") or ():
        if not isinstance(gap, (list, tuple)) or len(gap) != 2:
            return {
                "covered": False,
                "reason": "invalid_gap_range",
                "required_window": localized_window,
                "covered_until": covered_until,
            }
        g_start = _parse_clinical_instant(gap[0], cred_tz, is_end=False)
        g_end = _parse_clinical_instant(gap[1], cred_tz, is_end=True)
        if g_start is None or g_end is None or g_start[0] > g_end[0]:
            return {
                "covered": False,
                "reason": "invalid_gap_range",
                "required_window": localized_window,
                "covered_until": covered_until,
            }
        if g_start[0] <= w_end and g_end[0] >= w_start:
            return {
                "covered": False,
                "reason": "event_window_date_gap",
                "required_window": localized_window,
                "covered_until": covered_until,
            }

    return {
        "covered": True,
        "reason": "verified",
        "required_window": localized_window,
        "covered_until": covered_until,
    }


def scope_covers_event_window(
    scope: Mapping[str, Any] | None,
    *,
    window_start: datetime,
    window_end: datetime,
    required_time_axis: str | None = None,
    default_timezone: str = DEFAULT_TIMEZONE,
) -> tuple[bool, str]:
    """在规则消费侧按事件实际需要的窗口、时间轴映射、水位和缺口核验冻结覆盖凭据。"""
    info = describe_event_window_block(
        scope,
        window_start=window_start,
        window_end=window_end,
        required_time_axis=required_time_axis,
        default_timezone=default_timezone,
    )
    return bool(info["covered"]), str(info["reason"])


def validate_frozen_coverage_contract(snapshot_state: Mapping[str, Any]) -> None:
    """校验带新版覆盖合同的快照一致性；无合同字段的历史快照保持原样回放。"""
    automatic = snapshot_state.get("automatic_material")
    if not isinstance(automatic, Mapping) or "coverage_contract" not in automatic:
        return
    contract = automatic.get("coverage_contract")
    sources = automatic.get("sources")
    if (
        not isinstance(contract, Mapping)
        or contract.get("version") != COVERAGE_CONTRACT_VERSION
        or not isinstance(contract.get("sources"), Mapping)
        or not isinstance(sources, Mapping)
    ):
        raise material.MaterialSnapshotError("material_coverage_contract_corrupt")

    tables = snapshot_state.get("tables")
    expected_tables = (
        {
            str(key).strip().lower()
            for key in tables
            if "." not in str(key) and str(key).strip().lower() not in VIRTUAL_SOURCE_KEYS
        }
        if isinstance(tables, Mapping)
        else set()
    )
    contract_sources = contract["sources"]
    if not expected_tables.issubset(sources.keys()) or not expected_tables.issubset(contract_sources.keys()):
        raise material.MaterialSnapshotError("material_coverage_contract_corrupt")

    for source_key, entry in sources.items():
        if (
            not isinstance(entry, Mapping)
            or not isinstance(entry.get("can_judge_clinical_absence"), bool)
            or not isinstance(entry.get("coverage"), str)
            or not isinstance(entry.get("coverage_reason"), str)
            or not isinstance(entry.get("read_outcome"), str)
        ):
            raise material.MaterialSnapshotError("material_coverage_contract_corrupt")
        contract_entry = contract_sources.get(source_key)
        if (
            not isinstance(contract_entry, Mapping)
            or contract_entry.get("can_judge_clinical_absence") is not entry.get("can_judge_clinical_absence")
            or contract_entry.get("coverage_reason") != entry.get("coverage_reason")
        ):
            raise material.MaterialSnapshotError("material_coverage_contract_corrupt")

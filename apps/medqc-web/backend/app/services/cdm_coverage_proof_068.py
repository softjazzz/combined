"""LX0609-08-02-02（068）CDM 材料完整性证明消费与独立安全核验模块。

严格遵循跨 Agent 固定协议 ``cdm-coverage-068-v2``（R2 升级）：
- 仅面向规则 ``LX0609-08-02-02``（不修改其他 51 条规则的来源覆盖与时间语义）；
- 原 ``cdm-coverage-068-v1`` 仅允许历史快照兼容读取，严禁用于新的负向缺陷判断；
- 仅在业务取材同一 ``REPEATABLE READ`` + ``SET TRANSACTION READ ONLY`` 事务中读取
  只读视图 ``sync_delivery.coverage_068_current``（禁止读历史表、禁止读 ingest/control 库）；
- 强制核验 ``web.senior_course_record.rows`` 独立权威查房事件时间（``event_time``、
  ``event_source``、``event_semantic``、``submit_datetime`` 对账、``time_status=="verified"``、
  ``event_sha256`` 重算及严格落窗），禁止以 ``submit_time`` / ``submit_datetime`` 替代查房事件时间；
- 独立重算证明摘要、集合摘要与同事务 PostgreSQL ``to_jsonb(t)`` 整行摘要，并与实时
  ``sync_delivery`` 合同、回执、权威出院时间窗口交叉核验；
- 生产环境强制禁行，仅允许 ``environment == "isolated"``；
- 冻结结构绝不包含任何病历正文，旧快照缺失本证明或仍为 v1 时保持保守行为。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date as date_type, datetime, timedelta
import os
import re
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text

from .cdm_publication_evidence import KEYS as PUBLICATION_KEYS, target_hash

PROTOCOL_068_V1 = "cdm-coverage-068-v1"
PROTOCOL_068_V2 = "cdm-coverage-068-v2"
PROTOCOL_068 = PROTOCOL_068_V2
RULE_ID_068 = "LX0609-08-02-02"
ENVIRONMENT_ISOLATED = "isolated"
QUERY_SEMANTIC_V1 = "case-business-window-v1"
WEB_PROJECTION_V1 = "discharge-time-v1"
CLINICAL_CONTRACT_V1 = "closed-case-v1"
SENIOR_EVENT_SOURCE_V2 = "isolated.closed_source.events"
SENIOR_EVENT_SEMANTIC_V2 = "senior_round"
SENIOR_TIME_STATUS_VERIFIED = "verified"
HOSPITAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
EMPTY_LIST_SHA256 = target_hash([])

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SENIOR_EVENT_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
_VIEW_SCHEMA = "sync_delivery"
_VIEW_NAME = "coverage_068_current"
_VIEW_REQUIRED_COLUMNS = (
    "institute_id",
    "patient_id",
    "visit_id",
    "proof_id",
    "proof_sha256",
    "payload",
)
_PAYLOAD_REQUIRED_KEYS = frozenset({
    "protocol",
    "rule_id",
    "environment",
    "proof_id",
    "run_id",
    "window_start",
    "window_end",
    "discharge_at",
    "generated_at",
    "as_of",
    "expires_at",
    "input_sha256",
    "identity",
    "status",
    "eligible",
    "reasons",
    "sources",
})
_IDENTITY_KEYS = frozenset({"institute_id", "patient_id", "visit_id"})
_ALLOWED_STATUSES = frozenset({"complete", "partial", "unknown", "invalidated"})
_SOURCE_REQUIRED_KEYS = frozenset({
    "keys_sha256",
    "published_sha256",
    "returned",
    "raw",
    "published",
    "excluded",
    "reasons",
    "query",
    "versions",
    "unresolved",
    "rows",
})
_QUERY_REQUIRED_KEYS = frozenset({
    "parameter",
    "start",
    "end",
    "semantic",
    "observation",
    "ended",
    "page_complete",
    "final",
})
_UNRESOLVED_KEYS = frozenset({
    "review",
    "held",
    "ambiguous_revision",
    "pending",
    "failed",
    "conflict",
    "deleted",
})
_ROW_REQUIRED_KEYS = frozenset({"target_key_hash", "generation", "row_sha256"})
_SENIOR_ROW_REQUIRED_KEYS = frozenset({
    "target_key_hash",
    "generation",
    "row_sha256",
    "event_time",
    "event_source",
    "event_semantic",
    "submit_datetime",
    "time_status",
    "event_sha256",
})
_WEB_SOURCE_TO_TABLE = {
    "web.discharge_record": "discharge_record",
    "web.daily_course_record": "daily_course_record",
    "web.senior_course_record": "senior_course_record",
}
_SENIOR_SOURCE = "web.senior_course_record"
_CLINICAL_SOURCE = "clinical.public.daily_course_record"
_REQUIRED_SOURCE_NAMES = frozenset({*_WEB_SOURCE_TO_TABLE.keys(), _CLINICAL_SOURCE})
_PRODUCTION_ENV_VALUES = frozenset({"prod", "production"})
_MAX_PROOF_TABLE_ROWS = 10001


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def _is_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_valid_uuid(value: Any) -> bool:
    if not isinstance(value, str) or not value or value.strip() != value:
        return False
    try:
        UUID(value)
    except (ValueError, AttributeError):
        return False
    return True


def _parse_aware_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _parse_shanghai_naive_datetime(value: Any) -> datetime | None:
    """将带时区或无时区的时间值归一为医院本地（Asia/Shanghai）naive datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None and value.utcoffset() is not None:
            return value.astimezone(HOSPITAL_TIMEZONE).replace(tzinfo=None)
        return value
    if isinstance(value, date_type):
        return None
    raw = str(value).strip()
    if not raw or len(raw) == 10:
        return None
    normalized = raw.replace("T", " ")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    normalized = re.sub(r"([+-]\d{2})$", r"\1:00", normalized)
    normalized = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", normalized)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue
        return None
    if parsed.tzinfo is not None and parsed.utcoffset() is not None:
        return parsed.astimezone(HOSPITAL_TIMEZONE).replace(tzinfo=None)
    return parsed


def _submit_time_matches(proof_submit: Any, row_submit: Any) -> bool:
    """对账证明中的 submit_datetime 与目标整行中的 submit_datetime（仅用于对账，绝不兜底事件时间）。"""
    proof_empty = proof_submit is None or (isinstance(proof_submit, str) and not proof_submit.strip())
    row_empty = row_submit is None or (isinstance(row_submit, str) and not row_submit.strip())
    if proof_empty and row_empty:
        return True
    if proof_empty or row_empty:
        return False
    p_dt = _parse_shanghai_naive_datetime(proof_submit)
    r_dt = _parse_shanghai_naive_datetime(row_submit)
    if p_dt is None or r_dt is None:
        return False
    return p_dt.replace(microsecond=0) == r_dt.replace(microsecond=0)


def _is_production_runtime() -> bool:
    for env_key in ("MEDQC_ENV", "APP_ENV", "ENVIRONMENT"):
        if os.getenv(env_key, "").strip().lower() in _PRODUCTION_ENV_VALUES:
            return True
    return False


def _now_shanghai(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(HOSPITAL_TIMEZONE)
    if now.tzinfo is None or now.utcoffset() is None:
        return now.replace(tzinfo=HOSPITAL_TIMEZONE)
    return now.astimezone(HOSPITAL_TIMEZONE)


def _unverified_record(
    reason: str,
    *,
    verified_at: str,
    identity: tuple[str, str, str] | list[str] | None = None,
    proof_id: str | None = None,
    proof_sha256: str | None = None,
    payload: Mapping[str, Any] | None = None,
    target_epoch: str | None = None,
    payload_digest_verified: bool = False,
    row_digests_verified: bool = False,
    contract_verified: bool = False,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "protocol": PROTOCOL_068_V2,
        "rule_id": RULE_ID_068,
        "verified": False,
        "reason": reason,
        "verified_at": verified_at,
        "payload_digest_verified": payload_digest_verified,
        "row_digests_verified": row_digests_verified,
        "contract_verified": contract_verified,
    }
    if identity is not None and len(identity) == 3:
        record["identity"] = {
            "institute_id": str(identity[0]),
            "patient_id": str(identity[1]),
            "visit_id": str(identity[2]),
        }
    if proof_id:
        record["proof_id"] = str(proof_id)
    if proof_sha256:
        record["proof_sha256"] = str(proof_sha256)
    if target_epoch:
        record["target_epoch"] = str(target_epoch)
    if isinstance(payload, Mapping):
        raw_proto = payload.get("protocol")
        if isinstance(raw_proto, str) and raw_proto.strip():
            record["observed_protocol"] = raw_proto.strip()
        for key in (
            "run_id",
            "input_sha256",
            "environment",
            "status",
            "eligible",
            "discharge_at",
            "window_start",
            "window_end",
            "generated_at",
            "as_of",
            "expires_at",
        ):
            if key in payload and payload[key] is not None:
                val = payload[key]
                if isinstance(val, (str, bool, int)):
                    record[key] = val
    return record


def _check_view_and_privileges(connection) -> str | None:
    """只读检查 sync_delivery.coverage_068_current 视图及列 SELECT 权限。"""
    try:
        schema_exists = connection.execute(
            text("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname = :schema)"),
            {"schema": _VIEW_SCHEMA},
        ).scalar_one()
        if not schema_exists:
            return "proof_view_unavailable"
        usage_ok = connection.execute(
            text("SELECT has_schema_privilege(current_user, :schema, 'USAGE')"),
            {"schema": _VIEW_SCHEMA},
        ).scalar_one()
        if not usage_ok:
            return "proof_permission_unconfirmed"
        rel_exists = connection.execute(
            text(
                "SELECT EXISTS("
                "SELECT 1 FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = :name "
                "AND c.relkind IN ('v', 'm', 'r', 'p')"
                ")"
            ),
            {"schema": _VIEW_SCHEMA, "name": _VIEW_NAME},
        ).scalar_one()
        if not rel_exists:
            return "proof_view_unavailable"
        present_columns = set(
            connection.execute(
                text(
                    "SELECT a.attname FROM pg_attribute a "
                    "JOIN pg_class c ON c.oid = a.attrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = :schema AND c.relname = :name "
                    "AND a.attnum > 0 AND NOT a.attisdropped"
                ),
                {"schema": _VIEW_SCHEMA, "name": _VIEW_NAME},
            )
            .scalars()
            .all()
        )
        if not set(_VIEW_REQUIRED_COLUMNS).issubset(present_columns):
            return "proof_contract_unconfirmed"
        qualified = f"{_VIEW_SCHEMA}.{_VIEW_NAME}"
        for column in _VIEW_REQUIRED_COLUMNS:
            allowed = connection.execute(
                text(
                    "SELECT has_column_privilege(current_user, :qualified, :column, 'SELECT')"
                ),
                {"qualified": qualified, "column": column},
            ).scalar_one()
            if not allowed:
                return "proof_permission_unconfirmed"
    except Exception:
        return "proof_query_error"
    return None


def _table_key_hashes(table: str, rows: Any) -> list[str] | None:
    key_contract = PUBLICATION_KEYS.get(table)
    if not key_contract or not isinstance(rows, (list, tuple)):
        return None
    key_cols = key_contract["keys"]
    hashes: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        if any(col not in row or row[col] is None for col in key_cols):
            return None
        try:
            hashes.append(target_hash({col: row[col] for col in key_cols}))
        except (TypeError, ValueError):
            return None
    return hashes


def _read_pg_to_jsonb_row_digests(
    connection,
    *,
    schema: str,
    identity: tuple[str, str, str],
) -> tuple[dict[str, list[tuple[str, str]]] | None, dict[str, dict[str, Any]] | None, str]:
    """在同一只读事务内按 Asia/Shanghai 时区用 PostgreSQL to_jsonb(t) 计算三张目标表整行摘要，
    并提取 senior_course_record 的时间对账字段（submit_datetime / 显式 record_time / record_datetime）。"""
    if schema != "cdm":
        return None, None, "proof_schema_mismatch"
    inst, pat, vis = identity
    results: dict[str, list[tuple[str, str]]] = {}
    senior_meta_by_key: dict[str, dict[str, Any]] = {}
    prev_tz: str | None = None
    try:
        with connection.begin_nested():
            prev_tz = str(
                connection.execute(text("SELECT current_setting('TimeZone')")).scalar_one()
            )
            connection.execute(
                text("SELECT set_config('TimeZone', 'Asia/Shanghai', true)")
            )
            try:
                for table in ("discharge_record", "daily_course_record", "senior_course_record"):
                    key_cols = PUBLICATION_KEYS[table]["keys"]
                    rows = (
                        connection.execute(
                            text(
                                f"SELECT to_jsonb(t) AS row_json FROM cdm.{table} t "
                                "WHERE institute_id = :i AND patient_id = :p AND visit_id = :v "
                                "LIMIT :limit_rows"
                            ),
                            {
                                "i": inst,
                                "p": pat,
                                "v": vis,
                                "limit_rows": _MAX_PROOF_TABLE_ROWS,
                            },
                        )
                        .mappings()
                        .all()
                    )
                    if len(rows) >= _MAX_PROOF_TABLE_ROWS:
                        return None, None, "proof_table_truncated"
                    digests: list[tuple[str, str]] = []
                    for item in rows:
                        raw_obj = item.get("row_json")
                        if isinstance(raw_obj, str):
                            import json

                            raw_obj = json.loads(raw_obj)
                        if not isinstance(raw_obj, Mapping):
                            return None, None, "proof_row_digest_invalid"
                        if any(col not in raw_obj or raw_obj[col] is None for col in key_cols):
                            return None, None, "proof_row_key_missing"
                        pk_hash = target_hash({col: raw_obj[col] for col in key_cols})
                        row_hash = target_hash(dict(raw_obj))
                        digests.append((pk_hash, row_hash))
                        if table == "senior_course_record":
                            senior_meta_by_key[pk_hash] = {
                                "submit_datetime": raw_obj.get("submit_datetime"),
                                "record_time": raw_obj.get("record_time"),
                                "record_datetime": raw_obj.get("record_datetime"),
                            }
                    digests.sort(key=lambda pair: pair[0])
                    results[table] = digests
            finally:
                if prev_tz:
                    connection.execute(
                        text("SELECT set_config('TimeZone', :tz, true)"),
                        {"tz": prev_tz},
                    )
    except Exception:
        return None, None, "proof_row_digest_query_error"
    return results, senior_meta_by_key, ""


def _read_web_contracts(connection) -> tuple[dict[str, dict[str, Any]] | None, str]:
    contracts: dict[str, dict[str, Any]] = {}
    try:
        with connection.begin_nested():
            for interface in _WEB_SOURCE_TO_TABLE:
                row = (
                    connection.execute(
                        text(
                            "SELECT source_epoch, mapping_hash, activation, bootstrap_required "
                            "FROM sync_delivery.contract WHERE interface_name = :interface"
                        ),
                        {"interface": interface},
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    return None, "proof_contract_missing"
                contracts[interface] = dict(row)
    except Exception:
        return None, "proof_contract_query_error"
    return contracts, ""


def _parse_local_date(value: Any) -> Any:
    """将 date/datetime 或常见 ISO/空格日期时间字符串归一化为医院本地自然日（无第三方依赖）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value.astimezone(HOSPITAL_TIMEZONE) if value.tzinfo is not None else value
        return dt.date()
    if isinstance(value, date_type):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    if len(raw) == 10:
        try:
            return date_type.fromisoformat(raw)
        except ValueError:
            return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                continue
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(HOSPITAL_TIMEZONE)
    return dt.date()


def _extract_discharge_record_date(discharge_rows: Any) -> Any:
    """按与 068 discharge_time_with_source 一致的优先级从 discharge_record 提取权威出院日。"""
    if not isinstance(discharge_rows, (list, tuple)) or not discharge_rows:
        return None
    for row in discharge_rows:
        if not isinstance(row, Mapping):
            continue
        discharge_date = _parse_local_date(row.get("discharge_date"))
        if discharge_date is not None:
            return discharge_date
        for field_name in ("discharge_datetime", "discharge_time"):
            parsed = _parse_local_date(row.get(field_name))
            if parsed is not None:
                return parsed
    return None


def _validate_window_and_times(
    payload: Mapping[str, Any],
    *,
    reference_now: datetime,
) -> tuple[tuple[date_type, datetime, datetime] | None, str]:
    generated_at = _parse_aware_iso(payload.get("generated_at"))
    as_of = _parse_aware_iso(payload.get("as_of"))
    expires_at = _parse_aware_iso(payload.get("expires_at"))
    discharge_at = _parse_aware_iso(payload.get("discharge_at"))
    window_start = _parse_aware_iso(payload.get("window_start"))
    window_end = _parse_aware_iso(payload.get("window_end"))
    if any(
        dt is None
        for dt in (generated_at, as_of, expires_at, discharge_at, window_start, window_end)
    ):
        return None, "proof_timestamp_invalid"
    assert generated_at is not None and as_of is not None and expires_at is not None
    assert discharge_at is not None and window_start is not None and window_end is not None
    if not (generated_at <= as_of < expires_at):
        return None, "proof_time_order_invalid"
    if reference_now > expires_at:
        return None, "proof_expired"
    discharge_sh = discharge_at.astimezone(HOSPITAL_TIMEZONE)
    discharge_day = discharge_sh.date()
    expected_start = datetime(
        discharge_day.year,
        discharge_day.month,
        discharge_day.day,
        0,
        0,
        0,
        tzinfo=HOSPITAL_TIMEZONE,
    ) - timedelta(days=1)
    expected_end = datetime(
        discharge_day.year,
        discharge_day.month,
        discharge_day.day,
        0,
        0,
        0,
        tzinfo=HOSPITAL_TIMEZONE,
    ) + timedelta(days=1)
    ws_sh = window_start.astimezone(HOSPITAL_TIMEZONE)
    we_sh = window_end.astimezone(HOSPITAL_TIMEZONE)
    if ws_sh != expected_start or we_sh != expected_end:
        return None, "proof_window_mismatch"
    return (discharge_day, ws_sh, we_sh), ""


def _validate_senior_row_v2(
    row: Any,
    *,
    window_start_dt: datetime,
    window_end_dt: datetime,
) -> tuple[dict[str, Any] | None, str]:
    """严格校验 cdm-coverage-068-v2 中 web.senior_course_record 单条记录（9 键 + event_sha256 + 窗口）。"""
    if not isinstance(row, Mapping) or set(row.keys()) != _SENIOR_ROW_REQUIRED_KEYS:
        return None, "proof_senior_row_schema_invalid"
    tkh = row.get("target_key_hash")
    gen = row.get("generation")
    rsha = row.get("row_sha256")
    event_time = row.get("event_time")
    event_source = row.get("event_source")
    event_semantic = row.get("event_semantic")
    submit_datetime = row.get("submit_datetime")
    time_status = row.get("time_status")
    event_sha256 = row.get("event_sha256")
    if not _is_hex64(tkh) or not _is_nonneg_int(gen) or not _is_hex64(rsha):
        return None, "proof_row_field_invalid"
    if event_source != SENIOR_EVENT_SOURCE_V2:
        return None, "proof_senior_event_source_invalid"
    if event_semantic != SENIOR_EVENT_SEMANTIC_V2:
        return None, "proof_senior_event_semantic_invalid"
    if time_status != SENIOR_TIME_STATUS_VERIFIED:
        return None, "proof_senior_time_unverified"
    if submit_datetime is not None and not isinstance(submit_datetime, str):
        return None, "proof_senior_submit_time_invalid"
    if not isinstance(event_time, str) or not _SENIOR_EVENT_TIME_RE.fullmatch(event_time):
        return None, "proof_senior_event_time_invalid"
    event_dt = _parse_aware_iso(event_time)
    if event_dt is None:
        return None, "proof_senior_event_time_invalid"
    event_sh = event_dt.astimezone(HOSPITAL_TIMEZONE)
    if not (window_start_dt <= event_sh < window_end_dt):
        return None, "proof_senior_event_time_out_of_window"
    if not _is_hex64(event_sha256):
        return None, "proof_senior_event_digest_invalid"
    body_without_event_sha = {
        "target_key_hash": tkh,
        "generation": gen,
        "row_sha256": rsha,
        "event_time": event_time,
        "event_source": event_source,
        "event_semantic": event_semantic,
        "submit_datetime": submit_datetime,
        "time_status": time_status,
    }
    if target_hash(body_without_event_sha) != event_sha256:
        return None, "proof_senior_event_digest_mismatch"
    return {**body_without_event_sha, "event_sha256": event_sha256}, ""


def _validate_source_structure(
    source_name: str,
    source_obj: Any,
    *,
    expected_param: str,
    expected_start: str,
    expected_end: str,
    window_start_dt: datetime,
    window_end_dt: datetime,
) -> tuple[list[dict[str, Any]] | None, str]:
    if not isinstance(source_obj, Mapping) or set(source_obj.keys()) != _SOURCE_REQUIRED_KEYS:
        return None, "proof_source_schema_invalid"
    reasons = source_obj.get("reasons")
    if not isinstance(reasons, list) or reasons:
        return None, "proof_source_has_reasons"
    unresolved = source_obj.get("unresolved")
    if not isinstance(unresolved, Mapping) or set(unresolved.keys()) != _UNRESOLVED_KEYS:
        return None, "proof_unresolved_schema_invalid"
    for k in _UNRESOLVED_KEYS:
        val = unresolved.get(k)
        if not _is_nonneg_int(val):
            return None, "proof_unresolved_schema_invalid"
        if val != 0:
            return None, f"proof_unresolved_{k}"
    returned = source_obj.get("returned")
    raw_count = source_obj.get("raw")
    published = source_obj.get("published")
    excluded = source_obj.get("excluded")
    if not all(_is_nonneg_int(v) for v in (returned, raw_count, published, excluded)):
        return None, "proof_count_invalid"
    if excluded != 0:
        return None, "proof_excluded_rows"
    rows = source_obj.get("rows")
    if not isinstance(rows, list):
        return None, "proof_rows_invalid"
    if not (returned == raw_count == published == len(rows)):
        return None, "proof_count_mismatch"

    query = source_obj.get("query")
    if not isinstance(query, Mapping) or set(query.keys()) != _QUERY_REQUIRED_KEYS:
        return None, "proof_query_schema_invalid"
    if query.get("semantic") != QUERY_SEMANTIC_V1:
        return None, "proof_query_semantic_unsupported"
    if query.get("parameter") != expected_param:
        return None, "proof_query_parameter_mismatch"
    if query.get("start") != expected_start or query.get("end") != expected_end:
        return None, "proof_query_window_mismatch"
    if query.get("ended") is not True or query.get("page_complete") is not True or query.get("final") is not True:
        return None, "proof_query_incomplete"
    obs = query.get("observation")
    if obs == "not_queried":
        return None, "proof_source_not_queried"
    if obs == "failed":
        return None, "proof_query_failed"
    expected_obs = "rows" if rows else "empty"
    if obs != expected_obs:
        return None, "proof_observation_mismatch"

    normalized_rows: list[dict[str, Any]] = []
    prev_key: str | None = None
    for row in rows:
        if source_name == _SENIOR_SOURCE:
            norm_row, row_err = _validate_senior_row_v2(
                row,
                window_start_dt=window_start_dt,
                window_end_dt=window_end_dt,
            )
            if row_err or norm_row is None:
                return None, row_err or "proof_senior_row_schema_invalid"
            tkh = norm_row["target_key_hash"]
            if prev_key is not None and tkh <= prev_key:
                return None, "proof_rows_order_or_duplicate_invalid"
            prev_key = tkh
            normalized_rows.append(norm_row)
        else:
            if not isinstance(row, Mapping) or set(row.keys()) != _ROW_REQUIRED_KEYS:
                return None, "proof_row_schema_invalid"
            tkh = row.get("target_key_hash")
            gen = row.get("generation")
            rsha = row.get("row_sha256")
            if not _is_hex64(tkh) or not _is_nonneg_int(gen) or not _is_hex64(rsha):
                return None, "proof_row_field_invalid"
            if prev_key is not None and tkh <= prev_key:
                return None, "proof_rows_order_or_duplicate_invalid"
            prev_key = tkh
            normalized_rows.append(
                {"target_key_hash": tkh, "generation": gen, "row_sha256": rsha}
            )

    keys_sha = source_obj.get("keys_sha256")
    pub_sha = source_obj.get("published_sha256")
    if not _is_hex64(keys_sha) or not _is_hex64(pub_sha):
        return None, "proof_set_digest_invalid"
    expected_keys_sha = target_hash([item["target_key_hash"] for item in normalized_rows])
    expected_pub_sha = target_hash(normalized_rows)
    if keys_sha != expected_keys_sha or pub_sha != expected_pub_sha:
        return None, "proof_set_digest_mismatch"

    if source_name == _CLINICAL_SOURCE and normalized_rows:
        return None, "proof_clinical_nonempty_unsupported"
    if source_name == "web.discharge_record" and not normalized_rows:
        return None, "proof_discharge_record_empty"

    return normalized_rows, ""


def _build_frozen_sources_summary(
    sources: Mapping[str, Any],
    parsed_rows_by_source: Mapping[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for name in sorted(_REQUIRED_SOURCE_NAMES):
        src = sources[name]
        summary[name] = {
            "observation": src["query"]["observation"],
            "row_count": len(parsed_rows_by_source[name]),
            "keys_sha256": src["keys_sha256"],
            "published_sha256": src["published_sha256"],
            "versions": dict(src["versions"]),
            "rows": [dict(r) for r in parsed_rows_by_source[name]],
        }
    return summary


def _reconcile_senior_row_times_with_target(
    proof_rows: list[dict[str, Any]],
    senior_meta_by_key: Mapping[str, Mapping[str, Any]],
) -> str:
    """核对 web.senior_course_record 证明行与目标行的时间对账与冲突检查。"""
    for prow in proof_rows:
        tkh = prow["target_key_hash"]
        meta = senior_meta_by_key.get(tkh)
        if not isinstance(meta, Mapping):
            return "proof_senior_row_missing_in_target"
        if not _submit_time_matches(prow.get("submit_datetime"), meta.get("submit_datetime")):
            return "proof_senior_submit_time_mismatch"
        event_dt = _parse_shanghai_naive_datetime(prow.get("event_time"))
        if event_dt is None:
            return "proof_senior_event_time_invalid"
        for explicit_field in ("record_time", "record_datetime"):
            raw_explicit = meta.get(explicit_field)
            if raw_explicit is None or (isinstance(raw_explicit, str) and not raw_explicit.strip()):
                continue
            explicit_dt = _parse_shanghai_naive_datetime(raw_explicit)
            if explicit_dt is None or explicit_dt.replace(microsecond=0) != event_dt.replace(microsecond=0):
                return "proof_senior_event_time_conflict"
    return ""


def read_coverage_proof_068(
    connection,
    *,
    identity: tuple[str, str, str],
    schema: str,
    tables: Mapping[str, Any],
    columns: Mapping[str, Any],
    publication: Mapping[str, Any],
    primary_manifest: Any = None,
    daily_manifest: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """在同一只读 REPEATABLE READ 事务中读取并独立核验 068 完整性证明（严格 cdm-coverage-068-v2）。"""
    ref_now = _now_shanghai(now)
    verified_at = ref_now.isoformat()

    if _is_production_runtime():
        return _unverified_record(
            "production_environment_forbidden",
            verified_at=verified_at,
            identity=identity,
        )
    if primary_manifest is not None or daily_manifest is not None:
        return _unverified_record(
            "projection_path_unsupported",
            verified_at=verified_at,
            identity=identity,
        )
    if schema != "cdm":
        return _unverified_record(
            "proof_schema_mismatch",
            verified_at=verified_at,
            identity=identity,
        )
    if (
        not isinstance(publication, Mapping)
        or publication.get("status") != "metadata_available"
        or not isinstance(publication.get("rows"), Mapping)
        or not str(publication.get("target_epoch") or "").strip()
    ):
        return _unverified_record(
            "publication_metadata_unavailable",
            verified_at=verified_at,
            identity=identity,
        )
    target_epoch = str(publication["target_epoch"])

    priv_error = _check_view_and_privileges(connection)
    if priv_error:
        return _unverified_record(
            priv_error,
            verified_at=verified_at,
            identity=identity,
            target_epoch=target_epoch,
        )

    try:
        with connection.begin_nested():
            rows = (
                connection.execute(
                    text(
                        "SELECT CAST(proof_id AS text) AS proof_id, proof_sha256, payload "
                        "FROM sync_delivery.coverage_068_current "
                        "WHERE institute_id = :i AND patient_id = :p AND visit_id = :v "
                        "LIMIT 2"
                    ),
                    {"i": identity[0], "p": identity[1], "v": identity[2]},
                )
                .mappings()
                .all()
            )
    except Exception:
        return _unverified_record(
            "proof_query_error",
            verified_at=verified_at,
            identity=identity,
            target_epoch=target_epoch,
        )

    if not rows:
        return _unverified_record(
            "proof_missing",
            verified_at=verified_at,
            identity=identity,
            target_epoch=target_epoch,
        )
    if len(rows) != 1:
        return _unverified_record(
            "proof_not_unique",
            verified_at=verified_at,
            identity=identity,
            target_epoch=target_epoch,
        )

    row = rows[0]
    raw_proof_id = row.get("proof_id")
    raw_proof_sha = row.get("proof_sha256")
    raw_payload = row.get("payload")
    if isinstance(raw_payload, str):
        import json

        try:
            raw_payload = json.loads(raw_payload)
        except ValueError:
            raw_payload = None

    if not _is_valid_uuid(str(raw_proof_id) if raw_proof_id is not None else None):
        return _unverified_record(
            "proof_id_invalid",
            verified_at=verified_at,
            identity=identity,
            proof_sha256=str(raw_proof_sha or ""),
            target_epoch=target_epoch,
        )
    proof_id_str = str(raw_proof_id)
    if not _is_hex64(raw_proof_sha) or not isinstance(raw_payload, Mapping):
        return _unverified_record(
            "proof_payload_invalid",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=str(raw_proof_sha or ""),
            target_epoch=target_epoch,
        )

    payload = dict(raw_payload)
    try:
        computed_sha = target_hash(payload)
    except (TypeError, ValueError):
        return _unverified_record(
            "proof_payload_noncanonical",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
        )
    if computed_sha != raw_proof_sha:
        return _unverified_record(
            "proof_digest_mismatch",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
        )

    if set(payload.keys()) != _PAYLOAD_REQUIRED_KEYS:
        return _unverified_record(
            "proof_schema_invalid",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if payload["protocol"] != PROTOCOL_068_V2:
        return _unverified_record(
            "proof_protocol_unsupported",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if payload["rule_id"] != RULE_ID_068:
        return _unverified_record(
            "proof_rule_mismatch",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if payload["environment"] != ENVIRONMENT_ISOLATED:
        return _unverified_record(
            "proof_environment_forbidden",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if payload["proof_id"] != proof_id_str:
        return _unverified_record(
            "proof_id_mismatch",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if not isinstance(payload["run_id"], str) or not payload["run_id"].strip():
        return _unverified_record(
            "proof_run_id_invalid",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if not _is_hex64(payload["input_sha256"]):
        return _unverified_record(
            "proof_input_digest_invalid",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )

    expected_identity = {
        "institute_id": identity[0],
        "patient_id": identity[1],
        "visit_id": identity[2],
    }
    payload_identity = payload["identity"]
    if (
        not isinstance(payload_identity, Mapping)
        or set(payload_identity.keys()) != _IDENTITY_KEYS
        or dict(payload_identity) != expected_identity
    ):
        return _unverified_record(
            "proof_identity_mismatch",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )

    status = payload["status"]
    if status not in _ALLOWED_STATUSES:
        return _unverified_record(
            "proof_status_invalid",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if status == "invalidated":
        return _unverified_record(
            "proof_invalidated",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if status != "complete":
        return _unverified_record(
            f"proof_status_{status}",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if payload["eligible"] is not True:
        return _unverified_record(
            "proof_not_eligible",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    if not isinstance(payload["reasons"], list) or payload["reasons"]:
        return _unverified_record(
            "proof_has_reasons",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )

    window_info, time_err = _validate_window_and_times(payload, reference_now=ref_now)
    if time_err or window_info is None:
        return _unverified_record(
            time_err or "proof_timestamp_invalid",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )
    discharge_day, window_start_dt, window_end_dt = window_info

    biz_discharge_day = _extract_discharge_record_date(tables.get("discharge_record"))
    if biz_discharge_day is None or biz_discharge_day != discharge_day:
        return _unverified_record(
            "proof_discharge_date_mismatch",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )

    sources = payload["sources"]
    if not isinstance(sources, Mapping) or set(sources.keys()) != _REQUIRED_SOURCE_NAMES:
        return _unverified_record(
            "proof_sources_incomplete",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )

    parsed_rows_by_source: dict[str, list[dict[str, Any]]] = {}
    for source_name in sorted(_REQUIRED_SOURCE_NAMES):
        parsed_rows, src_err = _validate_source_structure(
            source_name,
            sources[source_name],
            expected_param=discharge_day.isoformat(),
            expected_start=payload["window_start"],
            expected_end=payload["window_end"],
            window_start_dt=window_start_dt,
            window_end_dt=window_end_dt,
        )
        if src_err or parsed_rows is None:
            return _unverified_record(
                src_err or "proof_source_invalid",
                verified_at=verified_at,
                identity=identity,
                proof_id=proof_id_str,
                proof_sha256=raw_proof_sha,
                payload=payload,
                target_epoch=target_epoch,
                payload_digest_verified=True,
            )
        parsed_rows_by_source[source_name] = parsed_rows

    clin_versions = sources[_CLINICAL_SOURCE].get("versions")
    expected_binding_digest = target_hash([expected_identity])
    if (
        not isinstance(clin_versions, Mapping)
        or clin_versions.get("contract") != CLINICAL_CONTRACT_V1
        or clin_versions.get("binding_digest") != expected_binding_digest
    ):
        return _unverified_record(
            "proof_clinical_version_mismatch",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )

    contracts, contract_err = _read_web_contracts(connection)
    if contract_err or contracts is None:
        return _unverified_record(
            contract_err or "proof_contract_missing",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )

    pub_rows_map = publication["rows"]
    for interface, table in _WEB_SOURCE_TO_TABLE.items():
        if not columns.get(table):
            return _unverified_record(
                "proof_target_table_missing",
                verified_at=verified_at,
                identity=identity,
                proof_id=proof_id_str,
                proof_sha256=raw_proof_sha,
                payload=payload,
                target_epoch=target_epoch,
                payload_digest_verified=True,
            )
        versions = sources[interface].get("versions")
        contract = contracts[interface]
        if (
            not isinstance(versions, Mapping)
            or str(versions.get("epoch") or "") != target_epoch
            or str(versions.get("source_epoch") or "") != str(contract["source_epoch"])
            or versions.get("mapping") != contract["mapping_hash"]
            or not _is_nonneg_int(versions.get("activation"))
            or versions.get("activation") != contract["activation"]
            or not _is_nonneg_int(versions.get("batch"))
            or versions.get("projection") != WEB_PROJECTION_V1
            or contract.get("bootstrap_required") is not False
        ):
            return _unverified_record(
                "proof_contract_version_mismatch",
                verified_at=verified_at,
                identity=identity,
                proof_id=proof_id_str,
                proof_sha256=raw_proof_sha,
                payload=payload,
                target_epoch=target_epoch,
                payload_digest_verified=True,
            )

        table_rows = tables.get(table)
        proof_rows = parsed_rows_by_source[interface]
        if not isinstance(table_rows, (list, tuple)) or len(table_rows) != len(proof_rows):
            return _unverified_record(
                "proof_table_row_count_mismatch",
                verified_at=verified_at,
                identity=identity,
                proof_id=proof_id_str,
                proof_sha256=raw_proof_sha,
                payload=payload,
                target_epoch=target_epoch,
                payload_digest_verified=True,
                contract_verified=True,
            )
        actual_keys = _table_key_hashes(table, table_rows)
        if actual_keys is None or len(set(actual_keys)) != len(actual_keys):
            return _unverified_record(
                "proof_table_key_invalid",
                verified_at=verified_at,
                identity=identity,
                proof_id=proof_id_str,
                proof_sha256=raw_proof_sha,
                payload=payload,
                target_epoch=target_epoch,
                payload_digest_verified=True,
                contract_verified=True,
            )
        expected_key_set = [item["target_key_hash"] for item in proof_rows]
        if sorted(actual_keys) != expected_key_set:
            return _unverified_record(
                "proof_table_keys_mismatch",
                verified_at=verified_at,
                identity=identity,
                proof_id=proof_id_str,
                proof_sha256=raw_proof_sha,
                payload=payload,
                target_epoch=target_epoch,
                payload_digest_verified=True,
                contract_verified=True,
            )

        pub_entries = pub_rows_map.get(table)
        if proof_rows:
            if not isinstance(pub_entries, list) or len(pub_entries) != len(proof_rows):
                return _unverified_record(
                    "proof_publication_rows_mismatch",
                    verified_at=verified_at,
                    identity=identity,
                    proof_id=proof_id_str,
                    proof_sha256=raw_proof_sha,
                    payload=payload,
                    target_epoch=target_epoch,
                    payload_digest_verified=True,
                    contract_verified=True,
                )
            receipt_by_key: dict[str, Mapping[str, Any]] = {}
            for entry in pub_entries:
                if (
                    not isinstance(entry, Mapping)
                    or entry.get("status") != "receipt_verified"
                    or entry.get("bootstrap_required") is not False
                    or not isinstance(entry.get("receipt"), Mapping)
                ):
                    return _unverified_record(
                        "proof_receipt_unverified",
                        verified_at=verified_at,
                        identity=identity,
                        proof_id=proof_id_str,
                        proof_sha256=raw_proof_sha,
                        payload=payload,
                        target_epoch=target_epoch,
                        payload_digest_verified=True,
                        contract_verified=True,
                    )
                tkh = entry.get("target_key_hash")
                if not _is_hex64(tkh) or tkh in receipt_by_key:
                    return _unverified_record(
                        "proof_receipt_key_invalid",
                        verified_at=verified_at,
                        identity=identity,
                        proof_id=proof_id_str,
                        proof_sha256=raw_proof_sha,
                        payload=payload,
                        target_epoch=target_epoch,
                        payload_digest_verified=True,
                        contract_verified=True,
                    )
                receipt_by_key[tkh] = entry["receipt"]
            for prow in proof_rows:
                rec = receipt_by_key.get(prow["target_key_hash"])
                if (
                    rec is None
                    or rec.get("generation") != prow["generation"]
                    or str(rec.get("source_epoch") or "") != str(versions["source_epoch"])
                    or rec.get("mapping_hash") != versions["mapping"]
                    or rec.get("activation") != versions["activation"]
                ):
                    return _unverified_record(
                        "proof_receipt_version_mismatch",
                        verified_at=verified_at,
                        identity=identity,
                        proof_id=proof_id_str,
                        proof_sha256=raw_proof_sha,
                        payload=payload,
                        target_epoch=target_epoch,
                        payload_digest_verified=True,
                        contract_verified=True,
                    )
        elif pub_entries:
            return _unverified_record(
                "proof_empty_source_has_publication_entries",
                verified_at=verified_at,
                identity=identity,
                proof_id=proof_id_str,
                proof_sha256=raw_proof_sha,
                payload=payload,
                target_epoch=target_epoch,
                payload_digest_verified=True,
                contract_verified=True,
            )

    pg_digests, senior_meta_by_key, digest_err = _read_pg_to_jsonb_row_digests(
        connection,
        schema=schema,
        identity=identity,
    )
    if digest_err or pg_digests is None or senior_meta_by_key is None:
        return _unverified_record(
            digest_err or "proof_row_digest_query_error",
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
            contract_verified=True,
        )

    for interface, table in _WEB_SOURCE_TO_TABLE.items():
        expected_pairs = [
            (item["target_key_hash"], item["row_sha256"])
            for item in parsed_rows_by_source[interface]
        ]
        if pg_digests.get(table) != expected_pairs:
            return _unverified_record(
                "proof_row_digest_mismatch",
                verified_at=verified_at,
                identity=identity,
                proof_id=proof_id_str,
                proof_sha256=raw_proof_sha,
                payload=payload,
                target_epoch=target_epoch,
                payload_digest_verified=True,
                contract_verified=True,
            )

    senior_time_err = _reconcile_senior_row_times_with_target(
        parsed_rows_by_source[_SENIOR_SOURCE],
        senior_meta_by_key,
    )
    if senior_time_err:
        return _unverified_record(
            senior_time_err,
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
            row_digests_verified=True,
            contract_verified=True,
        )

    return {
        "protocol": PROTOCOL_068_V2,
        "rule_id": RULE_ID_068,
        "verified": True,
        "reason": "",
        "verified_at": verified_at,
        "proof_id": proof_id_str,
        "proof_sha256": raw_proof_sha,
        "run_id": payload["run_id"],
        "input_sha256": payload["input_sha256"],
        "environment": payload["environment"],
        "status": payload["status"],
        "eligible": True,
        "identity": expected_identity,
        "discharge_at": payload["discharge_at"],
        "window_start": payload["window_start"],
        "window_end": payload["window_end"],
        "generated_at": payload["generated_at"],
        "as_of": payload["as_of"],
        "expires_at": payload["expires_at"],
        "target_epoch": target_epoch,
        "sources": _build_frozen_sources_summary(sources, parsed_rows_by_source),
        "payload_digest_verified": True,
        "row_digests_verified": True,
        "contract_verified": True,
    }


def coverage_proof_068_scope_ref(
    automatic_material: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """为 068 相关三张表生成不含正文的证明版本引用，用于驱动快照指纹与执行缓存隔离。

    将 input_sha256 与 web.senior_course_record.rows 的 event_sha256 列表纳入引用，
    确保查房事件时间单独修订时必然失效旧缓存。
    """
    if not isinstance(automatic_material, Mapping):
        return None
    proof = automatic_material.get("coverage_proof_068")
    if not isinstance(proof, Mapping):
        return None
    if proof.get("verified") is not True and not proof.get("proof_id"):
        return None
    senior_event_shas: list[str] = []
    sources = proof.get("sources")
    if isinstance(sources, Mapping):
        senior_src = sources.get(_SENIOR_SOURCE)
        if isinstance(senior_src, Mapping) and isinstance(senior_src.get("rows"), list):
            for r in senior_src["rows"]:
                if isinstance(r, Mapping) and isinstance(r.get("event_sha256"), str):
                    senior_event_shas.append(r["event_sha256"])
    return {
        "protocol": str(proof.get("protocol") or ""),
        "verified": proof.get("verified") is True,
        "reason": str(proof.get("reason") or ""),
        "proof_id": str(proof.get("proof_id") or ""),
        "proof_sha256": str(proof.get("proof_sha256") or ""),
        "input_sha256": str(proof.get("input_sha256") or ""),
        "senior_events_sha256": target_hash(senior_event_shas),
        "status": str(proof.get("status") or ""),
        "window_start": str(proof.get("window_start") or ""),
        "window_end": str(proof.get("window_end") or ""),
        "expires_at": str(proof.get("expires_at") or ""),
    }


def _verified_senior_proof_event_map(
    state: Mapping[str, Any] | None,
) -> dict[str, tuple[datetime, Any]]:
    """从冻结的 cdm-coverage-068-v2 证明提取已独立重算通过的 {target_key_hash: (event_dt_naive, submit_dt)}。"""
    if not isinstance(state, Mapping) or _is_production_runtime():
        return {}
    if state.get("primary_material_manifest") is not None or state.get("daily_material_manifest") is not None:
        return {}
    automatic = state.get("automatic_material")
    if not isinstance(automatic, Mapping):
        return {}
    proof = automatic.get("coverage_proof_068")
    if (
        not isinstance(proof, Mapping)
        or proof.get("verified") is not True
        or proof.get("reason") != ""
        or proof.get("protocol") != PROTOCOL_068_V2
        or proof.get("rule_id") != RULE_ID_068
        or proof.get("environment") != ENVIRONMENT_ISOLATED
        or proof.get("status") != "complete"
        or proof.get("eligible") is not True
    ):
        return {}
    verified_at_dt = _parse_aware_iso(proof.get("verified_at"))
    if verified_at_dt is None:
        return {}
    window_info, time_err = _validate_window_and_times(proof, reference_now=verified_at_dt)
    if time_err or window_info is None:
        return {}
    _, window_start_dt, window_end_dt = window_info
    sources = proof.get("sources")
    if not isinstance(sources, Mapping):
        return {}
    senior_src = sources.get(_SENIOR_SOURCE)
    if not isinstance(senior_src, Mapping) or not isinstance(senior_src.get("rows"), list):
        return {}
    event_map: dict[str, tuple[datetime, Any]] = {}
    for row in senior_src["rows"]:
        norm, err = _validate_senior_row_v2(
            row,
            window_start_dt=window_start_dt,
            window_end_dt=window_end_dt,
        )
        if err or norm is None:
            return {}
        ev_dt = _parse_shanghai_naive_datetime(norm["event_time"])
        if ev_dt is None:
            return {}
        event_map[norm["target_key_hash"]] = (ev_dt, norm.get("submit_datetime"))
    return event_map


def resolve_senior_course_authoritative_time_068(
    row: Mapping[str, Any],
    *,
    state: Mapping[str, Any] | None = None,
) -> tuple[datetime | None, str]:
    """068 专属上级医师查房权威事件时间解析（绝不以 submit_time / submit_datetime 兜底）。

    优先级与安全边界：
    1. 仅认可行内显式临床记录时间 ``record_time`` / ``record_datetime``（两者同时非空但冲突则报
       ``authoritative_time_conflict``）；
    2. 在具备经校验的 ``cdm-coverage-068-v2`` 证明时，按完整主键 ``target_key_hash`` 对齐其
       独立事件时间 ``event_time``（并复核 ``event_sha256`` 与 ``submit_datetime`` 对账）：
       - 若行内显式记录时间与证明 ``event_time`` 冲突，返回 ``(None, "authoritative_time_conflict")``；
       - 若行内缺失显式记录时间而证明 ``event_time`` 有效，采用权威 ``event_time``；
    3. 若两者均缺失，返回 ``(None, "")``，绝不得以 ``submit_time`` / ``submit_datetime`` 充当查房发生时间。
    """
    if not isinstance(row, Mapping):
        return None, ""

    raw_rec_time = row.get("record_time")
    raw_rec_dt = row.get("record_datetime")
    rec_time = _parse_shanghai_naive_datetime(raw_rec_time)
    rec_dt = _parse_shanghai_naive_datetime(raw_rec_dt)
    if rec_time is not None and rec_dt is not None:
        if rec_time.replace(microsecond=0) != rec_dt.replace(microsecond=0):
            return None, "authoritative_time_conflict"
    explicit_dt = rec_time or rec_dt

    proof_event_dt: datetime | None = None
    if isinstance(state, Mapping):
        event_map = _verified_senior_proof_event_map(state)
        if event_map:
            state_identity = state.get("identity")
            doc_id = row.get("document_id")
            if (
                isinstance(state_identity, (list, tuple))
                and len(state_identity) == 3
                and doc_id is not None
                and str(doc_id).strip()
            ):
                pk_dict = {
                    "institute_id": row.get("institute_id") if row.get("institute_id") is not None else state_identity[0],
                    "patient_id": row.get("patient_id") if row.get("patient_id") is not None else state_identity[1],
                    "visit_id": row.get("visit_id") if row.get("visit_id") is not None else state_identity[2],
                    "document_id": doc_id,
                }
                try:
                    tkh = target_hash(pk_dict)
                except (TypeError, ValueError):
                    tkh = ""
                matched = event_map.get(tkh)
                if matched is not None:
                    cand_dt, proof_submit = matched
                    if not _submit_time_matches(proof_submit, row.get("submit_datetime")):
                        return None, "authoritative_time_conflict"
                    proof_event_dt = cand_dt

    if explicit_dt is not None and proof_event_dt is not None:
        if explicit_dt.replace(microsecond=0) != proof_event_dt.replace(microsecond=0):
            return None, "authoritative_time_conflict"
        return explicit_dt, ""
    if explicit_dt is not None:
        return explicit_dt, ""
    if proof_event_dt is not None:
        return proof_event_dt, ""
    return None, ""


def verify_frozen_coverage_proof_068(
    state: Mapping[str, Any],
    materials: Any,
    *,
    discharge_time: datetime | None = None,
    discharge_time_source: str = "",
) -> tuple[bool, str]:
    """在 068 正式规则消费及历史快照回放时，对冻结证明进行二次独立确定性复验。

    仅允许 ``cdm-coverage-068-v2`` 证明用于新的负向缺陷判断；旧 v1 快照保持保守返回 False。
    """
    from .automatic_material_scope import bound_scope

    if _is_production_runtime():
        return False, "source_readiness_unproven"
    if not isinstance(state, Mapping):
        return False, "source_readiness_unproven"
    if state.get("primary_material_manifest") is not None or state.get("daily_material_manifest") is not None:
        return False, "source_readiness_unproven"
    automatic = state.get("automatic_material")
    if not isinstance(automatic, Mapping):
        return False, "source_readiness_unproven"
    proof = automatic.get("coverage_proof_068")
    if not isinstance(proof, Mapping):
        return False, "source_readiness_unproven"

    if (
        proof.get("verified") is not True
        or proof.get("reason") != ""
        or proof.get("protocol") != PROTOCOL_068_V2
        or proof.get("rule_id") != RULE_ID_068
        or proof.get("environment") != ENVIRONMENT_ISOLATED
        or proof.get("status") != "complete"
        or proof.get("eligible") is not True
        or proof.get("payload_digest_verified") is not True
        or proof.get("row_digests_verified") is not True
        or proof.get("contract_verified") is not True
        or not _is_valid_uuid(proof.get("proof_id"))
        or not _is_hex64(proof.get("proof_sha256"))
        or not _is_hex64(proof.get("input_sha256"))
        or not isinstance(proof.get("run_id"), str)
        or not proof["run_id"].strip()
    ):
        return False, "source_readiness_unproven"

    state_identity = state.get("identity")
    if not isinstance(state_identity, (list, tuple)) or len(state_identity) != 3:
        return False, "source_readiness_unproven"
    expected_identity = {
        "institute_id": state_identity[0],
        "patient_id": state_identity[1],
        "visit_id": state_identity[2],
    }
    if not isinstance(proof.get("identity"), Mapping) or dict(proof["identity"]) != expected_identity:
        return False, "source_readiness_unproven"

    verified_at_dt = _parse_aware_iso(proof.get("verified_at"))
    if verified_at_dt is None:
        return False, "source_readiness_unproven"
    window_info, time_err = _validate_window_and_times(proof, reference_now=verified_at_dt)
    if time_err or window_info is None:
        return False, "source_readiness_unproven"
    discharge_day, window_start_dt, window_end_dt = window_info

    tables = state.get("tables")
    if not isinstance(tables, Mapping):
        return False, "source_readiness_unproven"
    biz_discharge_day = _extract_discharge_record_date(tables.get("discharge_record"))
    if biz_discharge_day is None or biz_discharge_day != discharge_day:
        return False, "source_readiness_unproven"
    if discharge_time is not None:
        if discharge_time.date() != discharge_day:
            return False, "source_readiness_unproven"

    global_pub = automatic.get("publication")
    if (
        not isinstance(global_pub, Mapping)
        or global_pub.get("status") != "metadata_available"
        or not isinstance(global_pub.get("rows"), Mapping)
        or str(global_pub.get("target_epoch") or "") != str(proof.get("target_epoch") or "")
        or not str(proof.get("target_epoch") or "").strip()
    ):
        return False, "source_readiness_unproven"

    auto_sources = automatic.get("sources")
    proof_sources = proof.get("sources")
    if (
        not isinstance(auto_sources, Mapping)
        or not isinstance(proof_sources, Mapping)
        or set(proof_sources.keys()) != _REQUIRED_SOURCE_NAMES
    ):
        return False, "source_readiness_unproven"

    clin_src = proof_sources.get(_CLINICAL_SOURCE)
    expected_binding_digest = target_hash([expected_identity])
    if (
        not isinstance(clin_src, Mapping)
        or clin_src.get("observation") != "empty"
        or clin_src.get("row_count") != 0
        or clin_src.get("rows") != []
        or clin_src.get("keys_sha256") != EMPTY_LIST_SHA256
        or clin_src.get("published_sha256") != EMPTY_LIST_SHA256
        or not isinstance(clin_src.get("versions"), Mapping)
        or clin_src["versions"].get("contract") != CLINICAL_CONTRACT_V1
        or clin_src["versions"].get("binding_digest") != expected_binding_digest
    ):
        return False, "source_readiness_unproven"

    expected_scope_ref = coverage_proof_068_scope_ref(automatic)
    global_pub_rows = global_pub["rows"]
    for interface, table in _WEB_SOURCE_TO_TABLE.items():
        psrc = proof_sources.get(interface)
        if not isinstance(psrc, Mapping):
            return False, "source_readiness_unproven"
        prows = psrc.get("rows")
        if not isinstance(prows, list) or psrc.get("row_count") != len(prows):
            return False, "source_readiness_unproven"
        if table == "discharge_record" and not prows:
            return False, "source_readiness_unproven"
        expected_obs = "rows" if prows else "empty"
        if psrc.get("observation") != expected_obs:
            return False, "source_readiness_unproven"

        if interface == _SENIOR_SOURCE:
            validated_senior: list[dict[str, Any]] = []
            for r in prows:
                norm_r, s_err = _validate_senior_row_v2(
                    r,
                    window_start_dt=window_start_dt,
                    window_end_dt=window_end_dt,
                )
                if s_err or norm_r is None:
                    return False, "source_readiness_unproven"
                validated_senior.append(norm_r)
            prows = validated_senior

        if (
            psrc.get("keys_sha256") != target_hash([r["target_key_hash"] for r in prows])
            or psrc.get("published_sha256") != target_hash(prows)
        ):
            return False, "source_readiness_unproven"

        table_rows = tables.get(table)
        if not isinstance(table_rows, (list, tuple)) or len(table_rows) != len(prows):
            return False, "source_readiness_unproven"
        actual_keys = _table_key_hashes(table, table_rows)
        if actual_keys is None or sorted(actual_keys) != [r["target_key_hash"] for r in prows]:
            return False, "source_readiness_unproven"

        if interface == _SENIOR_SOURCE and prows:
            key_cols = PUBLICATION_KEYS["senior_course_record"]["keys"]
            senior_meta: dict[str, dict[str, Any]] = {}
            for trow in table_rows:
                tkh = target_hash({c: trow[c] for c in key_cols})
                senior_meta[tkh] = {
                    "submit_datetime": trow.get("submit_datetime"),
                    "record_time": trow.get("record_time"),
                    "record_datetime": trow.get("record_datetime"),
                }
            if _reconcile_senior_row_times_with_target(prows, senior_meta):
                return False, "source_readiness_unproven"

        scope = bound_scope(table, materials)
        state_scope = auto_sources.get(table)
        if not isinstance(scope, Mapping) or not isinstance(state_scope, Mapping):
            return False, "source_readiness_unproven"
        if scope.get("coverage_proof_068_ref") != expected_scope_ref:
            return False, "source_readiness_unproven"
        if state_scope.get("publication_metadata_status") != "metadata_available":
            return False, "source_readiness_unproven"
        if scope.get("status") != state_scope.get("status"):
            return False, "source_readiness_unproven"
        if table_rows and state_scope.get("status") != "available":
            return False, "source_readiness_unproven"
        if not table_rows and state_scope.get("status") not in {"empty", "empty_unconfirmed"}:
            return False, "source_readiness_unproven"

        versions = psrc.get("versions")
        if (
            not isinstance(versions, Mapping)
            or str(versions.get("epoch") or "") != str(proof["target_epoch"])
            or versions.get("projection") != WEB_PROJECTION_V1
        ):
            return False, "source_readiness_unproven"

        scope_ev = state_scope.get("publication_evidence")
        global_entries = global_pub_rows.get(table)
        if prows:
            if (
                not isinstance(scope_ev, list)
                or not isinstance(global_entries, list)
                or len(scope_ev) != len(prows)
                or len(global_entries) != len(prows)
                or scope_ev != global_entries
            ):
                return False, "source_readiness_unproven"
            rec_by_key: dict[str, Mapping[str, Any]] = {}
            for entry in global_entries:
                if (
                    not isinstance(entry, Mapping)
                    or entry.get("status") != "receipt_verified"
                    or entry.get("bootstrap_required") is not False
                    or not isinstance(entry.get("receipt"), Mapping)
                    or not _is_hex64(entry.get("target_key_hash"))
                ):
                    return False, "source_readiness_unproven"
                rec_by_key[entry["target_key_hash"]] = entry["receipt"]
            for prow in prows:
                rec = rec_by_key.get(prow["target_key_hash"])
                if (
                    rec is None
                    or rec.get("generation") != prow["generation"]
                    or str(rec.get("source_epoch") or "") != str(versions.get("source_epoch") or "")
                    or rec.get("mapping_hash") != versions.get("mapping")
                    or rec.get("activation") != versions.get("activation")
                ):
                    return False, "source_readiness_unproven"
        else:
            if scope_ev or global_entries:
                return False, "source_readiness_unproven"

    return True, ""


__all__ = [
    "CLINICAL_CONTRACT_V1",
    "EMPTY_LIST_SHA256",
    "ENVIRONMENT_ISOLATED",
    "HOSPITAL_TIMEZONE",
    "PROTOCOL_068",
    "PROTOCOL_068_V1",
    "PROTOCOL_068_V2",
    "QUERY_SEMANTIC_V1",
    "RULE_ID_068",
    "SENIOR_EVENT_SEMANTIC_V2",
    "SENIOR_EVENT_SOURCE_V2",
    "SENIOR_TIME_STATUS_VERIFIED",
    "WEB_PROJECTION_V1",
    "coverage_proof_068_scope_ref",
    "read_coverage_proof_068",
    "resolve_senior_course_authoritative_time_068",
    "verify_frozen_coverage_proof_068",
]

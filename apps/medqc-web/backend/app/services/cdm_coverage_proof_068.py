"""LX0609-08-02-02（068）CDM 材料完整性证明消费与独立安全核验模块。

严格遵循跨 Agent 固定协议 ``cdm-coverage-068-v1``：
- 仅面向规则 ``LX0609-08-02-02``（不修改其他 51 条规则的来源覆盖语义）；
- 仅在业务取材同一 ``REPEATABLE READ`` + ``SET TRANSACTION READ ONLY`` 事务中读取
  只读视图 ``sync_delivery.coverage_068_current``（禁止读历史表、禁止读 ingest/control 库）；
- 不因数据库返回 ``complete`` / ``eligible=True`` 直接放行，独立重算证明摘要、整行
  PostgreSQL ``to_jsonb(t)`` 摘要、集合摘要，并与实时 ``sync_delivery`` 合同、回执、
  权威出院时间窗口交叉核验；
- 生产环境强制禁行，仅允许 ``environment == "isolated"``；
- 冻结结构绝不包含任何病历正文，旧快照缺失本证明时保持原有保守行为。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
import os
import re
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text

from .cdm_publication_evidence import KEYS as PUBLICATION_KEYS, target_hash

PROTOCOL_068 = "cdm-coverage-068-v1"
RULE_ID_068 = "LX0609-08-02-02"
ENVIRONMENT_ISOLATED = "isolated"
QUERY_SEMANTIC_V1 = "case-business-window-v1"
WEB_PROJECTION_V1 = "discharge-time-v1"
CLINICAL_CONTRACT_V1 = "closed-case-v1"
HOSPITAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
EMPTY_LIST_SHA256 = target_hash([])

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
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
_WEB_SOURCE_TO_TABLE = {
    "web.discharge_record": "discharge_record",
    "web.daily_course_record": "daily_course_record",
    "web.senior_course_record": "senior_course_record",
}
_CLINICAL_SOURCE = "clinical.public.daily_course_record"
_REQUIRED_SOURCE_NAMES = frozenset({*_WEB_SOURCE_TO_TABLE.keys(), _CLINICAL_SOURCE})
_PILOT_SCOPE_TABLES = frozenset(_WEB_SOURCE_TO_TABLE.values())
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
        "protocol": PROTOCOL_068,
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
) -> tuple[dict[str, list[tuple[str, str]]] | None, str]:
    """在同一只读事务内按 Asia/Shanghai 时区用 PostgreSQL to_jsonb(t) 计算三张目标表整行摘要。"""
    if schema != "cdm":
        return None, "proof_schema_mismatch"
    inst, pat, vis = identity
    results: dict[str, list[tuple[str, str]]] = {}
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
                        return None, "proof_table_truncated"
                    digests: list[tuple[str, str]] = []
                    for item in rows:
                        raw_obj = item.get("row_json")
                        if isinstance(raw_obj, str):
                            import json

                            raw_obj = json.loads(raw_obj)
                        if not isinstance(raw_obj, Mapping):
                            return None, "proof_row_digest_invalid"
                        if any(col not in raw_obj or raw_obj[col] is None for col in key_cols):
                            return None, "proof_row_key_missing"
                        pk_hash = target_hash({col: raw_obj[col] for col in key_cols})
                        row_hash = target_hash(dict(raw_obj))
                        digests.append((pk_hash, row_hash))
                    digests.sort(key=lambda pair: pair[0])
                    results[table] = digests
            finally:
                if prev_tz:
                    connection.execute(
                        text("SELECT set_config('TimeZone', :tz, true)"),
                        {"tz": prev_tz},
                    )
    except Exception:
        return None, "proof_row_digest_query_error"
    return results, ""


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
    from datetime import date as date_type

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
) -> tuple[Any, str]:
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
    if (
        window_start.astimezone(HOSPITAL_TIMEZONE) != expected_start
        or window_end.astimezone(HOSPITAL_TIMEZONE) != expected_end
    ):
        return None, "proof_window_mismatch"
    return discharge_day, ""


def _validate_source_structure(
    source_name: str,
    source_obj: Any,
    *,
    expected_param: str,
    expected_start: str,
    expected_end: str,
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
) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for name in sorted(_REQUIRED_SOURCE_NAMES):
        src = sources[name]
        summary[name] = {
            "observation": src["query"]["observation"],
            "row_count": len(src["rows"]),
            "keys_sha256": src["keys_sha256"],
            "published_sha256": src["published_sha256"],
            "versions": dict(src["versions"]),
            "rows": [
                {
                    "target_key_hash": r["target_key_hash"],
                    "generation": r["generation"],
                    "row_sha256": r["row_sha256"],
                }
                for r in src["rows"]
            ],
        }
    return summary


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
    """在同一只读 REPEATABLE READ 事务中读取并独立核验 068 完整性证明。"""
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
    if payload["protocol"] != PROTOCOL_068:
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

    discharge_day, time_err = _validate_window_and_times(payload, reference_now=ref_now)
    if time_err:
        return _unverified_record(
            time_err,
            verified_at=verified_at,
            identity=identity,
            proof_id=proof_id_str,
            proof_sha256=raw_proof_sha,
            payload=payload,
            target_epoch=target_epoch,
            payload_digest_verified=True,
        )

    # 校验与业务 discharge_record 权威出院日一致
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

    # 核验 Clinical 合法空集的 binding_digest 与 contract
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

    # 实时核对 3 个 Web 接口的 sync_delivery.contract 与回执一致性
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

    # 同一事务内用 PostgreSQL to_jsonb(t) 逐行重算整行摘要，防正文篡改或并发版本漂移
    pg_digests, digest_err = _read_pg_to_jsonb_row_digests(
        connection,
        schema=schema,
        identity=identity,
    )
    if digest_err or pg_digests is None:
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

    return {
        "protocol": PROTOCOL_068,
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
        "sources": _build_frozen_sources_summary(sources),
        "payload_digest_verified": True,
        "row_digests_verified": True,
        "contract_verified": True,
    }


def coverage_proof_068_scope_ref(
    automatic_material: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """为 068 相关三张表生成不含正文的证明版本引用，用于驱动快照指纹与执行缓存隔离。

    当无证明记录或视图未部署（未读到具体 proof_id 且未通过）时返回 None，
    确保旧快照与既有未部署环境的行为、指纹与测试 100% 保持不变。
    """
    if not isinstance(automatic_material, Mapping):
        return None
    proof = automatic_material.get("coverage_proof_068")
    if not isinstance(proof, Mapping):
        return None
    if proof.get("verified") is not True and not proof.get("proof_id"):
        return None
    return {
        "protocol": str(proof.get("protocol") or ""),
        "verified": proof.get("verified") is True,
        "reason": str(proof.get("reason") or ""),
        "proof_id": str(proof.get("proof_id") or ""),
        "proof_sha256": str(proof.get("proof_sha256") or ""),
        "status": str(proof.get("status") or ""),
        "window_start": str(proof.get("window_start") or ""),
        "window_end": str(proof.get("window_end") or ""),
        "expires_at": str(proof.get("expires_at") or ""),
    }


def verify_frozen_coverage_proof_068(
    state: Mapping[str, Any],
    materials: Any,
    *,
    discharge_time: datetime | None = None,
    discharge_time_source: str = "",
) -> tuple[bool, str]:
    """在 068 正式规则消费及历史快照回放时，对冻结证明进行二次独立确定性复验。

    历史回放严格以冻结证明保存的 ``verified_at`` 核验当时有效性，不回查当前 CDM。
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
        or proof.get("protocol") != PROTOCOL_068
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
    discharge_day, time_err = _validate_window_and_times(proof, reference_now=verified_at_dt)
    if time_err or discharge_day is None:
        return False, "source_readiness_unproven"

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

    # 复验 Clinical 合法空集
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

        scope = bound_scope(table, materials)
        state_scope = auto_sources.get(table)
        if not isinstance(scope, Mapping) or not isinstance(state_scope, Mapping):
            return False, "source_readiness_unproven"
        # 核对材料仓绑定的 scope 与快照一致且未丢弃/篡改 068 证明引用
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
    "QUERY_SEMANTIC_V1",
    "RULE_ID_068",
    "WEB_PROJECTION_V1",
    "coverage_proof_068_scope_ref",
    "read_coverage_proof_068",
    "verify_frozen_coverage_proof_068",
]

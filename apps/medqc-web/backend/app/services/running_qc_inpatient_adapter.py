"""运行病历质控独立在院数据库（medqc_inpatient_cdm）正式只读适配器。

严格对齐数据同步侧 ``clinical_roster_v1`` 正式读取合同（``READ_CONTRACT.md``）：
1. 仅使用独立配置的只读 PostgreSQL 连接（``medqc_inpatient_cdm``），与业务库及终末出院 CDM 完全隔离，
   严禁回退至出院库、实时业务表或底层同步表；
2. 最小权限连接：仅要求 ``ward`` 模式 ``USAGE`` 与 ``ward.clinical_roster_v1`` 视图 ``SELECT``；
   连接参数强制 ``default_transaction_read_only=on``、``timezone=Asia/Shanghai``、``search_path=pg_catalog``；
3. 唯一参数查询：以医院本地时区（``+08:00``）午夜为唯一查询条件读取已封存的一行：
   ``SELECT batch_id, cutoff, observed_at, sha256, snapshot FROM ward.clinical_roster_v1 WHERE cutoff = :cutoff``；
4. 无行表示当日无合格观察，抛出 ``InpatientRosterUnavailableError``（绝不当成零患者或零异常）；
5. 严格校验 ``canonical_json(snapshot)`` UTF-8 SHA-256、``batch_id``、``cutoff``、``observed_at`` 与合同版本，
   仅消费 ``rows``（严禁消费 ``observation_only``），保留 ``trial_only`` / ``official_eligible`` / ``verified_inpatient`` 隔离边界。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
from threading import RLock
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, URL, make_url

from .case_identity import CaseRef
from .luxian_0609.clinical_material_policy import ADMISSION_R3_SECTION_FIELDS
from .validation_material_source import is_explicitly_invalid_document_status

logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
HOSPITAL_OFFSET = timedelta(hours=8)
DEFAULT_INPATIENT_DATABASE = "medqc_inpatient_cdm"
DEFAULT_INPATIENT_SOURCE_ID = "clinical_inpatient_v1"
EXPECTED_ROSTER_CONTRACT = "clinical_roster_v1"
_FORBIDDEN_DATABASE_NAMES = frozenset({"medqc", "medqc_sync_cdm", "postgres", "template0", "template1"})
_ALLOWED_URL_QUERY_KEYS = frozenset(
    {"sslmode", "sslrootcert", "sslcert", "sslkey", "application_name", "service"}
)


class InpatientRosterAdapterError(RuntimeError):
    """独立在院数据源只读适配器统一受控异常（不含凭据或患者正文）。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 503,
        retryable: bool = True,
    ) -> None:
        self.code = str(code or "inpatient_roster_unavailable")
        self.user_message = str(message or "独立在院数据源暂不可用")
        self.status_code = int(status_code)
        self.retryable = bool(retryable)
        super().__init__(f"{self.code}: {self.user_message}")


class InpatientRosterConfigurationError(InpatientRosterAdapterError):
    """独立在院数据源配置非法或不安全（fail-closed）。"""

    def __init__(self, code: str = "invalid_inpatient_cdm_configuration", message: str = "独立在院数据源配置无效") -> None:
        super().__init__(code, message, status_code=503, retryable=False)


class InpatientRosterCutoffError(InpatientRosterAdapterError):
    """查询时刻非医院本地 +08:00 午夜。"""

    def __init__(self, message: str = "运行质控在院底册仅允许按北京时间（+08:00）午夜截面查询") -> None:
        super().__init__("hospital_midnight_only", message, status_code=422, retryable=False)


class InpatientRosterUnavailableError(InpatientRosterAdapterError):
    """独立在院数据库连接失败、权限不足或指定午夜无封存快照（绝不视为零患者）。"""

    def __init__(
        self,
        code: str = "inpatient_roster_unavailable",
        message: str = "独立在院数据源暂不可用，未回退出院库",
        *,
        retryable: bool = True,
    ) -> None:
        super().__init__(code, message, status_code=503, retryable=retryable)


class InpatientRosterIntegrityError(InpatientRosterAdapterError):
    """封存快照 SHA-256、批次号、截断时刻或合同字段校验失败。"""

    def __init__(
        self,
        code: str = "inpatient_roster_integrity_failed",
        message: str = "在院底册封存快照完整性校验未通过，已拒绝消费",
    ) -> None:
        super().__init__(code, message, status_code=503, retryable=False)


def canonical_json(value: Any) -> str:
    """与数据同步侧 ``medqc_ingest.domain.canonical_json`` 逐字节一致的规范 JSON 序列化。"""
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def parse_hospital_midnight(raw: Any) -> datetime:
    """校验并解析北京时间（+08:00）精确午夜时刻，拒绝非午夜、亚秒或无时区输入。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        now_local = datetime.now(SHANGHAI_TZ)
        return datetime.combine(now_local.date(), time.min, tzinfo=SHANGHAI_TZ)
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return datetime.combine(raw, time.min, tzinfo=SHANGHAI_TZ)
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str):
        text_val = raw.strip()
        if len(text_val) == 10:
            try:
                d = date.fromisoformat(text_val)
                return datetime.combine(d, time.min, tzinfo=SHANGHAI_TZ)
            except ValueError as exc:
                raise InpatientRosterCutoffError() from exc
        try:
            dt = datetime.fromisoformat(text_val.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InpatientRosterCutoffError() from exc
    else:
        raise InpatientRosterCutoffError()

    if dt.tzinfo is None:
        raise InpatientRosterCutoffError("评价截止时刻必须携带明确时区（+08:00）")
    local_dt = dt.astimezone(SHANGHAI_TZ)
    if (
        local_dt.utcoffset() != HOSPITAL_OFFSET
        or local_dt.hour != 0
        or local_dt.minute != 0
        or local_dt.second != 0
        or local_dt.microsecond != 0
    ):
        raise InpatientRosterCutoffError(
            f"在院底册仅支持北京时间午夜（00:00:00+08:00）查询，收到: {local_dt.isoformat()}"
        )
    return local_dt


def _parse_aware_shanghai(raw: Any, *, field_name: str) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise InpatientRosterIntegrityError(
                "inpatient_roster_invalid_timestamp",
                f"在院底册时间戳字段 {field_name} 格式非法",
            ) from exc
    else:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_missing_timestamp",
            f"在院底册缺少时间戳字段 {field_name}",
        )
    if dt.tzinfo is None:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_naive_timestamp",
            f"在院底册时间戳字段 {field_name} 缺少时区信息",
        )
    return dt.astimezone(SHANGHAI_TZ)


@dataclass(frozen=True)
class InpatientRosterAdapterConfig:
    """独立在院只读数据库配置（禁止与业务库或出院库混用）。"""

    enabled: bool = False
    database_url: str = ""
    pgpassfile: str = ""
    pgservice: str = ""
    pgservicefile: str = ""
    expected_database: str = DEFAULT_INPATIENT_DATABASE
    expected_host: str = ""
    expected_port: Optional[int] = None
    expected_user: str = ""
    expected_oid: str = ""
    source_id: str = DEFAULT_INPATIENT_SOURCE_ID
    connect_timeout_seconds: int = 5
    statement_timeout_ms: int = 30000
    lock_timeout_ms: int = 2000
    pool_size: int = 2
    max_overflow: int = 2

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "InpatientRosterAdapterConfig":
        src = env if env is not None else os.environ

        def _get(key: str, default: str = "") -> str:
            return str(src.get(key, default) or "").strip()

        def _bool(key: str, default: bool = False) -> bool:
            raw = _get(key).lower()
            if not raw:
                return default
            return raw in {"1", "true", "yes", "on"}

        def _opt_int(key: str) -> Optional[int]:
            raw = _get(key)
            if not raw:
                return None
            try:
                val = int(raw)
            except ValueError as exc:
                raise InpatientRosterConfigurationError(
                    "invalid_inpatient_cdm_port",
                    f"环境变量 {key} 必须为整数",
                ) from exc
            if val <= 0:
                raise InpatientRosterConfigurationError(
                    "invalid_inpatient_cdm_port",
                    f"环境变量 {key} 必须为正整数",
                )
            return val

        db_url = _get("INPATIENT_CDM_DATABASE_URL")
        pgservice = _get("INPATIENT_CDM_PGSERVICE")
        explicit_enabled = _get("INPATIENT_CDM_ENABLED")
        enabled = _bool("INPATIENT_CDM_ENABLED", default=bool(db_url or pgservice))
        if explicit_enabled and not enabled:
            enabled = False

        return cls(
            enabled=enabled,
            database_url=db_url,
            pgpassfile=_get("INPATIENT_CDM_PGPASSFILE"),
            pgservice=pgservice,
            pgservicefile=_get("INPATIENT_CDM_PGSERVICEFILE"),
            expected_database=_get("INPATIENT_CDM_EXPECTED_DATABASE") or DEFAULT_INPATIENT_DATABASE,
            expected_host=_get("INPATIENT_CDM_EXPECTED_HOST"),
            expected_port=_opt_int("INPATIENT_CDM_EXPECTED_PORT"),
            expected_user=_get("INPATIENT_CDM_EXPECTED_USER"),
            expected_oid=_get("INPATIENT_CDM_EXPECTED_OID"),
            source_id=_get("INPATIENT_CDM_SOURCE_ID") or DEFAULT_INPATIENT_SOURCE_ID,
            connect_timeout_seconds=max(1, min(30, _opt_int("INPATIENT_CDM_CONNECT_TIMEOUT_SECONDS") or 5)),
            statement_timeout_ms=max(1000, min(120000, _opt_int("INPATIENT_CDM_STATEMENT_TIMEOUT_MS") or 30000)),
            lock_timeout_ms=max(500, min(15000, _opt_int("INPATIENT_CDM_LOCK_TIMEOUT_MS") or 2000)),
            pool_size=max(1, min(8, _opt_int("INPATIENT_CDM_POOL_SIZE") or 2)),
            max_overflow=max(0, min(8, _opt_int("INPATIENT_CDM_MAX_OVERFLOW") or 2)),
        )


def _validate_passfile(passfile: str) -> Path:
    path = Path(passfile)
    if not path.is_absolute() or not path.is_file():
        raise InpatientRosterConfigurationError(
            "invalid_inpatient_cdm_passfile",
            "INPATIENT_CDM_PGPASSFILE 必须为已存在的绝对路径文件",
        )
    if os.name != "nt" and (path.stat().st_mode & 0o077):
        raise InpatientRosterConfigurationError(
            "insecure_inpatient_cdm_passfile",
            "INPATIENT_CDM_PGPASSFILE 文件权限过宽（须为 0600）",
        )
    return path


def _validate_expected_database(db_name: str) -> str:
    clean = str(db_name or "").strip()
    if not clean or clean.lower() in _FORBIDDEN_DATABASE_NAMES:
        raise InpatientRosterConfigurationError(
            "forbidden_inpatient_cdm_database",
            f"独立在院数据源禁止指向业务库或出院库: {clean or '(empty)'}",
        )
    return clean


def _build_readonly_engine(config: InpatientRosterAdapterConfig) -> Engine:
    expected_db = _validate_expected_database(config.expected_database)
    options = (
        f"-c default_transaction_read_only=on "
        f"-c timezone=Asia/Shanghai "
        f"-c search_path=pg_catalog "
        f"-c statement_timeout={int(config.statement_timeout_ms)} "
        f"-c lock_timeout={int(config.lock_timeout_ms)}"
    )
    connect_args: dict[str, Any] = {
        "connect_timeout": int(config.connect_timeout_seconds),
        "application_name": "medqc_running_qc_ro",
        "options": options,
    }

    if config.pgpassfile:
        pass_path = _validate_passfile(config.pgpassfile)
        connect_args["passfile"] = str(pass_path)

    if config.pgservice:
        if config.database_url:
            raise InpatientRosterConfigurationError(
                "ambiguous_inpatient_cdm_connection",
                "INPATIENT_CDM_PGSERVICE 与 INPATIENT_CDM_DATABASE_URL 不可同时配置",
            )
        if config.pgservicefile:
            svc_path = Path(config.pgservicefile)
            if not svc_path.is_absolute() or not svc_path.is_file():
                raise InpatientRosterConfigurationError(
                    "invalid_inpatient_cdm_servicefile",
                    "INPATIENT_CDM_PGSERVICEFILE 必须为已存在的绝对路径文件",
                )
            os.environ["PGSERVICEFILE"] = str(svc_path)
        connect_args["service"] = config.pgservice
        url = URL.create("postgresql+psycopg2")
    else:
        if not config.database_url:
            raise InpatientRosterConfigurationError(
                "missing_inpatient_cdm_url",
                "已启用独立在院数据源，但缺少 INPATIENT_CDM_DATABASE_URL 或 INPATIENT_CDM_PGSERVICE",
            )
        try:
            url = make_url(config.database_url)
        except Exception as exc:
            raise InpatientRosterConfigurationError(
                "invalid_inpatient_cdm_url",
                "INPATIENT_CDM_DATABASE_URL 格式非法",
            ) from exc
        if (
            url.drivername not in {"postgresql", "postgresql+psycopg2"}
            or not url.database
            or not url.username
            or not url.host
            or (set(url.query) - _ALLOWED_URL_QUERY_KEYS)
        ):
            raise InpatientRosterConfigurationError(
                "invalid_inpatient_cdm_url",
                "INPATIENT_CDM_DATABASE_URL 必须为合法 PostgreSQL 只读连接串",
            )
        if url.database.lower() in _FORBIDDEN_DATABASE_NAMES or url.database != expected_db:
            raise InpatientRosterConfigurationError(
                "inpatient_cdm_database_mismatch",
                f"独立在院连接目标库({url.database})与约定库({expected_db})不一致",
            )
        if config.pgpassfile and url.password:
            raise InpatientRosterConfigurationError(
                "inpatient_cdm_inline_password_forbidden",
                "配置 INPATIENT_CDM_PGPASSFILE 时禁止在 URL 中内联口令",
            )

    try:
        return create_engine(
            url,
            connect_args=connect_args,
            pool_size=config.pool_size,
            max_overflow=config.max_overflow,
            pool_timeout=5,
            pool_pre_ping=True,
            pool_recycle=1800,
            echo=False,
            hide_parameters=True,
            execution_options={"postgresql_readonly": True},
        )
    except InpatientRosterAdapterError:
        raise
    except Exception as exc:
        raise InpatientRosterConfigurationError(
            "inpatient_cdm_engine_init_failed",
            "独立在院只读连接池初始化失败",
        ) from exc


def _verify_and_sanitize_frozen_snapshot(
    *,
    batch_id: Any,
    cutoff_row: Any,
    observed_at_row: Any,
    sha256_row: Any,
    snapshot_raw: Any,
    requested_cutoff: datetime,
    expected_source_id: Optional[str] = None,
) -> dict[str, Any]:
    """按 ``READ_CONTRACT.md`` 逐项校验封存行完整性并清洗消费视图（只消费 rows，隔离 observation_only）。"""
    batch_id_str = str(batch_id or "").strip()
    if not batch_id_str:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_missing_batch_id",
            "在院底册封存行缺少 batch_id",
        )

    row_cutoff = _parse_aware_shanghai(cutoff_row, field_name="cutoff")
    if row_cutoff != requested_cutoff:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_cutoff_mismatch",
            f"封存快照 cutoff({row_cutoff.isoformat()}) 与请求午夜({requested_cutoff.isoformat()})不一致",
        )

    observed_at = _parse_aware_shanghai(observed_at_row, field_name="observed_at")
    if observed_at > row_cutoff:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_future_observation",
            "封存快照 observed_at 晚于 cutoff，拒绝消费",
        )

    if isinstance(snapshot_raw, str):
        try:
            snapshot_obj = json.loads(snapshot_raw)
        except ValueError as exc:
            raise InpatientRosterIntegrityError(
                "inpatient_roster_invalid_json",
                "封存快照 snapshot 非合法 JSON 对象",
            ) from exc
    elif isinstance(snapshot_raw, Mapping):
        snapshot_obj = dict(snapshot_raw)
    else:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_invalid_snapshot",
            "封存快照 snapshot 必须为 JSON 对象",
        )

    expected_sha = str(sha256_row or "").strip().lower()
    if len(expected_sha) != 64:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_invalid_sha256",
            "封存快照缺少合法 64 位 SHA-256 摘要",
        )
    actual_sha = sha256_hex(canonical_json(snapshot_obj)).lower()
    if actual_sha != expected_sha:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_sha256_mismatch",
            "在院底册封存快照 SHA-256 校验不一致，已拒绝消费",
        )

    if str(snapshot_obj.get("contract") or "").strip() != EXPECTED_ROSTER_CONTRACT:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_contract_mismatch",
            f"在院底册合同版本不匹配（期望 {EXPECTED_ROSTER_CONTRACT}）",
        )

    snap_batch_id = str(snapshot_obj.get("batch_id") or "").strip()
    if snap_batch_id and snap_batch_id != batch_id_str:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_batch_id_mismatch",
            "封存行 batch_id 与 snapshot.batch_id 不一致",
        )

    snap_as_of = _parse_aware_shanghai(snapshot_obj.get("as_of"), field_name="snapshot.as_of")
    if snap_as_of != row_cutoff:
        raise InpatientRosterIntegrityError(
            "inpatient_roster_as_of_mismatch",
            "封存快照 snapshot.as_of 与 cutoff 不一致",
        )

    snap_observed_raw = snapshot_obj.get("observed_at")
    if snap_observed_raw is not None:
        snap_observed = _parse_aware_shanghai(snap_observed_raw, field_name="snapshot.observed_at")
        if snap_observed != observed_at:
            raise InpatientRosterIntegrityError(
                "inpatient_roster_observed_at_mismatch",
                "封存行 observed_at 与 snapshot.observed_at 不一致",
            )

    raw_rows = snapshot_obj.get("rows")
    if not isinstance(raw_rows, list):
        raise InpatientRosterIntegrityError(
            "inpatient_roster_rows_invalid",
            "封存快照缺少合法 rows 数组",
        )

    snap_source_id = str(snapshot_obj.get("source_id") or "").strip() or (
        expected_source_id or DEFAULT_INPATIENT_SOURCE_ID
    )
    top_trial_only = snapshot_obj.get("trial_only") is True
    top_official_eligible = snapshot_obj.get("official_eligible")
    force_non_official = top_trial_only or (top_official_eligible is False)

    sanitized_rows: list[dict[str, Any]] = []
    seen_natives: set[tuple[str, str, str]] = set()
    for raw_row in raw_rows:
        if not isinstance(raw_row, Mapping):
            raise InpatientRosterIntegrityError(
                "inpatient_roster_row_invalid",
                "封存快照 rows 包含非对象元素",
            )
        row_copy = dict(raw_row)
        native_raw = row_copy.get("native")
        if (
            not isinstance(native_raw, list)
            or len(native_raw) != 3
            or not all(isinstance(part, str) and part and part.strip() == part for part in native_raw)
        ):
            raise InpatientRosterIntegrityError(
                "inpatient_roster_invalid_native",
                "封存快照行缺少合法三键 native 标识",
            )
        native_tuple = (native_raw[0], native_raw[1], native_raw[2])
        tri = (
            str(row_copy.get("institute_id") or "").strip(),
            str(row_copy.get("patient_id") or "").strip(),
            str(row_copy.get("visit_id") or "").strip(),
        )
        if tri != native_tuple:
            raise InpatientRosterIntegrityError(
                "inpatient_roster_identity_mismatch",
                "封存快照行业务三键与 native 不一致",
            )
        if native_tuple in seen_natives:
            raise InpatientRosterIntegrityError(
                "inpatient_roster_duplicate_native",
                "封存快照存在重复三键病例",
            )
        seen_natives.add(native_tuple)

        # 纵深防御：逐条核验每份材料的 native、data 身份三键、R3 入院结构化契约与全微秒截断边界
        seen_admission_doc_ids: set[str] = set()
        raw_excluded = row_copy.get("excluded")
        if raw_excluded is not None and not isinstance(raw_excluded, list):
            raise InpatientRosterIntegrityError(
                "inpatient_roster_excluded_invalid",
                "封存快照行 excluded 非数组结构",
            )
        for container_key in ("materials", "content_only_materials"):
            mat_list = row_copy.get(container_key)
            if mat_list is None:
                continue
            if not isinstance(mat_list, list):
                raise InpatientRosterIntegrityError(
                    "inpatient_roster_materials_invalid",
                    f"封存快照行 {container_key} 非数组结构",
                )
            for mat in mat_list:
                if not isinstance(mat, Mapping):
                    raise InpatientRosterIntegrityError(
                        "inpatient_roster_material_invalid",
                        "封存快照材料项非对象结构",
                    )
                mat_native = mat.get("native")
                if (
                    not isinstance(mat_native, list)
                    or len(mat_native) != 3
                    or tuple(mat_native) != native_tuple
                ):
                    raise InpatientRosterIntegrityError(
                        "inpatient_roster_cross_patient_material",
                        "封存快照材料 native 与所属病例三键不一致，疑似跨患者串用，已拒绝消费",
                    )
                mat_kind = str(mat.get("kind") or "").strip()
                mat_key = str(mat.get("key") or "").strip()
                mat_data = mat.get("data")
                if isinstance(mat_data, Mapping):
                    for id_idx, id_col in enumerate(("institute_id", "patient_id", "visit_id")):
                        if id_col in mat_data and mat_data[id_col] is not None:
                            if str(mat_data[id_col]).strip() != native_tuple[id_idx]:
                                raise InpatientRosterIntegrityError(
                                    "inpatient_roster_cross_patient_material",
                                    "封存快照材料正文身份字段与所属病例三键不一致，已拒绝消费",
                                )
                    for st_col in ("document_status", "documentstatus", "record_status"):
                        if st_col in mat_data and mat_data[st_col] is not None:
                            st_val = mat_data[st_col]
                            if not isinstance(st_val, str) or is_explicitly_invalid_document_status(st_val):
                                raise InpatientRosterIntegrityError(
                                    "inpatient_roster_invalid_document_status",
                                    f"封存快照材料包含明确无效状态（{st_col}），已拒绝消费",
                                )
                    if mat_kind == "admission_record":
                        doc_id_raw = mat_data.get("document_id")
                        doc_id_str = ""
                        if doc_id_raw is not None:
                            if isinstance(doc_id_raw, bool) or not isinstance(doc_id_raw, str) or not doc_id_raw.strip():
                                raise InpatientRosterIntegrityError(
                                    "inpatient_roster_invalid_document_id",
                                    "入院记录缺少合法完整 document_id",
                                )
                            doc_id_str = doc_id_raw.strip()
                            if mat_key.startswith("admission_record/") and mat_key[len("admission_record/"):] != doc_id_str:
                                raise InpatientRosterIntegrityError(
                                    "inpatient_roster_document_id_mismatch",
                                    "入院记录 key 与完整 document_id 不一致，已拒绝消费",
                                )
                            if doc_id_str in seen_admission_doc_ids:
                                raise InpatientRosterIntegrityError(
                                    "inpatient_roster_duplicate_document_id",
                                    "同一住院存在重复 document_id 的入院记录，已拒绝消费",
                                )
                            seen_admission_doc_ids.add(doc_id_str)
                        origin_raw = mat_data.get("content_origin")
                        if origin_raw is not None and str(origin_raw).strip() not in {"original", "structured"}:
                            raise InpatientRosterIntegrityError(
                                "inpatient_roster_invalid_content_origin",
                                "入院记录 content_origin 非法",
                            )
                        sections_raw = mat_data.get("sections")
                        if sections_raw is not None:
                            if not isinstance(sections_raw, Mapping):
                                raise InpatientRosterIntegrityError(
                                    "inpatient_roster_invalid_sections",
                                    "入院记录 sections 非对象结构",
                                )
                            for sec_k, sec_v in sections_raw.items():
                                if sec_v is not None and not isinstance(sec_v, str):
                                    raise InpatientRosterIntegrityError(
                                        "inpatient_roster_invalid_sections",
                                        f"入院记录章节 {sec_k} 值类型非法",
                                    )
                                if (
                                    sec_k in ADMISSION_R3_SECTION_FIELDS
                                    and isinstance(sec_v, str)
                                    and sec_v.strip()
                                    and isinstance(mat_data.get(sec_k), str)
                                    and mat_data[sec_k].strip()
                                    and mat_data[sec_k].strip() != sec_v.strip()
                                ):
                                    raise InpatientRosterIntegrityError(
                                        "inpatient_roster_section_conflict",
                                        f"入院记录章节 {sec_k} 与顶层字段冲突，已拒绝消费",
                                    )
                        diagnoses_raw = mat_data.get("diagnoses")
                        if diagnoses_raw is not None:
                            if not isinstance(diagnoses_raw, list):
                                raise InpatientRosterIntegrityError(
                                    "inpatient_roster_invalid_diagnoses",
                                    "入院记录 diagnoses 非数组结构",
                                )
                            seen_dx_in_doc: set[tuple[str, str]] = set()
                            for dx in diagnoses_raw:
                                if not isinstance(dx, Mapping):
                                    raise InpatientRosterIntegrityError(
                                        "inpatient_roster_invalid_diagnoses",
                                        "入院记录 diagnoses 子项非对象结构",
                                    )
                                dx_table = str(dx.get("source_table") or "").strip()
                                dx_id_raw = dx.get("diagnosis_id")
                                if (
                                    not dx_table
                                    or dx_id_raw is None
                                    or isinstance(dx_id_raw, bool)
                                    or not str(dx_id_raw).strip()
                                ):
                                    raise InpatientRosterIntegrityError(
                                        "inpatient_roster_invalid_diagnoses",
                                        "入院诊断子项缺少 source_table 或 diagnosis_id",
                                    )
                                dx_key = (dx_table, str(dx_id_raw).strip())
                                if dx_key in seen_dx_in_doc:
                                    raise InpatientRosterIntegrityError(
                                        "inpatient_roster_duplicate_diagnosis",
                                        "同一入院文书内存在重复诊断子项，已拒绝消费",
                                    )
                                seen_dx_in_doc.add(dx_key)
                                for id_idx, id_col in enumerate(("institute_id", "patient_id", "visit_id")):
                                    if id_col in dx and dx[id_col] is not None:
                                        if str(dx[id_col]).strip() != native_tuple[id_idx]:
                                            raise InpatientRosterIntegrityError(
                                                "inpatient_roster_cross_patient_material",
                                                "入院诊断子项身份字段与所属病例三键不一致，已拒绝消费",
                                            )
                                if doc_id_str and dx.get("document_id") is not None:
                                    if str(dx.get("document_id")).strip() != doc_id_str:
                                        raise InpatientRosterIntegrityError(
                                            "inpatient_roster_cross_document_diagnosis",
                                            "入院诊断子项 document_id 与所属入院文书不一致，已拒绝消费",
                                        )
                                dx_del = dx.get("is_deleted")
                                if dx_del is True or str(dx_del or "").strip().lower() in {"1", "true", "yes"}:
                                    raise InpatientRosterIntegrityError(
                                        "inpatient_roster_deleted_diagnosis",
                                        "入院诊断子项标记已删除，已拒绝消费",
                                    )
                                for dx_st_col in ("document_status", "documentstatus", "record_status"):
                                    if dx_st_col in dx and dx[dx_st_col] is not None:
                                        dx_st_val = dx[dx_st_col]
                                        if not isinstance(dx_st_val, str) or is_explicitly_invalid_document_status(dx_st_val):
                                            raise InpatientRosterIntegrityError(
                                                "inpatient_roster_invalid_document_status",
                                                "入院诊断子项包含无效状态，已拒绝消费",
                                            )
                                for dx_ts_col in ("last_modified_time", "observed_at"):
                                    dx_ts = dx.get(dx_ts_col)
                                    if dx_ts is not None and str(dx_ts).strip():
                                        if _parse_aware_shanghai(dx_ts, field_name=f"diagnosis.{dx_ts_col}") > row_cutoff:
                                            raise InpatientRosterIntegrityError(
                                                "inpatient_roster_future_material",
                                                f"入院诊断子项包含晚于午夜截止的未来时间（{dx_ts_col}），已拒绝消费",
                                            )
                for ts_col in ("seen", "seen_exact", "at", "modified_at", "updated_at"):
                    ts_val = mat.get(ts_col)
                    if ts_val is not None and str(ts_val).strip():
                        parsed_ts = _parse_aware_shanghai(ts_val, field_name=f"material.{ts_col}")
                        if parsed_ts > row_cutoff:
                            raise InpatientRosterIntegrityError(
                                "inpatient_roster_future_material",
                                f"封存快照包含晚于午夜截止的未来材料（{ts_col}），已拒绝消费",
                            )

        # 合同红线：trial_only=true / official_eligible=false 时禁止进入正式在院统计队列
        row_official_eligible = row_copy.get("official_eligible")
        if force_non_official or row_official_eligible is False:
            if row_copy.get("verified_inpatient") is True or str(row_copy.get("status") or "").strip().upper() == "VERIFIED":
                raise InpatientRosterIntegrityError(
                    "inpatient_roster_official_flag_conflict",
                    "封存快照声明非正式试评但包含 VERIFIED 正式在院标记，已拒绝消费",
                )
            row_copy["verified_inpatient"] = False
            row_copy["official_eligible"] = False
            row_copy["is_trial"] = True
        # 身份已核验不能证明资料齐全。只在业务投影降为试评，保留原始封存行及摘要。
        if row_copy.get("verified_inpatient") is True and str(row_copy.get("status") or "").strip().upper() == "VERIFIED":
            coverage = row_copy.get("coverage")
            if not isinstance(coverage, Mapping) or not all(
                isinstance(coverage.get(source), Mapping)
                and coverage[source].get("completeness") == "complete"
                for source in ("clinical", "cache")
            ):
                row_copy.update(
                    status="HIGH", verified_inpatient=False, official_eligible=False,
                    is_trial=True, trial_only=True,
                )
        row_copy.setdefault("source_id", snap_source_id)
        sanitized_rows.append(row_copy)

    obs_only = snapshot_obj.get("observation_only")
    observation_only_count = len(obs_only) if isinstance(obs_only, Sequence) and not isinstance(obs_only, (str, bytes)) else 0

    return {
        "contract": EXPECTED_ROSTER_CONTRACT,
        "guard_revision": snapshot_obj.get("guard_revision"),
        "source_id": snap_source_id,
        "batch_id": batch_id_str,
        "cutoff": row_cutoff.isoformat(timespec="seconds"),
        "as_of": row_cutoff.isoformat(timespec="seconds"),
        "observed_at": observed_at.isoformat(),
        "sha256": actual_sha,
        "trial_only": bool(top_trial_only or force_non_official),
        "official_eligible": False if force_non_official else bool(top_official_eligible is True),
        "observation_only_count": observation_only_count,
        "rows": sanitized_rows,
    }


class InpatientRosterAdapter:
    """独立在院数据库（``medqc_inpatient_cdm``）只读适配器，直接实现 ``running_roster_reader`` 合同。"""

    is_inpatient_roster_adapter: bool = True

    def __init__(
        self,
        config: InpatientRosterAdapterConfig,
        *,
        engine: Optional[Engine] = None,
    ) -> None:
        self.config = config
        self._engine: Engine = engine if engine is not None else _build_readonly_engine(config)
        self._owns_engine = engine is None
        self._expected_database = _validate_expected_database(config.expected_database)
        self._source_id = str(config.source_id or DEFAULT_INPATIENT_SOURCE_ID).strip() or DEFAULT_INPATIENT_SOURCE_ID

    @property
    def source_id(self) -> str:
        return self._source_id

    def dispose(self) -> None:
        if self._owns_engine and self._engine is not None:
            try:
                self._engine.dispose()
            except Exception:
                logger.warning("关闭独立在院数据库只读连接池失败", exc_info=True)

    def _assert_session_identity(self, conn: Any) -> dict[str, Any]:
        """核实当前只读连接目标库、只读事务属性及可选身份钉扎，防止错连出院库或业务库。"""
        row = conn.execute(
            text(
                "SELECT current_database(), "
                "       (SELECT oid::text FROM pg_database WHERE datname = current_database()), "
                "       host(inet_server_addr()), "
                "       inet_server_port(), "
                "       current_user, "
                "       current_setting('transaction_read_only')"
            )
        ).first()
        if row is None:
            raise InpatientRosterUnavailableError(
                "inpatient_roster_identity_probe_failed",
                "独立在院数据库连接身份探活失败",
            )
        db_name, db_oid, host_ip, port_num, current_user, tx_ro = (
            str(row[0] or ""),
            str(row[1] or ""),
            str(row[2] or ""),
            int(row[3]) if row[3] is not None else None,
            str(row[4] or ""),
            str(row[5] or "").lower(),
        )
        if db_name != self._expected_database or db_name.lower() in _FORBIDDEN_DATABASE_NAMES:
            raise InpatientRosterConfigurationError(
                "inpatient_cdm_wrong_database",
                f"独立在院适配器拒绝连接非目标库: {db_name}",
            )
        if tx_ro != "on":
            raise InpatientRosterConfigurationError(
                "inpatient_cdm_not_readonly",
                "独立在院连接未处于只读事务模式，已拒绝访问",
            )
        if self.config.expected_host and host_ip != self.config.expected_host:
            raise InpatientRosterConfigurationError(
                "inpatient_cdm_host_mismatch",
                "独立在院数据库主机地址与预期不一致",
            )
        if self.config.expected_port is not None and port_num != self.config.expected_port:
            raise InpatientRosterConfigurationError(
                "inpatient_cdm_port_mismatch",
                "独立在院数据库端口与预期不一致",
            )
        if self.config.expected_user and current_user != self.config.expected_user:
            raise InpatientRosterConfigurationError(
                "inpatient_cdm_user_mismatch",
                "独立在院数据库只读账号与预期不一致",
            )
        if self.config.expected_oid and db_oid != self.config.expected_oid:
            raise InpatientRosterConfigurationError(
                "inpatient_cdm_oid_mismatch",
                "独立在院数据库 OID 与预期不一致",
            )
        return {
            "database": db_name,
            "oid": db_oid,
            "host": host_ip,
            "port": port_num,
            "user": current_user,
            "read_only": tx_ro == "on",
        }

    def read_frozen_snapshot(
        self,
        evaluation_cutoff: Any = None,
        *,
        ref: Optional[CaseRef] = None,
        expected_batch_id: Optional[str] = None,
        expected_sha256: Optional[str] = None,
    ) -> dict[str, Any]:
        """按医院本地 +08:00 午夜读取并验真 ``ward.clinical_roster_v1`` 唯一封存行。"""
        cutoff_dt = parse_hospital_midnight(evaluation_cutoff)
        try:
            with self._engine.connect() as conn:
                with conn.begin():
                    self._assert_session_identity(conn)
                    row = conn.execute(
                        text(
                            "SELECT batch_id, cutoff, observed_at, sha256, snapshot "
                            "FROM ward.clinical_roster_v1 "
                            "WHERE cutoff = :cutoff"
                        ),
                        {"cutoff": cutoff_dt},
                    ).first()
        except InpatientRosterAdapterError:
            raise
        except Exception as exc:
            logger.warning(
                "独立在院数据库 ward.clinical_roster_v1 读取失败 cutoff=%s err=%s",
                cutoff_dt.isoformat(),
                type(exc).__name__,
            )
            raise InpatientRosterUnavailableError(
                "inpatient_roster_query_failed",
                "独立在院数据源读取失败，未回退出院库",
            ) from exc

        if row is None:
            raise InpatientRosterUnavailableError(
                "inpatient_roster_no_frozen_snapshot",
                f"指定午夜截面（{cutoff_dt.isoformat(timespec='seconds')}）尚无已封存在院底册快照，不能按零患者处理",
                retryable=True,
            )

        verified = _verify_and_sanitize_frozen_snapshot(
            batch_id=row[0],
            cutoff_row=row[1],
            observed_at_row=row[2],
            sha256_row=row[3],
            snapshot_raw=row[4],
            requested_cutoff=cutoff_dt,
            expected_source_id=self._source_id,
        )

        if expected_batch_id and verified["batch_id"] != str(expected_batch_id).strip():
            raise InpatientRosterIntegrityError(
                "inpatient_roster_batch_drift",
                "复读封存快照 batch_id 与任务接纳批次不一致，拒绝继续执行",
            )
        if expected_sha256 and verified["sha256"] != str(expected_sha256).strip().lower():
            raise InpatientRosterIntegrityError(
                "inpatient_roster_sha256_drift",
                "复读封存快照 SHA-256 与任务接纳摘要不一致，拒绝继续执行",
            )

        if ref is not None:
            target = (ref.institute_id, ref.patient_id, ref.visit_id)
            matched = [
                r
                for r in verified["rows"]
                if (r.get("institute_id"), r.get("patient_id"), r.get("visit_id")) == target
            ]
            return {
                **verified,
                "rows": matched,
            }
        return verified

    def probe_availability(self, evaluation_cutoff: Any = None) -> dict[str, Any]:
        """探活独立在院数据库与指定午夜封存快照可用性，供凌晨调度与工作台状态展示使用。"""
        cutoff_dt = parse_hospital_midnight(evaluation_cutoff)
        snapshot = self.read_frozen_snapshot(cutoff_dt)
        return {
            "available": True,
            "source_id": snapshot["source_id"],
            "batch_id": snapshot["batch_id"],
            "cutoff": snapshot["cutoff"],
            "observed_at": snapshot["observed_at"],
            "sha256": snapshot["sha256"],
            "trial_only": snapshot["trial_only"],
            "official_eligible": snapshot["official_eligible"],
            "row_count": len(snapshot["rows"]),
            "observation_only_count": snapshot["observation_only_count"],
        }

    def list_institutes_and_departments(
        self,
        *,
        evaluation_cutoff: Any = None,
        institute_id: Optional[str] = None,
    ) -> dict[str, list[str]]:
        """供运行质控定时计划选项只读获取机构与科室候选，不回退出院 CDM。"""
        snapshot = self.read_frozen_snapshot(evaluation_cutoff)
        institutes = sorted(
            {
                str(row.get("institute_id") or "").strip()
                for row in snapshot["rows"]
                if str(row.get("institute_id") or "").strip()
            }
        )
        departments = sorted(
            {
                str(row.get("department") or "").strip()
                for row in snapshot["rows"]
                if str(row.get("department") or "").strip()
                and (not institute_id or str(row.get("institute_id") or "").strip() == institute_id)
            }
        )
        return {
            "institutes": institutes,
            "departments": departments,
        }

    def __call__(
        self,
        source_id: Optional[str] = None,
        ref: Optional[CaseRef] = None,
        evaluation_cutoff: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """兼容既有 ``running_roster_reader(source_id, ref, evaluation_cutoff=...)`` 调用签名。"""
        cutoff_arg = evaluation_cutoff if evaluation_cutoff is not None else kwargs.get("as_of")
        return self.read_frozen_snapshot(
            cutoff_arg,
            ref=ref,
            expected_batch_id=kwargs.get("expected_batch_id"),
            expected_sha256=kwargs.get("expected_sha256"),
        )


# ---- 进程级唯一权威注册槽（Web 与独立 Worker 共用） ----
_ADAPTER_LOCK = RLock()
_REGISTERED_ADAPTER: Optional[InpatientRosterAdapter] = None


def get_registered_inpatient_roster_adapter() -> Optional[InpatientRosterAdapter]:
    with _ADAPTER_LOCK:
        return _REGISTERED_ADAPTER


def set_registered_inpatient_roster_adapter(adapter: Optional[InpatientRosterAdapter]) -> None:
    global _REGISTERED_ADAPTER
    with _ADAPTER_LOCK:
        _REGISTERED_ADAPTER = adapter


def is_inpatient_roster_adapter_enabled() -> bool:
    adapter = get_registered_inpatient_roster_adapter()
    if adapter is not None:
        return True
    try:
        return InpatientRosterAdapterConfig.from_env().enabled
    except InpatientRosterAdapterError:
        return True


def configure_inpatient_roster_adapter_from_env(
    env: Optional[Mapping[str, str]] = None,
) -> Optional[InpatientRosterAdapter]:
    """根据环境变量创建并注册正式只读适配器；未启用时返回 None，配置非法时显式抛出异常。"""
    cfg = InpatientRosterAdapterConfig.from_env(env)
    if not cfg.enabled:
        return None
    adapter = InpatientRosterAdapter(cfg)
    with _ADAPTER_LOCK:
        old = _REGISTERED_ADAPTER
        _set_adapter = adapter
        set_registered_inpatient_roster_adapter(_set_adapter)
    if old is not None and old is not adapter:
        old.dispose()
    logger.info(
        "独立在院数据源只读适配器已注册 database=%s source_id=%s",
        cfg.expected_database,
        adapter.source_id,
    )
    return adapter


def register_inpatient_roster_adapter(app: Any) -> Optional[InpatientRosterAdapter]:
    """在 FastAPI 应用启动时注册独立在院只读适配器到 ``app.state.running_roster_reader``。"""
    existing = getattr(app.state, "running_roster_reader", None)
    if isinstance(existing, InpatientRosterAdapter):
        set_registered_inpatient_roster_adapter(existing)
        return existing
    if existing is not None:
        # 测试环境显式注入了定制 reader，不覆盖
        return None
    adapter = configure_inpatient_roster_adapter_from_env()
    if adapter is not None:
        app.state.running_roster_reader = adapter
        app.state.inpatient_roster_adapter = adapter
    return adapter


def get_effective_running_roster_reader(request: Any = None) -> Any:
    """获取当前生效的运行质控在院底册读取器（优先应用显式注入，其次进程级正式适配器）。"""
    if request is not None:
        scope = getattr(request, "scope", None)
        if isinstance(scope, Mapping):
            app_obj = scope.get("app")
        else:
            try:
                app_obj = getattr(request, "app", None)
            except KeyError:
                app_obj = None
        state = getattr(app_obj, "state", None) if app_obj is not None else None
        reader = getattr(state, "running_roster_reader", None) if state is not None else None
        if reader is not None:
            return reader
    return get_registered_inpatient_roster_adapter()


def get_active_inpatient_roster_adapter(request: Any = None) -> Optional[InpatientRosterAdapter]:
    """仅当当前生效的读取器为独立在院库正式只读适配器时返回该实例。"""
    reader = get_effective_running_roster_reader(request)
    if isinstance(reader, InpatientRosterAdapter) or getattr(reader, "is_inpatient_roster_adapter", False):
        return reader  # type: ignore[return-value]
    return None


def resolve_running_qc_source_id(
    request: Any = None,
    explicit_source_id: Optional[str] = None,
) -> str:
    """运行病历质控统一数据源解析：启用独立在院适配器时强制与出院 CDM 解耦隔离。"""
    from fastapi import HTTPException
    from .ward_assistant.access import resolve_request_clinical_source_id

    adapter = get_active_inpatient_roster_adapter(request)
    if adapter is not None:
        adapter_source_id = str(getattr(adapter, "source_id", DEFAULT_INPATIENT_SOURCE_ID) or DEFAULT_INPATIENT_SOURCE_ID).strip().lower()
        explicit_clean = str(explicit_source_id or "").strip().lower()
        # 前端全局拦截器会为所有页面携带出院库默认源（independent_cdm / legacy_pg），
        # 运行质控在独立在院适配器模式下统一收口至在院专属 source_id，绝不混用出院库标识；
        # 若显式传入其他未知来源，仍 fail-closed 422 拒绝。
        if explicit_clean and explicit_clean not in {"default", "independent_cdm", "legacy_pg", adapter_source_id}:
            raise HTTPException(
                status_code=422,
                detail=f"运行病历质控已绑定独立在院数据源（{adapter_source_id}），禁止跨源请求 {explicit_clean}",
            )
        return adapter_source_id
    return resolve_request_clinical_source_id(request, explicit_source_id)


def close_inpatient_roster_adapter(app: Any = None) -> None:
    """应用关闭时释放独立在院只读连接池。"""
    adapter = None
    with _ADAPTER_LOCK:
        adapter = _REGISTERED_ADAPTER
        set_registered_inpatient_roster_adapter(None)
    if app is not None:
        app_adapter = getattr(app.state, "inpatient_roster_adapter", None)
        if isinstance(app_adapter, InpatientRosterAdapter) and app_adapter is not adapter:
            app_adapter.dispose()
        if hasattr(app.state, "inpatient_roster_adapter"):
            app.state.inpatient_roster_adapter = None
        if isinstance(getattr(app.state, "running_roster_reader", None), InpatientRosterAdapter):
            app.state.running_roster_reader = None
    if adapter is not None:
        adapter.dispose()


__all__ = [
    "DEFAULT_INPATIENT_DATABASE",
    "DEFAULT_INPATIENT_SOURCE_ID",
    "EXPECTED_ROSTER_CONTRACT",
    "InpatientRosterAdapter",
    "InpatientRosterAdapterConfig",
    "InpatientRosterAdapterError",
    "InpatientRosterConfigurationError",
    "InpatientRosterCutoffError",
    "InpatientRosterIntegrityError",
    "InpatientRosterUnavailableError",
    "canonical_json",
    "close_inpatient_roster_adapter",
    "configure_inpatient_roster_adapter_from_env",
    "get_active_inpatient_roster_adapter",
    "get_effective_running_roster_reader",
    "get_registered_inpatient_roster_adapter",
    "is_inpatient_roster_adapter_enabled",
    "parse_hospital_midnight",
    "register_inpatient_roster_adapter",
    "resolve_running_qc_source_id",
    "set_registered_inpatient_roster_adapter",
    "sha256_hex",
]

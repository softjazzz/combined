from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import Boolean, String, and_, asc, cast, desc, exists, func, nullslast, or_, tuple_
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, load_only
from sqlalchemy.sql.expression import FunctionElement

from .values import _safe_text
from ...database.models.cdm import (
    AdmissionRecord,
    DeathRecord,
    DischargeRecord,
    HospitalizationStatusProjection,
    InpatRegistration,
    MedicalRecordFrontpage,
)
from ..case_identity import CaseRef, CaseRefInput, normalize_case_refs
from ..discharge_time import select_discharge_time
from ..clinical_scene_admission import resolve_scene
from ..luxian_0609.clinical_material_policy import is_valid_admission_record_content
from ..validation_material_source import is_explicitly_invalid_document_status

CUSTOMER_TEST_INSTITUTE_ID = "CUSTOMER_TEST"
CUSTOMER_TEST_VISIT_PREFIX = "CUSTOMER_TEST_"
_RECORD_REF_BATCH_SIZE = 200
_FRONTPAGE_METADATA_COLUMNS = (
    MedicalRecordFrontpage.institute_id,
    MedicalRecordFrontpage.patient_id,
    MedicalRecordFrontpage.visit_id,
    MedicalRecordFrontpage.name,
    MedicalRecordFrontpage.mr_no,
    MedicalRecordFrontpage.inpat_no,
    MedicalRecordFrontpage.discharge_dept_name,
    MedicalRecordFrontpage.admission_dept_name,
    MedicalRecordFrontpage.attending_physician_sign,
    MedicalRecordFrontpage.admission_datetime,
    MedicalRecordFrontpage.discharge_datetime,
)
_UNTRUSTED_PROJECTION_SOURCES = frozenset(
    {"", "inpat_registration", "mr", "source_scope_unmatched"}
)
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _shanghai_today() -> date:
    return datetime.now(_SHANGHAI_TZ).date()


def _parse_cutoff_bounds(raw: Optional[str]) -> tuple[Optional[datetime], Optional[datetime]]:
    """解析运行质控冻结截止时刻，返回 ``(cutoff_utc, cutoff_local)``。"""
    text = _safe_text(raw)
    if not text:
        return None, None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_SHANGHAI_TZ)
    return dt.astimezone(timezone.utc), dt.astimezone(_SHANGHAI_TZ)


def _value_after_running_cutoff(
    value: Any,
    cutoff_utc: Optional[datetime],
    cutoff_local: Optional[datetime],
) -> bool:
    if cutoff_utc is None or cutoff_local is None or value in (None, ""):
        return False
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=_SHANGHAI_TZ)
        return dt.astimezone(timezone.utc) > cutoff_utc
    if isinstance(value, date):
        return value > cutoff_local.date()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_SHANGHAI_TZ)
            return dt.astimezone(timezone.utc) > cutoff_utc
        except ValueError:
            parsed_day = _as_date(text)
            if parsed_day is not None:
                return parsed_day > cutoff_local.date()
    return False


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _frontpage_order_by():
    return (
        nullslast(desc(MedicalRecordFrontpage.discharge_datetime)),
        nullslast(desc(MedicalRecordFrontpage.admission_datetime)),
        asc(MedicalRecordFrontpage.institute_id),
        asc(MedicalRecordFrontpage.patient_id),
        asc(MedicalRecordFrontpage.visit_id),
    )


def _sort_collected_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    ordered = sorted(
        records,
        key=lambda item: (
            _safe_text(item.get("institute_id")),
            _safe_text(item.get("patient_id")),
            _safe_text(item.get("visit_id")),
        ),
    )
    ordered.sort(
        key=lambda item: (
            bool(_safe_text(item.get("discharge_datetime"))),
            _safe_text(item.get("discharge_datetime")),
            bool(_safe_text(item.get("admission_datetime"))),
            _safe_text(item.get("admission_datetime")),
        ),
        reverse=True,
    )
    return ordered


class _IsIsoDateText(FunctionElement):
    """可移植 YYYY-MM-DD 格式校验：兼容 PostgreSQL 正则与 SQLite GLOB，空串/脏值不报错。"""

    type = Boolean()
    inherit_cache = True


@compiles(_IsIsoDateText, "postgresql")
def _compile_is_iso_date_pg(element: _IsIsoDateText, compiler: Any, **kw: Any) -> str:
    compiled = compiler.process(element.clauses, **kw)
    return f"({compiled} ~ '^[0-9]{{4}}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$')"


@compiles(_IsIsoDateText, "sqlite")
def _compile_is_iso_date_sqlite(element: _IsIsoDateText, compiler: Any, **kw: Any) -> str:
    compiled = compiler.process(element.clauses, **kw)
    return (
        f"({compiled} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' "
        f"AND substr({compiled}, 6, 2) BETWEEN '01' AND '12' "
        f"AND substr({compiled}, 9, 2) BETWEEN '01' AND '31')"
    )


@compiles(_IsIsoDateText)
def _compile_is_iso_date_default(element: _IsIsoDateText, compiler: Any, **kw: Any) -> str:
    compiled = compiler.process(element.clauses, **kw)
    return f"({compiled} LIKE '____-__-__')"


def _is_fresh_projection_timestamp(verified_at: Any, *, max_age_hours: int = 24) -> bool:
    if verified_at is None:
        return False
    if isinstance(verified_at, str):
        try:
            verified_at = datetime.fromisoformat(verified_at.strip())
        except ValueError:
            return False
    if not isinstance(verified_at, datetime):
        return False
    if verified_at.tzinfo is not None:
        delta = datetime.now(timezone.utc) - verified_at.astimezone(timezone.utc)
        return timedelta(hours=-1) <= delta <= timedelta(hours=max_age_hours)
    now_local = datetime.now()
    now_hospital = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
    return any(
        timedelta(hours=-1) <= (ref_now - verified_at) <= timedelta(hours=max_age_hours)
        for ref_now in (now_local, now_hospital)
    )


def _resolve_verified_projection_status(projection_row: Any) -> tuple[str, str, Any]:
    if projection_row is None:
        return "", "", None
    status = _safe_text(getattr(projection_row, "status", None)).lower()
    if status not in {"inpatient", "discharged"}:
        return "", "", None
    source = _safe_text(getattr(projection_row, "source", None))
    if not source or source.lower() in _UNTRUSTED_PROJECTION_SOURCES:
        return "", "", None
    verified_at = getattr(projection_row, "verified_at", None)
    if not _is_fresh_projection_timestamp(verified_at):
        return "", "", None
    return status, source, verified_at


def _should_exclude_customer_test(
    *,
    institute_id: Optional[str] = None,
    include_test_records: bool = False,
    record_refs: Optional[Sequence[CaseRefInput]] = None,
    record_ids: Optional[Sequence[str]] = None,
) -> bool:
    """默认生产查询排除 CUSTOMER_TEST，除非显式指定机构、测试模式或显式测试样本坐标。"""
    if include_test_records:
        return False
    if _safe_text(institute_id) == CUSTOMER_TEST_INSTITUTE_ID:
        return False
    if record_refs:
        normalized = normalize_case_refs(record_refs)
        if any(ref.institute_id == CUSTOMER_TEST_INSTITUTE_ID for ref in normalized):
            return False
    if record_ids and any(_safe_text(rid).startswith(CUSTOMER_TEST_VISIT_PREFIX) for rid in record_ids):
        return False
    return True


def _capture_private_orm_identities(collector: Callable[[str, Any], None] | None, source_key: str, rows: Sequence[Any]) -> None:
    """可选0609回调只消费本次已加载ORM，不新增查询或返回字段。"""
    if collector is None:
        return
    for row in rows:
        source = row[0] if isinstance(row, tuple) or (hasattr(row, "_mapping") and not hasattr(row, "visit_id")) else row
        collector(source_key, source)


def _as_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _to_iso_date(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def _to_iso_datetime(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return value.strip()
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    return str(value).strip()


def _normalize_scope(scope: Optional[str]) -> str:
    normalized = _safe_text(scope, "all").lower()
    if normalized not in {"all", "running", "final"}:
        return "all"
    return normalized


def _normalize_date_field(date_field: Optional[str]) -> str:
    normalized = _safe_text(date_field, "admission").lower()
    if normalized not in {"visit", "admission", "discharge"}:
        return "admission"
    return normalized


def _date_range_condition(column: Any, start: Optional[date], end: Optional[date]):
    if not start and not end:
        return None
    # 避免 PG 上对 varchar 调用 date(varchar) 必 500，同时安全跳过空串/非 YYYY-MM-DD 脏值。
    date_text = func.substr(func.trim(cast(column, String)), 1, 10)
    conditions = [date_text.is_not(None), _IsIsoDateText(date_text)]
    if start:
        conditions.append(date_text >= start.isoformat())
    if end:
        conditions.append(date_text <= end.isoformat())
    return and_(*conditions)


def _record_date_range_condition(
    *,
    date_field: str,
    admission_column: Any,
    discharge_column: Any,
    start: Optional[date],
    end: Optional[date],
):
    if not start and not end:
        return None
    if date_field == "visit":
        return or_(
            _date_range_condition(admission_column, start, end),
            _date_range_condition(discharge_column, start, end),
        )
    return _date_range_condition(
        admission_column if date_field == "admission" else discharge_column,
        start,
        end,
    )


def _record_dates_match_range(
    *,
    date_field: str,
    admission_datetime: Any,
    discharge_datetime: Any,
    start: Optional[date],
    end: Optional[date],
) -> bool:
    if not start and not end:
        return True
    candidates = (
        (admission_datetime, discharge_datetime)
        if date_field == "visit"
        else (admission_datetime,)
        if date_field == "admission"
        else (discharge_datetime,)
    )
    for value in candidates:
        candidate = _as_date(_to_iso_date(value))
        if candidate is None:
            continue
        if start and candidate < start:
            continue
        if end and candidate > end:
            continue
        return True
    return False


@dataclass
class WorkspaceListResult:
    items: List[Dict[str, Any]]
    total: int
    page: int
    page_size: int


class RecordRepository:
    """工作区病历池的唯一只读查询与正文水合实现。"""

    def __init__(self, *, session_factory: Callable[[], Session], _material_schema: str | None = None,
                 frontpage_display: bool = False, include_test_records: bool = False) -> None:
        self._session_factory = session_factory
        self._frontpage_display = frontpage_display
        self._include_test_records = bool(include_test_records)
        if _material_schema:
            from ..validation_material_source import MATERIAL_SCHEMA
            if not MATERIAL_SCHEMA.fullmatch(_material_schema):
                raise ValueError("invalid_material_repository_schema")
        self._material_schema = _material_schema

    def _open_session(self) -> Session:
        """只在本仓库会话绑定CDM来源，避免public影子表遮挡已迁移的业务表。"""
        from ..bundles.assembly import _default_source_schema

        from ...database import clinical_connection
        source_engine = clinical_connection.get_engine() if not self._material_schema else None
        session = Session(source_engine) if source_engine is not None else self._session_factory()
        try:
            if self._material_schema or _default_source_schema() == "cdm":
                # 与同步、Bundle和051的owner一致；不改连接池search_path或ORM元数据。
                # 只影响本次会话的ORM SQL，单模式/SQLite保留原行为；失败不回退public。
                session.connection().execution_options(schema_translate_map={None: self._material_schema or "cdm"})
            return session
        except BaseException:
            session.close()
            raise

    def _raw_case_refs(
        self, session: Session, *, record_ids: Optional[Sequence[str]] = None,
        institute_id: Optional[str] = None, sync_scope: Optional[str] = None,
        include_test_records: bool = False,
        verified_aliases: frozenset[CaseRef] = frozenset(),
    ) -> List[CaseRef]:
        """只从原始住院登记/入院文书发现身份，旧 visit 入口必须唯一。"""
        effective_include_test = bool(include_test_records or self._include_test_records)
        exclude_customer_test = _should_exclude_customer_test(
            institute_id=institute_id,
            include_test_records=effective_include_test,
            record_ids=record_ids,
        )
        refs: set[CaseRef] = set()
        owner_institute = _safe_text(institute_id)
        alias_institutes = {ref.institute_id for ref in verified_aliases}
        for model in (InpatRegistration, AdmissionRecord):
            query = session.query(model.institute_id, model.patient_id, model.visit_id)
            if record_ids:
                query = query.filter(model.visit_id.in_(record_ids))
            if alias_institutes and institute_id:
                # 此处仅读三键；在下方按完整回执键剔除未授权行，再进入正文取材。
                query = query.filter(model.institute_id.in_(alias_institutes | {owner_institute}))
            elif institute_id:
                query = query.filter(model.institute_id == owner_institute)
            elif exclude_customer_test:
                query = query.filter(model.institute_id != CUSTOMER_TEST_INSTITUTE_ID)
            if _safe_text(sync_scope).lower() == "today_inpatient":
                query = query.filter(exists().where(and_(
                    HospitalizationStatusProjection.institute_id == model.institute_id,
                    HospitalizationStatusProjection.patient_id == model.patient_id,
                    HospitalizationStatusProjection.visit_id == model.visit_id,
                    HospitalizationStatusProjection.status == "inpatient",
                    func.date(HospitalizationStatusProjection.verified_at) == _shanghai_today(),
                )))
            for row in query.distinct().all():
                ref = CaseRef(_safe_text(row.institute_id), _safe_text(row.patient_id), _safe_text(row.visit_id))
                if all(ref) and (not verified_aliases or ref.institute_id == owner_institute or ref in verified_aliases):
                    refs.add(ref)
        if record_ids:
            by_visit: Dict[str, set[CaseRef]] = {}
            for ref in refs:
                by_visit.setdefault(ref.visit_id, set()).add(ref)
            if any(len(values) > 1 for values in by_visit.values()):
                raise ValueError("clinical_case_identity_ambiguous_or_missing")
        return sorted(refs)

    def _collect_explicit_anchor_records(
        self, session: Session, *, record_ids: Sequence[str], excluded_record_ids: set[str],
        scope: str, department: Optional[str], doctor: Optional[str], date_field: str,
        start_date: Optional[str], end_date: Optional[str], keyword: Optional[str],
        _private_identity_collector: Callable[[str, Any], None] | None = None,
    ) -> List[Dict[str, Any]]:
        ids = [_safe_text(value) for value in record_ids if _safe_text(value) not in excluded_record_ids]
        refs = self._raw_case_refs(session, record_ids=ids) if ids else []
        return self._collect_explicit_anchor_records_by_refs(
            session, record_refs=refs, excluded_record_refs=set(), scope=scope,
            department=department, doctor=doctor, date_field=date_field,
            start_date=start_date, end_date=end_date, keyword=keyword,
            _private_identity_collector=_private_identity_collector,
        ) if refs else []

    def _collect_explicit_anchor_records_by_refs(
        self,
        session: Session,
        *,
        record_refs: Sequence[CaseRefInput],
        excluded_record_refs: set[CaseRef],
        scope: str,
        department: Optional[str],
        doctor: Optional[str],
        date_field: str,
        start_date: Optional[str],
        end_date: Optional[str],
        keyword: Optional[str],
        running_as_of: Optional[str] = None,
        _metadata_only: bool = False,
        _private_identity_collector: Callable[[str, Any], None] | None = None,
        _load_verified_status: bool = True,
    ) -> List[Dict[str, Any]]:
        """按三坐标读取原始临床执行锚点，禁止按 visit 串病例。"""
        cutoff_utc, cutoff_local = _parse_cutoff_bounds(running_as_of)
        missing_refs = [
            ref for ref in normalize_case_refs(record_refs) if ref not in excluded_record_refs
        ]
        if not missing_refs:
            return []

        def exact_clause(model: Any, batch: Sequence[CaseRef]):
            return tuple_(model.institute_id, model.patient_id, model.visit_id).in_(
                [(ref.institute_id, ref.patient_id, ref.visit_id) for ref in batch]
            )

        def source_rows(model: Any, fields: Sequence[str]):
            rows: List[Any] = []
            for start in range(0, len(missing_refs), _RECORD_REF_BATCH_SIZE):
                batch = missing_refs[start:start + _RECORD_REF_BATCH_SIZE]
                query = session.query(model).filter(exact_clause(model, batch))
                if _metadata_only:
                    # 目录计数/分页只加载元数据；正文仅在选定病例后读取。
                    query = query.options(load_only(*(getattr(model, field) for field in fields)))
                rows.extend(query.all())
            return rows

        discharge_rows = source_rows(DischargeRecord, ("institute_id", "patient_id", "visit_id",
            "dept_name", "discharge_date", "discharge_time", "document_status"))
        registration_rows = source_rows(InpatRegistration, ("institute_id", "patient_id", "visit_id",
            "name", "mr_no", "inpat_no", "discharge_dept_name", "admission_dept_name",
            "admission_datetime", "discharge_datetime"))
        admission_rows = source_rows(AdmissionRecord, ("institute_id", "patient_id", "visit_id",
            "name", "mr_no", "inpat_no", "dept_name", "attending_physician_sign",
            "admission_datetime", "document_status"))
        _capture_private_orm_identities(_private_identity_collector, "discharge_record", discharge_rows)
        _capture_private_orm_identities(_private_identity_collector, "inpat_registration", registration_rows)
        _capture_private_orm_identities(_private_identity_collector, "admission_record", admission_rows)

        projection_by_ref: Dict[CaseRef, Any] = {}
        if _load_verified_status and not self._material_schema:
            projection_rows: List[Any] = []
            try:
                for start in range(0, len(missing_refs), _RECORD_REF_BATCH_SIZE):
                    batch = missing_refs[start:start + _RECORD_REF_BATCH_SIZE]
                    if hasattr(session, "begin_nested"):
                        with session.begin_nested():
                            batch_rows = (
                                session.query(HospitalizationStatusProjection)
                                .filter(exact_clause(HospitalizationStatusProjection, batch))
                                .all()
                            )
                    else:
                        batch_rows = (
                            session.query(HospitalizationStatusProjection)
                            .filter(exact_clause(HospitalizationStatusProjection, batch))
                            .all()
                        )
                    projection_rows.extend(batch_rows)
            except (OperationalError, ProgrammingError):
                projection_rows = []
            for row in projection_rows:
                verified_at_val = getattr(row, "verified_at", None)
                if _value_after_running_cutoff(verified_at_val, cutoff_utc, cutoff_local):
                    continue
                ref = CaseRef.from_mapping(row.__dict__)
                existing = projection_by_ref.get(ref)
                if existing is None or (
                    verified_at_val is not None
                    and (
                        getattr(existing, "verified_at", None) is None
                        or verified_at_val > getattr(existing, "verified_at", None)
                    )
                ):
                    projection_by_ref[ref] = row

        discharge_by_ref = {
            CaseRef.from_mapping(row.__dict__): row for row in discharge_rows
        }
        anchor_by_ref: Dict[CaseRef, Any] = {}
        registration_by_ref: Dict[CaseRef, Any] = {}
        admission_by_ref: Dict[CaseRef, Any] = {}
        admission_rows_by_ref: Dict[CaseRef, List[Any]] = {}
        for row in registration_rows:
            registration_by_ref.setdefault(CaseRef.from_mapping(row.__dict__), row)
        for row in admission_rows:
            ref = CaseRef.from_mapping(row.__dict__)
            admission_rows_by_ref.setdefault(ref, []).append(row)
            admission_by_ref.setdefault(ref, row)
        for row in [*registration_rows, *admission_rows]:
            ref = CaseRef.from_mapping(row.__dict__)
            anchor_by_ref.setdefault(ref, row)

        death_by_ref: Dict[CaseRef, Any] = {}
        if _load_verified_status:
            refs_needing_death = []
            for ref in missing_refs:
                if ref not in anchor_by_ref:
                    continue
                reg_row = registration_by_ref.get(ref)
                disc_row = discharge_by_ref.get(ref)
                if (
                    getattr(reg_row, "discharge_datetime", None) in (None, "")
                    and getattr(disc_row, "discharge_time", None) in (None, "")
                    and getattr(disc_row, "discharge_date", None) in (None, "")
                ):
                    refs_needing_death.append(ref)
            if refs_needing_death:
                death_rows: List[Any] = []
                try:
                    for start in range(0, len(refs_needing_death), _RECORD_REF_BATCH_SIZE):
                        batch = refs_needing_death[start:start + _RECORD_REF_BATCH_SIZE]
                        query = session.query(DeathRecord).filter(exact_clause(DeathRecord, batch))
                        if _metadata_only:
                            query = query.options(load_only(
                                DeathRecord.institute_id,
                                DeathRecord.patient_id,
                                DeathRecord.visit_id,
                                DeathRecord.death_datetime,
                                DeathRecord.document_status,
                            ))
                        if hasattr(session, "begin_nested"):
                            with session.begin_nested():
                                death_rows.extend(query.all())
                        else:
                            death_rows.extend(query.all())
                except (OperationalError, ProgrammingError):
                    death_rows = []
                for row in death_rows:
                    ref = CaseRef.from_mapping(row.__dict__)
                    existing = death_by_ref.get(ref)
                    row_valid = not is_explicitly_invalid_document_status(getattr(row, "document_status", None))
                    row_has_time = getattr(row, "death_datetime", None) not in (None, "")
                    if existing is None:
                        death_by_ref[ref] = row
                        continue
                    existing_valid = not is_explicitly_invalid_document_status(getattr(existing, "document_status", None))
                    existing_has_time = getattr(existing, "death_datetime", None) not in (None, "")
                    if (row_valid and row_has_time) and not (existing_valid and existing_has_time):
                        death_by_ref[ref] = row
                    elif row_has_time and not existing_has_time and row_valid == existing_valid:
                        death_by_ref[ref] = row

        scope_value = _normalize_scope(scope)
        date_field_value = _normalize_date_field(date_field)
        start = _as_date(start_date)
        end = _as_date(end_date)
        records: List[Dict[str, Any]] = []
        for ref in missing_refs:
            source = anchor_by_ref.get(ref)
            if source is None:
                continue
            registration_source = registration_by_ref.get(ref)
            admission_source = admission_by_ref.get(ref)

            def first_anchor_value(*names: str) -> Any:
                for candidate_source in (registration_source, admission_source):
                    if candidate_source is None:
                        continue
                    for name in names:
                        candidate = getattr(candidate_source, name, None)
                        if candidate not in (None, ""):
                            return candidate
                return None

            discharge_source = discharge_by_ref.get(ref)
            death_source = death_by_ref.get(ref)
            # 指定运行质控冻结截止时刻（如午夜 00:00）时，屏蔽晚于截止时刻的出院/死亡事实，
            # 严禁以查询时已出院的状态倒推覆盖午夜在院冻结名单。
            reg_discharge_dt = getattr(registration_source, "discharge_datetime", None)
            if _value_after_running_cutoff(reg_discharge_dt, cutoff_utc, cutoff_local):
                reg_discharge_dt = None
            effective_discharge_source = discharge_source
            if effective_discharge_source is not None and cutoff_utc is not None:
                disc_t = getattr(effective_discharge_source, "discharge_time", None)
                disc_d = getattr(effective_discharge_source, "discharge_date", None)
                if _value_after_running_cutoff(disc_t or disc_d, cutoff_utc, cutoff_local):
                    effective_discharge_source = None
            effective_death_source = death_source
            if effective_death_source is not None and cutoff_utc is not None:
                if _value_after_running_cutoff(
                    getattr(effective_death_source, "death_datetime", None),
                    cutoff_utc,
                    cutoff_local,
                ):
                    effective_death_source = None
            discharge_selection = select_discharge_time(
                registration=reg_discharge_dt,
                document_date=getattr(effective_discharge_source, "discharge_date", None),
                document_time=getattr(effective_discharge_source, "discharge_time", None),
                document_status=getattr(effective_discharge_source, "document_status", None),
                death_time=getattr(effective_death_source, "death_datetime", None),
                death_status=getattr(effective_death_source, "document_status", None),
            )
            discharge_datetime = discharge_selection.value
            verified_status, verified_source, verified_at = _resolve_verified_projection_status(
                projection_by_ref.get(ref)
            )
            scene = resolve_scene(
                discharge=discharge_selection,
                document_present=(effective_discharge_source is not None or effective_death_source is not None),
                document_invalid=is_explicitly_invalid_document_status(
                    getattr(effective_discharge_source, "document_status", None)
                ),
                verified_status=verified_status,
            )
            if verified_status and scene["qc_scene_reason"] in {
                "verified_inpatient_state",
                "verified_discharge_state",
                "discharge_state_conflict",
            }:
                scene["qc_scene_source"] = verified_source
                scene["qc_scene_verified_at"] = _to_iso_datetime(verified_at)
            else:
                scene["qc_scene_source"] = discharge_selection.source
                scene["qc_scene_verified_at"] = ""
            item_scope = scene["qc_scope"]
            if scope_value != "all" and item_scope != scope_value:
                continue
            # 冻结截面科室归属必须仅采信截面时点有效来源：
            # 屏蔽晚于 running_as_of 的出院文书科室及未来出院科室字段（含水合无投影复查路径），缺证时保持未知空值。
            if cutoff_utc is not None and (
                item_scope == "running"
                or (effective_discharge_source is None and reg_discharge_dt is None)
            ):
                item_department = _safe_text(
                    getattr(effective_discharge_source, "dept_name", None)
                    or first_anchor_value("admission_dept_name", "dept_name")
                )
            else:
                item_department = _safe_text(
                    getattr(effective_discharge_source, "dept_name", None)
                    or first_anchor_value(
                        "discharge_dept_name", "admission_dept_name", "dept_name"
                    )
                )
            item_doctor = _safe_text(
                first_anchor_value("attending_physician_sign")
            )
            if department:
                normalized_dept = department.strip()
                if normalized_dept == "未分科室":
                    if item_department and item_department != "未分科室":
                        continue
                elif item_department != normalized_dept:
                    continue
            if doctor and item_doctor != doctor:
                continue
            if keyword:
                normalized_keyword = keyword.strip().lower()
                searchable_values = (
                    ref.visit_id,
                    _safe_text(first_anchor_value("name")),
                    _safe_text(first_anchor_value("mr_no")),
                    _safe_text(first_anchor_value("inpat_no")),
                )
                if normalized_keyword and not any(
                    normalized_keyword in value.lower()
                    for value in searchable_values
                    if value
                ):
                    continue
            # 严格区分有效非空入院记录（A）与可靠住院登记时间（B）：
            # 空白/删除/撤销/作废入院文书及其残留时间绝不能单独构成入院依据。
            candidate_adm_rows = [
                adm_row
                for adm_row in admission_rows_by_ref.get(ref, [])
                if not _value_after_running_cutoff(
                    getattr(adm_row, "admission_datetime", None),
                    cutoff_utc,
                    cutoff_local,
                )
            ]
            valid_status_adm_rows = [
                adm_row
                for adm_row in candidate_adm_rows
                if not is_explicitly_invalid_document_status(
                    getattr(adm_row, "document_status", None)
                )
                and (
                    getattr(adm_row, "document_status", None) is None
                    or isinstance(getattr(adm_row, "document_status", None), str)
                )
            ]
            valid_admission_doc_rows = (
                valid_status_adm_rows
                if _metadata_only
                else [
                    adm_row
                    for adm_row in valid_status_adm_rows
                    if is_valid_admission_record_content(adm_row)
                ]
            )
            has_valid_admission_record = bool(valid_admission_doc_rows)
            display_doc_admission_datetime = next(
                (
                    getattr(adm_row, "admission_datetime", None)
                    for adm_row in valid_status_adm_rows
                    if getattr(adm_row, "admission_datetime", None) not in (None, "")
                ),
                None,
            )
            basis_doc_admission_datetime = next(
                (
                    getattr(adm_row, "admission_datetime", None)
                    for adm_row in valid_admission_doc_rows
                    if getattr(adm_row, "admission_datetime", None) not in (None, "")
                ),
                None,
            )
            reg_admission_datetime = getattr(registration_source, "admission_datetime", None)
            if _value_after_running_cutoff(reg_admission_datetime, cutoff_utc, cutoff_local):
                reg_admission_datetime = None
            has_reg_admission_time = reg_admission_datetime not in (None, "")
            has_doc_admission_time = basis_doc_admission_datetime not in (None, "")
            admission_datetime = display_doc_admission_datetime or reg_admission_datetime
            # 运行质控评价时间须与已核验时间来源（有效非空文书或可靠登记）严格一致，
            # 禁止空白入院文书时间覆盖可靠登记时间；通用展示字段 admission_datetime 另行保留。
            qc_admission_datetime_val = (
                (basis_doc_admission_datetime or reg_admission_datetime)
                if item_scope == "running"
                else admission_datetime
            )
            basis_sources: List[str] = []
            if has_valid_admission_record:
                basis_sources.append("admission_record")
            if has_reg_admission_time:
                basis_sources.append("inpat_registration")
            basis_time_sources: List[str] = []
            if has_doc_admission_time:
                basis_time_sources.append("admission_record")
            if has_reg_admission_time:
                basis_time_sources.append("inpat_registration")
            basis_type = (
                "AB"
                if (has_valid_admission_record and has_reg_admission_time)
                else ("A" if has_valid_admission_record else ("B" if has_reg_admission_time else "none"))
            )
            basis_eligible = basis_type != "none"
            basis_time_trusted = bool(basis_time_sources)
            if not _record_dates_match_range(
                date_field=date_field_value,
                admission_datetime=admission_datetime,
                discharge_datetime=discharge_datetime,
                start=start,
                end=end,
            ):
                continue
            medical_text = "" if _metadata_only else _safe_text(first_anchor_value("record_content"))
            records.append(
                {
                    **ref.as_dict(),
                    "record_id": ref.visit_id,
                    "record_key": ref.as_key(),
                    "patient_name": _safe_text(first_anchor_value("name")),
                    "mr_no": _safe_text(first_anchor_value("mr_no")),
                    "inpat_no": _safe_text(first_anchor_value("inpat_no")),
                    "scope": item_scope,
                    "department": item_department,
                    "doctor": item_doctor,
                    "admission_date": _to_iso_date(admission_datetime),
                    "discharge_date": _to_iso_date(discharge_datetime),
                    "admission_datetime": _to_iso_datetime(admission_datetime),
                    "discharge_datetime": _to_iso_datetime(discharge_datetime),
                    "discharge_horizon_source": discharge_selection.source,
                    "discharge_horizon_conflict": discharge_selection.conflict,
                    "status": "completed" if item_scope == "final" else item_scope,
                    **scene,
                    "qc_admission_datetime": _to_iso_datetime(qc_admission_datetime_val),
                    "qc_discharge_datetime": _to_iso_datetime(discharge_datetime),
                    "qc_discharge_horizon_source": discharge_selection.source,
                    "qc_discharge_horizon_conflict": discharge_selection.conflict,
                    "has_valid_admission_record": has_valid_admission_record,
                    "time_eligible": basis_time_trusted,
                    "content_eligible": basis_eligible,
                    "admission_basis": {
                        "type": basis_type,
                        "sources": basis_sources,
                        "time_source": basis_time_sources,
                        "time_trusted": basis_time_trusted,
                        "eligible": basis_eligible,
                    },
                    "medical_text": medical_text,
                    "medical_text_length": len(medical_text),
                }
            )
        return records

    def _build_records_query(
        self,
        session: Session,
        *,
        scope: str,
        department: Optional[str],
        doctor: Optional[str],
        date_field: str,
        start_date: Optional[str],
        end_date: Optional[str],
        keyword: Optional[str],
        record_ids: Optional[Sequence[str]] = None,
        record_refs: Optional[Sequence[CaseRefInput]] = None,
        sync_scope: Optional[str] = None,
        institute_id: Optional[str] = None,
        include_test_records: bool = False,
        _metadata_only: bool = False,
    ):
        scope_value = _normalize_scope(scope)
        date_field_value = _normalize_date_field(date_field)
        start = _as_date(start_date)
        end = _as_date(end_date)

        # 按三坐标去重为每例至多一行，避免同一就诊多份入/出院文书 outerjoin 导致重复行与 total 虚高。
        discharge_one = (
            session.query(
                DischargeRecord.institute_id.label("institute_id"),
                DischargeRecord.patient_id.label("patient_id"),
                DischargeRecord.visit_id.label("visit_id"),
                DischargeRecord.dept_name.label("dept_name"),
                DischargeRecord.discharge_date.label("discharge_date"),
                DischargeRecord.discharge_time.label("discharge_time"),
                DischargeRecord.document_status.label("document_status"),
                func.row_number()
                .over(
                    partition_by=(
                        DischargeRecord.institute_id,
                        DischargeRecord.patient_id,
                        DischargeRecord.visit_id,
                    ),
                    order_by=(
                        nullslast(desc(DischargeRecord.discharge_time)),
                        nullslast(desc(DischargeRecord.discharge_date)),
                        nullslast(desc(DischargeRecord.submit_datetime)),
                        nullslast(desc(DischargeRecord.update_time)),
                        nullslast(desc(DischargeRecord.document_id)),
                    ),
                )
                .label("rn"),
            ).subquery("discharge_one")
        )
        admission_one = (
            session.query(
                AdmissionRecord.institute_id.label("institute_id"),
                AdmissionRecord.patient_id.label("patient_id"),
                AdmissionRecord.visit_id.label("visit_id"),
                AdmissionRecord.dept_name.label("dept_name"),
                AdmissionRecord.admission_datetime.label("admission_datetime"),
                func.row_number()
                .over(
                    partition_by=(
                        AdmissionRecord.institute_id,
                        AdmissionRecord.patient_id,
                        AdmissionRecord.visit_id,
                    ),
                    order_by=(
                        nullslast(desc(AdmissionRecord.admission_datetime)),
                        nullslast(desc(AdmissionRecord.submit_datetime)),
                        nullslast(desc(AdmissionRecord.update_time)),
                        nullslast(desc(AdmissionRecord.document_id)),
                    ),
                )
                .label("rn"),
            ).subquery("admission_one")
        )
        registration_one = (
            session.query(
                InpatRegistration.institute_id.label("institute_id"),
                InpatRegistration.patient_id.label("patient_id"),
                InpatRegistration.visit_id.label("visit_id"),
                InpatRegistration.admission_datetime.label("admission_datetime"),
                InpatRegistration.discharge_datetime.label("discharge_datetime"),
                func.row_number()
                .over(
                    partition_by=(
                        InpatRegistration.institute_id,
                        InpatRegistration.patient_id,
                        InpatRegistration.visit_id,
                    ),
                    order_by=(
                        nullslast(desc(InpatRegistration.discharge_datetime)),
                        nullslast(desc(InpatRegistration.admission_datetime)),
                        nullslast(desc(InpatRegistration.update_time)),
                    ),
                )
                .label("rn"),
            ).subquery("registration_one")
        )

        dept_expr = func.coalesce(
            MedicalRecordFrontpage.discharge_dept_name,
            MedicalRecordFrontpage.admission_dept_name,
            discharge_one.c.dept_name,
            admission_one.c.dept_name,
        )
        discharge_dt_expr = func.coalesce(
            # 源库可同时存在 timestamp、date 和 text，先转文本并剔除空串再取业务时间。
            func.nullif(func.trim(cast(registration_one.c.discharge_datetime, String)), ""),
            func.nullif(func.trim(cast(MedicalRecordFrontpage.discharge_datetime, String)), ""),
            func.nullif(func.trim(cast(discharge_one.c.discharge_date, String)), ""),
            func.nullif(func.trim(cast(discharge_one.c.discharge_time, String)), ""),
        )
        admission_dt_expr = func.coalesce(
            MedicalRecordFrontpage.admission_datetime,
            admission_one.c.admission_datetime,
            registration_one.c.admission_datetime,
        )
        query = (
            session.query(
                MedicalRecordFrontpage,
                discharge_dt_expr.label("effective_discharge_datetime"),
                admission_dt_expr.label("effective_admission_datetime"),
                registration_one.c.discharge_datetime,
                discharge_one.c.discharge_date,
                discharge_one.c.discharge_time,
                discharge_one.c.document_status,
                registration_one.c.admission_datetime,
                admission_one.c.admission_datetime,
            )
            .outerjoin(
                discharge_one,
                and_(
                    discharge_one.c.institute_id == MedicalRecordFrontpage.institute_id,
                    discharge_one.c.patient_id == MedicalRecordFrontpage.patient_id,
                    discharge_one.c.visit_id == MedicalRecordFrontpage.visit_id,
                    discharge_one.c.rn == 1,
                ),
            )
            .outerjoin(
                admission_one,
                and_(
                    admission_one.c.institute_id == MedicalRecordFrontpage.institute_id,
                    admission_one.c.patient_id == MedicalRecordFrontpage.patient_id,
                    admission_one.c.visit_id == MedicalRecordFrontpage.visit_id,
                    admission_one.c.rn == 1,
                ),
            )
            .outerjoin(
                registration_one,
                and_(
                    registration_one.c.institute_id == MedicalRecordFrontpage.institute_id,
                    registration_one.c.patient_id == MedicalRecordFrontpage.patient_id,
                    registration_one.c.visit_id == MedicalRecordFrontpage.visit_id,
                    registration_one.c.rn == 1,
                ),
            )
        )
        if _metadata_only:
            query = query.options(load_only(*_FRONTPAGE_METADATA_COLUMNS))
        query = query.filter(
            MedicalRecordFrontpage.institute_id.is_not(None),
            MedicalRecordFrontpage.institute_id != "",
            MedicalRecordFrontpage.patient_id.is_not(None),
            MedicalRecordFrontpage.patient_id != "",
            MedicalRecordFrontpage.visit_id.is_not(None),
            MedicalRecordFrontpage.visit_id != "",
        )
        # 默认生产病历池排除 CUSTOMER_TEST；仅显式指定机构、测试模式或显式测试样本坐标时包含
        effective_include_test = bool(include_test_records or self._include_test_records)
        if _safe_text(institute_id):
            query = query.filter(MedicalRecordFrontpage.institute_id == _safe_text(institute_id))
        elif _should_exclude_customer_test(
            institute_id=institute_id,
            include_test_records=effective_include_test,
            record_refs=record_refs,
            record_ids=record_ids,
        ):
            query = query.filter(MedicalRecordFrontpage.institute_id != CUSTOMER_TEST_INSTITUTE_ID)

        if scope_value == "final":
            query = query.filter(discharge_dt_expr.is_not(None))
        elif scope_value == "running":
            query = query.filter(discharge_dt_expr.is_(None))
        if _safe_text(sync_scope).lower() == "today_inpatient":
            query = query.filter(
                exists().where(
                    and_(
                        HospitalizationStatusProjection.institute_id
                        == MedicalRecordFrontpage.institute_id,
                        HospitalizationStatusProjection.patient_id
                        == MedicalRecordFrontpage.patient_id,
                        HospitalizationStatusProjection.visit_id
                        == MedicalRecordFrontpage.visit_id,
                        HospitalizationStatusProjection.status == "inpatient",
                        func.date(HospitalizationStatusProjection.verified_at)
                        == _shanghai_today(),
                    )
                )
            )
        if department:
            query = query.filter(dept_expr == department)
        if doctor:
            query = query.filter(MedicalRecordFrontpage.attending_physician_sign == doctor)
        if keyword and keyword.strip():
            kw = f"%{_escape_like(keyword.strip())}%"
            query = query.filter(
                or_(
                    MedicalRecordFrontpage.visit_id.ilike(kw, escape="\\"),
                    MedicalRecordFrontpage.name.ilike(kw, escape="\\"),
                    MedicalRecordFrontpage.mr_no.ilike(kw, escape="\\"),
                    MedicalRecordFrontpage.inpat_no.ilike(kw, escape="\\"),
                )
            )

        if record_refs:
            normalized_refs = normalize_case_refs(record_refs)
            query = query.filter(
                tuple_(
                    MedicalRecordFrontpage.institute_id,
                    MedicalRecordFrontpage.patient_id,
                    MedicalRecordFrontpage.visit_id,
                ).in_(
                    [
                        (ref.institute_id, ref.patient_id, ref.visit_id)
                        for ref in normalized_refs
                    ]
                )
            )
        elif record_ids:
            normalized_ids = [_safe_text(item) for item in record_ids if _safe_text(item)]
            if normalized_ids:
                query = query.filter(MedicalRecordFrontpage.visit_id.in_(normalized_ids))

        date_condition = _record_date_range_condition(
            date_field=date_field_value,
            admission_column=admission_dt_expr,
            discharge_column=discharge_dt_expr,
            start=start,
            end=end,
        )
        if date_condition is not None:
            query = query.filter(date_condition)
        return query

    def _serialize_record_row(self, row: Any, *, _metadata_only: bool = False) -> Dict[str, Any]:
        source_row = row
        effective_discharge_datetime = None
        effective_admission_datetime = None
        discharge_selection = None
        qc_discharge_selection = None
        qc_admission_datetime = None
        if isinstance(row, tuple) or (
            hasattr(row, "_mapping") and not hasattr(row, "visit_id")
        ):
            source_row = row[0]
            if len(row) > 1:
                effective_discharge_datetime = row[1]
            if len(row) > 2:
                effective_admission_datetime = row[2]
            if len(row) > 6:
                discharge_selection = select_discharge_time(
                    registration=row[3], frontpage=source_row.discharge_datetime,
                    document_date=row[4], document_time=row[5],
                    document_status=row[6],
                )
                effective_discharge_datetime = discharge_selection.value
                qc_discharge_selection = select_discharge_time(
                    registration=row[3], document_date=row[4], document_time=row[5], document_status=row[6],
                )
                if len(row) > 8:
                    qc_admission_datetime = row[8] or row[7]
                # 保留已有查询 DTO 的日期字符串格式；纯日期并不新增精确时刻证据。
                if isinstance(effective_discharge_datetime, date) and not isinstance(effective_discharge_datetime, datetime):
                    effective_discharge_datetime = effective_discharge_datetime.isoformat()
        effective_discharge_datetime = (
            effective_discharge_datetime or source_row.discharge_datetime
        )
        effective_admission_datetime = (
            effective_admission_datetime or source_row.admission_datetime
        )
        item_scope = "final" if effective_discharge_datetime else "running"
        item_department = _safe_text(
            source_row.discharge_dept_name or source_row.admission_dept_name
        )
        return {
            "institute_id": _safe_text(getattr(source_row, "institute_id", "")),
            "patient_id": _safe_text(getattr(source_row, "patient_id", "")),
            "record_id": _safe_text(source_row.visit_id),
            "visit_id": _safe_text(source_row.visit_id),
            "record_key": CaseRef(
                _safe_text(getattr(source_row, "institute_id", "")),
                _safe_text(getattr(source_row, "patient_id", "")),
                _safe_text(source_row.visit_id),
            ).as_key(),
            "patient_name": _safe_text(source_row.name),
            "mr_no": _safe_text(source_row.mr_no),
            "inpat_no": _safe_text(source_row.inpat_no),
            "scope": item_scope,
            "department": item_department,
            "doctor": _safe_text(source_row.attending_physician_sign),
            "admission_date": _to_iso_date(effective_admission_datetime),
            "discharge_date": _to_iso_date(effective_discharge_datetime),
            "admission_datetime": _to_iso_datetime(effective_admission_datetime),
            "discharge_datetime": _to_iso_datetime(effective_discharge_datetime),
            **({"discharge_horizon_source": discharge_selection.source,
                "discharge_horizon_conflict": discharge_selection.conflict}
               if discharge_selection is not None else {}),
            "status": "completed" if item_scope == "final" else "running",
            # 列表展示可沿用首页，质控冻结显式使用原始登记/入出院文书。
            "qc_scope": (
                "final" if qc_discharge_selection and (qc_discharge_selection.value or qc_discharge_selection.conflict)
                else "running" if qc_admission_datetime else "unknown"
            ),
            "qc_admission_datetime": _to_iso_datetime(qc_admission_datetime),
            "qc_discharge_datetime": _to_iso_datetime(qc_discharge_selection.value if qc_discharge_selection else None),
            "qc_discharge_horizon_source": qc_discharge_selection.source if qc_discharge_selection else "",
            "qc_discharge_horizon_conflict": bool(qc_discharge_selection and qc_discharge_selection.conflict),
            "medical_text": "" if _metadata_only else _safe_text(source_row.record_content),
            "medical_text_length": 0 if _metadata_only else len(_safe_text(source_row.record_content)),
        }

    def _list_frontpage_records(
        self,
        *,
        scope: str,
        department: Optional[str],
        doctor: Optional[str],
        date_field: str,
        start_date: Optional[str],
        end_date: Optional[str],
        keyword: Optional[str],
        page: int,
        page_size: int,
        institute_id: Optional[str] = None,
        include_test_records: bool = False,
    ) -> WorkspaceListResult:
        session = self._open_session()
        try:
            query = self._build_records_query(
                session,
                scope=scope,
                department=department,
                doctor=doctor,
                date_field=date_field,
                start_date=start_date,
                end_date=end_date,
                keyword=keyword,
                institute_id=institute_id,
                include_test_records=include_test_records,
                _metadata_only=True,
            )
            total = int(
                query.with_entities(func.count()).scalar() or 0
            )
            rows = (
                query.order_by(*_frontpage_order_by())
                .offset(max(page - 1, 0) * page_size)
                .limit(page_size)
                .all()
            )
            items = [self._serialize_record_row(row, _metadata_only=True) for row in rows]
            return WorkspaceListResult(items=items, total=total, page=page, page_size=page_size)
        finally:
            session.close()

    def _get_frontpage_record_filters(
        self,
        *,
        scope: str,
        department: Optional[str],
        institute_id: Optional[str] = None,
        include_test_records: bool = False,
    ) -> Dict[str, Any]:
        session = self._open_session()
        try:
            dept_expr = func.coalesce(
                MedicalRecordFrontpage.discharge_dept_name,
                MedicalRecordFrontpage.admission_dept_name,
            )
            base_query = self._build_records_query(
                session,
                scope=scope,
                department=None,
                doctor=None,
                date_field="admission",
                start_date=None,
                end_date=None,
                keyword=None,
                institute_id=institute_id,
                include_test_records=include_test_records,
            )
            dept_query = base_query.with_entities(dept_expr.label("department")).filter(
                dept_expr.is_not(None), dept_expr != ""
            )
            departments = [
                row.department
                for row in dept_query.distinct().order_by(asc("department")).all()
            ]
            doctor_query = base_query.with_entities(
                MedicalRecordFrontpage.attending_physician_sign.label("doctor")
            ).filter(
                MedicalRecordFrontpage.attending_physician_sign.is_not(None),
                MedicalRecordFrontpage.attending_physician_sign != "",
            )
            if department:
                doctor_query = doctor_query.filter(dept_expr == department)
            doctors = [
                row.doctor
                for row in doctor_query.distinct().order_by(asc("doctor")).all()
            ]
            date_bounds = base_query.with_entities(
                func.min(MedicalRecordFrontpage.admission_datetime).label("min_admission"),
                func.max(MedicalRecordFrontpage.admission_datetime).label("max_admission"),
                func.min(MedicalRecordFrontpage.discharge_datetime).label("min_discharge"),
                func.max(MedicalRecordFrontpage.discharge_datetime).label("max_discharge"),
            ).first()
            return {
                "departments": [d for d in departments if _safe_text(d)],
                "doctors": [d for d in doctors if _safe_text(d)],
                "date_bounds": {
                    "admission": {
                        "min": _to_iso_date(getattr(date_bounds, "min_admission", None)),
                        "max": _to_iso_date(getattr(date_bounds, "max_admission", None)),
                    },
                    "discharge": {
                        "min": _to_iso_date(getattr(date_bounds, "min_discharge", None)),
                        "max": _to_iso_date(getattr(date_bounds, "max_discharge", None)),
                    },
                },
            }
        finally:
            session.close()

    def list_records(
        self,
        *,
        scope: str,
        department: Optional[str],
        doctor: Optional[str],
        date_field: str,
        start_date: Optional[str],
        end_date: Optional[str],
        keyword: Optional[str],
        page: int,
        page_size: int,
        institute_id: Optional[str] = None,
        include_test_records: bool = False,
    ) -> WorkspaceListResult:
        effective_include_test = bool(include_test_records or self._include_test_records)
        if self._frontpage_display:
            return self._list_frontpage_records(scope=scope, department=department, doctor=doctor,
                date_field=date_field, start_date=start_date, end_date=end_date, keyword=keyword,
                page=page, page_size=page_size, institute_id=institute_id,
                include_test_records=effective_include_test)
        records = self.collect_records(
            scope=scope, department=department, doctor=doctor, date_field=date_field,
            start_date=start_date, end_date=end_date, keyword=keyword, institute_id=institute_id,
            include_test_records=effective_include_test, _metadata_only=True,
        )
        offset = max(page - 1, 0) * page_size
        selected = records[offset:offset + page_size]
        items = self.collect_records(scope=scope, department=department, doctor=doctor, date_field=date_field,
            start_date=start_date, end_date=end_date, keyword=keyword, institute_id=institute_id,
            include_test_records=effective_include_test,
            record_refs=[CaseRef.from_mapping(item) for item in selected]) if selected else []
        return WorkspaceListResult(items=items, total=len(records), page=page, page_size=page_size)

    def get_record_filters(
        self, *, scope: str, department: Optional[str], institute_id: Optional[str] = None,
        include_test_records: bool = False,
    ) -> Dict[str, Any]:
        effective_include_test = bool(include_test_records or self._include_test_records)
        if self._frontpage_display:
            return self._get_frontpage_record_filters(
                scope=scope, department=department, institute_id=institute_id,
                include_test_records=effective_include_test,
            )
        records = self.collect_records(scope=scope, department=None, doctor=None,
            date_field="admission", start_date=None, end_date=None, keyword=None, institute_id=institute_id,
            include_test_records=effective_include_test, _metadata_only=True)
        def bounds(field: str) -> Dict[str, str]:
            values = [item[field] for item in records if item.get(field)]
            return {"min": min(values) if values else "", "max": max(values) if values else ""}
        return {
            "departments": sorted({item["department"] for item in records if item.get("department")}),
            "doctors": sorted({item["doctor"] for item in records if item.get("doctor")
                               and (not department or item["department"] == department)}),
            "date_bounds": {"admission": bounds("admission_date"), "discharge": bounds("discharge_date")},
        }

    def collect_records(
        self,
        *,
        scope: str,
        department: Optional[str],
        doctor: Optional[str],
        date_field: str,
        start_date: Optional[str],
        end_date: Optional[str],
        keyword: Optional[str],
        record_ids: Optional[Sequence[str]] = None,
        record_refs: Optional[Sequence[CaseRefInput]] = None,
        sync_scope: Optional[str] = None,
        running_as_of: Optional[str] = None,
        _metadata_only: bool = False,
        _private_identity_collector: Callable[[str, Any], None] | None = None,
        institute_id: Optional[str] = None,
        verified_aliases: frozenset[CaseRef] = frozenset(),
        include_test_records: bool = False,
        _load_verified_status: bool = True,
    ) -> List[Dict[str, Any]]:
        effective_include_test = bool(include_test_records or self._include_test_records)
        from ..validation_material_source import is_material_copy, material_source_schema
        if not self._material_schema and record_refs:
            refs = normalize_case_refs(record_refs)
            if any(is_material_copy(ref.patient_id, ref.visit_id) for ref in refs):
                groups: dict[str | None, list[CaseRef]] = {}
                for ref in refs:
                    schema = (material_source_schema(default_schema="cdm", institute_id=ref.institute_id,
                        patient_id=ref.patient_id, visit_id=ref.visit_id)
                        if is_material_copy(ref.patient_id, ref.visit_id) else None)
                    groups.setdefault(schema, []).append(ref)
                collected = []
                for schema, group in groups.items():
                    repository = RecordRepository(session_factory=self._session_factory, _material_schema=schema,
                                                  frontpage_display=self._frontpage_display,
                                                  include_test_records=effective_include_test)
                    collected.extend(repository.collect_records(scope=scope, department=department, doctor=doctor,
                        date_field=date_field, start_date=start_date, end_date=end_date, keyword=keyword,
                        record_refs=group, sync_scope=sync_scope, running_as_of=running_as_of,
                        _private_identity_collector=_private_identity_collector,
                        institute_id=institute_id, include_test_records=effective_include_test,
                        verified_aliases=verified_aliases if schema is None else frozenset(),
                        _metadata_only=_metadata_only, _load_verified_status=_load_verified_status))
                return collected
        if record_ids and any(str(value).startswith("pdfv_") for value in record_ids):
            raise ValueError("material_copy_requires_complete_case_refs")
        if self._frontpage_display:
            session = self._open_session()
            try:
                if record_refs:
                    normalized_refs = list(normalize_case_refs(record_refs))
                    if not normalized_refs:
                        return []
                    rows: List[Any] = []
                    for start in range(0, len(normalized_refs), _RECORD_REF_BATCH_SIZE):
                        batch = normalized_refs[start:start + _RECORD_REF_BATCH_SIZE]
                        rows.extend(
                            self._build_records_query(
                                session,
                                scope=scope,
                                department=department,
                                doctor=doctor,
                                date_field=date_field,
                                start_date=start_date,
                                end_date=end_date,
                                keyword=keyword,
                                record_ids=None,
                                record_refs=batch,
                                sync_scope=sync_scope,
                                institute_id=institute_id,
                                include_test_records=effective_include_test,
                                _metadata_only=_metadata_only,
                            ).all()
                        )
                    return _sort_collected_records([
                        self._serialize_record_row(row, _metadata_only=_metadata_only)
                        for row in rows
                    ])
                if record_ids:
                    normalized_ids = list(
                        dict.fromkeys(_safe_text(item) for item in record_ids if _safe_text(item))
                    )
                    if len(normalized_ids) > _RECORD_REF_BATCH_SIZE:
                        rows = []
                        for start in range(0, len(normalized_ids), _RECORD_REF_BATCH_SIZE):
                            batch_ids = normalized_ids[start:start + _RECORD_REF_BATCH_SIZE]
                            rows.extend(
                                self._build_records_query(
                                    session,
                                    scope=scope,
                                    department=department,
                                    doctor=doctor,
                                    date_field=date_field,
                                    start_date=start_date,
                                    end_date=end_date,
                                    keyword=keyword,
                                    record_ids=batch_ids,
                                    record_refs=None,
                                    sync_scope=sync_scope,
                                    institute_id=institute_id,
                                    include_test_records=effective_include_test,
                                    _metadata_only=_metadata_only,
                                ).all()
                            )
                        return _sort_collected_records([
                            self._serialize_record_row(row, _metadata_only=_metadata_only)
                            for row in rows
                        ])
                rows = (
                    self._build_records_query(
                        session,
                        scope=scope,
                        department=department,
                        doctor=doctor,
                        date_field=date_field,
                        start_date=start_date,
                        end_date=end_date,
                        keyword=keyword,
                        record_ids=record_ids,
                        record_refs=record_refs,
                        sync_scope=sync_scope,
                        institute_id=institute_id,
                        include_test_records=effective_include_test,
                        _metadata_only=_metadata_only,
                    )
                    .order_by(*_frontpage_order_by())
                    .all()
                )
                return [
                    self._serialize_record_row(row, _metadata_only=_metadata_only)
                    for row in rows
                ]
            finally:
                session.close()
        from ...database.clinical_connection import configured
        if configured() and not self._material_schema and not record_refs and not record_ids:
            if sync_scope not in (None, "all"):
                from ..data_pipeline_settings import PipelineError
                raise PipelineError("clinical_source_live_status_not_supported", 422)
            # 后续统一决策只承认明确状态；缺出院文书不能证明当前在院。
        session = self._open_session()
        try:
            refs = list(normalize_case_refs(record_refs)) if record_refs else self._raw_case_refs(
                session, record_ids=record_ids, institute_id=institute_id, sync_scope=sync_scope,
                include_test_records=effective_include_test, verified_aliases=verified_aliases)
            if institute_id:
                refs = [ref for ref in refs if ref.institute_id == _safe_text(institute_id) or ref in verified_aliases]
            elif _should_exclude_customer_test(
                institute_id=institute_id,
                include_test_records=effective_include_test,
                record_refs=record_refs,
                record_ids=record_ids,
            ):
                refs = [ref for ref in refs if ref.institute_id != CUSTOMER_TEST_INSTITUTE_ID]
            if record_refs and _safe_text(sync_scope).lower() == "today_inpatient":
                verified = set(self._raw_case_refs(
                    session, institute_id=institute_id, sync_scope=sync_scope, verified_aliases=verified_aliases,
                    include_test_records=effective_include_test or any(
                        ref.institute_id == CUSTOMER_TEST_INSTITUTE_ID for ref in refs
                    ),
                ))
                refs = [ref for ref in refs if ref in verified]
            records = []
            for offset in range(0, len(refs), 128):
                records.extend(self._collect_explicit_anchor_records_by_refs(
                    session, record_refs=refs[offset:offset + 128], excluded_record_refs=set(),
                    scope=scope, department=department, doctor=doctor, date_field=date_field,
                    start_date=start_date, end_date=end_date, keyword=keyword,
                    running_as_of=running_as_of,
                    _private_identity_collector=_private_identity_collector, _metadata_only=_metadata_only,
                    _load_verified_status=_load_verified_status,
                ))
            return _sort_collected_records(records)
        finally:
            session.close()

    def count_records(
        self,
        *,
        scope: str,
        department: Optional[str],
        doctor: Optional[str],
        date_field: str,
        start_date: Optional[str],
        end_date: Optional[str],
        keyword: Optional[str],
        record_ids: Optional[Sequence[str]] = None,
        record_refs: Optional[Sequence[CaseRefInput]] = None,
        institute_id: Optional[str] = None,
        include_test_records: bool = False,
    ) -> int:
        return len(self.collect_records(
            scope=scope, department=department, doctor=doctor, date_field=date_field,
            start_date=start_date, end_date=end_date, keyword=keyword,
            record_ids=record_ids, record_refs=record_refs, institute_id=institute_id,
            include_test_records=include_test_records, _metadata_only=True,
        ))

    def hydrate_records_with_medical_text(
        self,
        records: Sequence[Dict[str, Any]],
        *,
        include_test_records: bool = False,
        running_as_of: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        effective_include_test = bool(include_test_records or self._include_test_records)
        filters = dict(scope="all", department=None, doctor=None, date_field="admission",
                       start_date=None, end_date=None, keyword=None,
                       include_test_records=effective_include_test, _load_verified_status=False,
                       **({"running_as_of": running_as_of} if running_as_of is not None else {}))
        full_refs = [CaseRef.from_mapping(item) for item in records if all(CaseRef.from_mapping(item))]
        sources = self.collect_records(**filters, record_refs=full_refs) if full_refs else []
        source_by_ref: Dict[CaseRef, Dict[str, Any]] = {
            CaseRef.from_mapping(item): item for item in sources
        }
        legacy_groups: Dict[str, set[str]] = {}
        for item in records:
            ref = CaseRef.from_mapping(item)
            if ref.visit_id and not all(ref):
                legacy_groups.setdefault(ref.institute_id, set()).add(ref.visit_id)
        legacy_sources_by_ref: Dict[CaseRef, Dict[str, Any]] = {}
        for institute, visit_ids in legacy_groups.items():
            for item in self.collect_records(**filters, record_ids=sorted(visit_ids), institute_id=institute or None):
                candidate_ref = CaseRef.from_mapping(item)
                if all(candidate_ref):
                    legacy_sources_by_ref[candidate_ref] = item
        hydrated: List[Dict[str, Any]] = []
        for item in records:
            ref = CaseRef.from_mapping(item)
            if not ref.visit_id:
                continue
            if all(ref):
                source = source_by_ref.get(ref)
            else:
                matches = [
                    candidate
                    for candidate_ref, candidate in legacy_sources_by_ref.items()
                    if candidate_ref.visit_id == ref.visit_id
                    and (not ref.institute_id or candidate_ref.institute_id == ref.institute_id)
                    and (not ref.patient_id or candidate_ref.patient_id == ref.patient_id)
                ]
                if len(matches) > 1:
                    raise ValueError("clinical_case_identity_ambiguous_or_missing")
                source = matches[0] if len(matches) == 1 else None
            if source is not None and any(given and given != actual for given, actual in zip(ref, CaseRef.from_mapping(source))):
                raise ValueError("clinical_case_identity_ambiguous_or_missing")
            hydrated_item = dict(item)
            for key in ("institute_id", "patient_id", "record_id", "visit_id", "record_key",
                        "patient_name", "department", "doctor", "medical_text"):
                hydrated_item[key] = _safe_text(item.get(key) or (source or {}).get(key))
            hydrated.append(hydrated_item)
        return hydrated

"""普通病历只读归属：原始三键保持不变，按已绑定的 CDM 与基础文书投递回执核验。"""
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import String, column, literal, select, text, tuple_
from sqlalchemy.exc import SQLAlchemyError

from ..core.clinical_defaults import ordinary_donghua_owner
from ..database import clinical_connection as clinical
from .case_identity import CaseRef
from .medical_records.detail_service import InstituteCaseScope


@dataclass(frozen=True)
class OrdinaryBrowseScope(InstituteCaseScope):
    raw_institute: str
    epoch: str

    def receipt_keys(self):
        # PostgreSQL to_json(text) 保留转义，按 target_hash 的排序、紧凑 JSON 与 UTF-8 求摘要。
        # 不用只有登记而无入/出院文书的行作证；同接口重复回执或任一冲突回执均拒绝。
        return text("""
            SELECT k.institute_id, k.patient_id, k.visit_id
            FROM (
                SELECT institute_id, patient_id, visit_id, 'web.admission_record' AS iface
                FROM cdm.admission_record WHERE institute_id = :raw_inst
                UNION
                SELECT institute_id, patient_id, visit_id, 'web.discharge_record' AS iface
                FROM cdm.discharge_record WHERE institute_id = :raw_inst
            ) k
            JOIN (
                SELECT r.target_key_hash, array_agg(r.interface_name) AS interfaces
                FROM sync_delivery.receipt r
                LEFT JOIN sync_delivery.contract c ON c.interface_name = r.interface_name
                WHERE r.interface_name IN ('web.admission_record','web.discharge_record')
                GROUP BY r.target_key_hash
                HAVING count(*) = count(DISTINCT r.interface_name)
                   AND bool_and(coalesce(r.generation > 0 AND r.source_epoch = :epoch
                       AND c.source_epoch = r.source_epoch AND c.activation = r.activation
                       AND c.mapping_hash = r.mapping_hash, false))
            ) proof ON k.iface = ANY(proof.interfaces)
               AND proof.target_key_hash = encode(sha256(convert_to(
                   '{"institute_id":' || to_json(k.institute_id::text)::text
                   || ',"patient_id":' || to_json(k.patient_id::text)::text
                   || ',"visit_id":' || to_json(k.visit_id::text)::text || '}', 'UTF8')), 'hex')
            WHERE btrim(k.patient_id::text) <> '' AND btrim(k.visit_id::text) <> ''
        """).bindparams(raw_inst=self.raw_institute, epoch=self.epoch).columns(
            column("institute_id", String), column("patient_id", String), column("visit_id", String)
        )


def ordinary_scope_for_actor(actor, institute):
    contract = ordinary_donghua_owner()
    selection = clinical.current_selection()
    if not contract or institute != contract[0] or not selection or selection.get("id") != "independent_cdm":
        return None
    hospital, raw_institute, binding, epoch = contract
    if selection.get("binding") != binding:
        return None
    engine = clinical.get_engine()
    if engine is None or engine.dialect.name != "postgresql":
        return None
    url = engine.url
    if clinical.build_source_binding(url.host, url.port, url.database, url.username) != binding:
        return None
    from ..database import connection
    from .defect_rectification_service import RectificationError, _person
    actor_id = (actor or {}).get("id") or (actor or {}).get("user_id")
    if not actor_id or connection.SessionLocal is None:
        return None
    try:
        with connection.SessionLocal() as session:
            person = _person(session, actor_id)
    except RectificationError:
        return None
    except SQLAlchemyError:
        raise HTTPException(503, "账号机构权限来源暂不可用") from None
    if person["institute_id"] == hospital and person["roles"] & {"admin", "super_admin", "qc_manager", "qc_staff"}:
        return OrdinaryBrowseScope(hospital, raw_institute, epoch)
    return None


def verified_batch_aliases(actor, institute, requested) -> frozenset[CaseRef]:
    """手动任务复用普通 CDM 的来源、持久账号及回执证明，每批复核一次。"""
    from . import case_material_snapshot
    from .validation_material_source import is_material_copy

    if case_material_snapshot.current() is not None:
        return frozenset()
    scope = ordinary_scope_for_actor(actor, institute)
    if scope is None:
        return frozenset()
    proof = scope.receipt_keys().subquery()
    columns = (proof.c.institute_id, proof.c.patient_id, proof.c.visit_id)
    query = select(*columns).distinct()
    if requested:
        aliases = [ref for ref in requested if ref.institute_id == scope.raw_institute]
        if not aliases:
            return frozenset()
        # 过大的显式清单直接读该来源的投递证明，避免超出 PG 参数上限。
        if len(aliases) <= 500:
            query = query.where(tuple_(*columns).in_(aliases))
    try:
        with clinical.get_engine().connect() as conn:
            return frozenset(CaseRef(*row) for row in conn.execute(query)
                             if not is_material_copy(row.patient_id, row.visit_id))
    except SQLAlchemyError:
        raise HTTPException(503, "暂时无法核验所选病历的机构归属") from None


def require_batch_case_institutes(institute, refs, verified_aliases):
    from .saved_result_access import check_saved_result_institute

    for ref in refs:
        raw = ref.institute_id
        if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
            raise HTTPException(403, "缺少可信病历机构范围")
        if institute is not None and raw != institute and ref not in verified_aliases:
            if raw == "CUSTOMER_TEST":
                check_saved_result_institute(
                    institute,
                    raw,
                    visit_id=ref.visit_id,
                    patient_id=ref.patient_id,
                )
                continue
            raise HTTPException(403, "所选病历超出账号质控范围或机构归属无法核验")


def verified_ordinary_identities(
    scope: OrdinaryBrowseScope,
    identities,
) -> frozenset[tuple[str, str, str]]:
    """批量核验命中原始占位机构键的病历三坐标是否具备有效投递回执。"""
    from .validation_material_source import is_material_copy

    candidates = [
        ident
        for ident in dict.fromkeys(identities)
        if len(ident) == 3 and all(ident) and ident[0] == scope.raw_institute
        and not is_material_copy(ident[1], ident[2])
    ]
    if not candidates:
        return frozenset()
    engine = clinical.get_engine()
    if engine is None or engine.dialect.name != "postgresql":
        return frozenset()
    proof = scope.receipt_keys().subquery()
    columns = (proof.c.institute_id, proof.c.patient_id, proof.c.visit_id)
    query = select(*columns).distinct()
    if len(candidates) <= 500:
        query = query.where(tuple_(*columns).in_(candidates))
    try:
        with engine.connect() as conn:
            verified = frozenset(
                (str(row[0]), str(row[1]), str(row[2]))
                for row in conn.execute(query)
                if not is_material_copy(str(row[1]), str(row[2]))
            )
    except SQLAlchemyError:
        raise HTTPException(503, "普通病历机构归属暂不可核验") from None
    candidate_set = set(candidates)
    return frozenset(ident for ident in verified if ident in candidate_set)


def verified_current_institute(actor, institute, requested, patient, visit):
    scope = ordinary_scope_for_actor(actor, institute)
    if scope and requested == scope.raw_institute and patient and visit:
        identity = tuple_(literal(requested), literal(patient), literal(visit))
        try:
            with clinical.get_engine().connect() as conn:
                if conn.scalar(select(identity.in_(scope.receipt_keys()))):
                    return requested
        except SQLAlchemyError:
            raise HTTPException(503, "普通病历机构归属暂不可核验") from None
    raise HTTPException(403, "无权访问其他机构病历数据")

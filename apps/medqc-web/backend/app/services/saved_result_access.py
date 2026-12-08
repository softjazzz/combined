"""保存结果入口的机构授权；账号角色与机构只取持久 owner。"""

import json

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from ..core.clinical_defaults import get_clinical_defaults
from .defect_rectification_service import RectificationError, _person


_DONGHUA_TABLES = ("admission_record", "discharge_record")
_COORDINATES = ("institute_id", "patient_id", "visit_id")


def _resolve_saved_result_institute_scope(
    actor_id: str,
    *,
    allow_department_readonly: bool = False,
) -> str | None:
    """None 仅表示持久账号具有全局角色，不以请求中的角色或机构兜底。"""
    from ..database.connection import SessionLocal

    if not isinstance(actor_id, str) or not actor_id.strip():
        raise HTTPException(403, "缺少可信账号身份")
    try:
        if SessionLocal is None:
            raise RuntimeError("account_store_unavailable")
        with SessionLocal() as session:
            actor = _person(session, actor_id.strip())
        roles = set(actor["roles"])
        raw_inst = actor.get("institute_id")
        if isinstance(raw_inst, str) and raw_inst and not raw_inst.strip():
            if "sync_admin" in roles:
                return None
            raise HTTPException(403, "账号缺少可信机构范围")
        actor_institute_id = raw_inst.strip() if isinstance(raw_inst, str) else ""
        # 统一全局视角条件：仅 sync_admin 或未绑定院区的 admin/super_admin 具备全局视角。
        if ("sync_admin" in roles) or (
            bool(roles & {"admin", "super_admin"}) and not actor_institute_id
        ):
            return None
        management_roles = {"admin", "super_admin", "qc_manager"}
        allowed_roles = (
            management_roles | {"dept_qc", "dept_director"}
            if allow_department_readonly
            else management_roles
        )
        if not (roles & allowed_roles):
            raise HTTPException(403, "无权读取质控结果")
        if not isinstance(raw_inst, str) or not raw_inst.strip() or raw_inst != raw_inst.strip():
            raise HTTPException(403, "账号缺少可信机构范围")
        if not (roles & management_roles):
            raw_dept = actor.get("department")
            if not isinstance(raw_dept, str) or not raw_dept.strip():
                raise HTTPException(403, "账号缺少可信科室范围")
        return raw_inst
    except RectificationError:
        raise HTTPException(403, "账号或机构权限无效") from None
    except HTTPException:
        raise
    except Exception:
        # 数据库异常不回显连接串、SQL或账号内部信息，也不按请求角色兜底。
        raise HTTPException(503, "账号机构权限来源暂不可用") from None


def saved_result_institute_scope(actor_id: str) -> str | None:
    """None 仅表示持久账号具有全局角色，不以请求中的角色或机构兜底。"""
    return _resolve_saved_result_institute_scope(actor_id, allow_department_readonly=False)


def check_saved_result_institute(
    scope: str | None,
    institute_id: str,
    *,
    visit_id: str | None = None,
    patient_id: str | None = None,
) -> None:
    if not isinstance(institute_id, str) or not institute_id.strip() or institute_id != institute_id.strip():
        raise HTTPException(403, "缺少可信病历机构范围")
    if scope is not None and scope != institute_id:
        if institute_id == "CUSTOMER_TEST":
            from .medical_records.detail_service import resolve_customer_test_owner_institute

            owner_inst = resolve_customer_test_owner_institute(
                visit_id=visit_id,
                patient_id=patient_id,
            )
            if owner_inst is not None and owner_inst == scope:
                return
        raise HTTPException(403, "无权读取其他机构质控结果")


def require_saved_result_institute(
    actor_id: str,
    institute_id: str,
    *,
    visit_id: str | None = None,
    patient_id: str | None = None,
) -> None:
    check_saved_result_institute(
        saved_result_institute_scope(actor_id),
        institute_id,
        visit_id=visit_id,
        patient_id=patient_id,
    )


def result_view_needs_donghua_proof(
    actor_id: str,
    institute_id: str,
    *,
    visit_id: str | None = None,
    patient_id: str | None = None,
) -> bool:
    """只有查看结果可以使用已确认的东华单院来源，并允许科室只读角色查看本科室结果；其他操作沿用各自的权限。"""
    try:
        scope = saved_result_institute_scope(actor_id)
    except HTTPException as exc:
        if exc.status_code != 403 or exc.detail != "无权读取质控结果":
            raise
        scope = _resolve_saved_result_institute_scope(
            actor_id, allow_department_readonly=True
        )
    return scope_needs_donghua_result_proof(
        scope,
        institute_id,
        visit_id=visit_id,
        patient_id=patient_id,
    )


def scope_needs_donghua_result_proof(
    scope: str | None,
    institute_id: str,
    *,
    visit_id: str | None = None,
    patient_id: str | None = None,
) -> bool:
    defaults = get_clinical_defaults()
    if (scope != institute_id and scope == defaults.hospital_name
            and institute_id == defaults.saved_result_case_institute):
        return True
    check_saved_result_institute(
        scope,
        institute_id,
        visit_id=visit_id,
        patient_id=patient_id,
    )
    return False


def _saved_job_material_owner(session, jobs, job_id, identity):
    from ..database.clinical_connection import ClinicalSourceConfigurationError
    from .clinical_sources import saved_snapshot
    from .material_job_lineage import resolve_material_job_id

    def lookup(key):
        return session.execute(select(
            jobs.c.id, jobs.c.created_by, jobs.c.parent_job_id, jobs.c.job_kind,
            jobs.c.child_job_ids_json, jobs.c.filters_json,
        ).where(jobs.c.id == key)).mappings().one_or_none()

    row = lookup(job_id)
    try:
        filters = json.loads(row["filters_json"]) if row else {}
        if not isinstance(filters, dict) or not any(
            isinstance(ref, dict) and tuple(ref.get(k) for k in _COORDINATES) == identity
            for ref in filters.get("record_refs", ())
        ):
            raise ValueError
        return saved_snapshot(filters), resolve_material_job_id(row, lookup)
    except (ValueError, TypeError, KeyError, ClinicalSourceConfigurationError):
        raise HTTPException(403, "缺少可核验的历史结果机构归属") from None


def require_selected_donghua_job(
    session, jobs, job_id, identity, *, expected_binding: str | None = None
):
    from ..database import clinical_connection as clinical

    source, material_job = _saved_job_material_owner(session, jobs, job_id, identity)
    if source["id"] != "independent_cdm":
        raise HTTPException(403, "缺少可核验的历史结果机构归属")
    if expected_binding is not None and (
        not expected_binding or source.get("binding") != expected_binding
    ):
        raise HTTPException(403, "缺少可核验的历史结果机构归属")
    with clinical.selected(source):
        return require_donghua_frozen_result(material_job, identity, source["binding"])


def selected_history_material_is_available(session, jobs, job_id, identity, *, require_donghua_proof):
    """从原作业谱系读取冻结材料，缺失或不能核验时跳过该轮。"""
    from ..database import clinical_connection as clinical
    from . import case_material_snapshot as material

    try:
        if require_donghua_proof:
            return bool(require_selected_donghua_job(session, jobs, job_id, identity))
        source, material_job = _saved_job_material_owner(session, jobs, job_id, identity)
        with clinical.selected(source):
            snapshot = material.load(material_job, identity)
        schema = snapshot.get("schema") if snapshot else None
        return bool(isinstance(schema, str) and schema
                    and (source["id"] != "independent_cdm" or schema == "cdm"))
    except HTTPException as error:
        if error.status_code not in {403, 503}:
            raise
        return False
    except material.MaterialSnapshotError:
        return False


def require_donghua_frozen_result(job_id: str, identity: tuple, binding: str) -> dict:
    """返回已核验的同一份冻结材料，供历史文书直接读取。"""
    from . import case_material_snapshot as material
    from .cdm_publication_evidence import target_hash

    denied = HTTPException(403, "缺少可核验的历史结果机构归属")
    defaults = get_clinical_defaults()
    epoch = defaults.saved_result_epoch
    if (not epoch or not identity or identity[0] != defaults.saved_result_case_institute
            or (defaults.saved_result_binding_override and binding != defaults.saved_result_binding_override)):
        raise denied
    try:
        state = material.load(job_id, identity)
    except material.MaterialSnapshotError:
        raise denied from None
    if (not state or state.get("schema") != "cdm" or state.get("binding") != binding
            or state.get("identity") != list(identity)):
        raise denied
    automatic = state.get("automatic_material")
    publication = automatic.get("publication") if isinstance(automatic, dict) else None
    if not isinstance(publication, dict) or not isinstance(publication.get("rows"), dict):
        raise denied
    digest = target_hash(dict(zip(_COORDINATES, identity)))
    if publication.get("status") in {"metadata_permission_unconfirmed", "metadata_unavailable",
                                     "metadata_contract_unconfirmed"}:
        # 旧快照可能没有操作账本的列权限。仅对专属院区已绑定的基础表核对归属，
        # 当前投递回执只用于决定谁可查看；历史结果与正文始终取自原任务。
        if (binding and binding == defaults.saved_result_receipt_binding and publication["rows"] == {}
                and _verify_donghua_delivery_owner(state, identity, digest, binding=binding, epoch=epoch)):
            return state
        raise denied
    if publication.get("status") != "metadata_available":
        raise denied
    verified = False
    for table in _DONGHUA_TABLES:
        entries = publication["rows"].get(table, [])
        if not isinstance(entries, list):
            raise denied
        for entry in entries:
            if not isinstance(entry, dict):
                raise denied
            if entry.get("status") != "receipt_verified":
                continue
            receipt, operation = entry.get("receipt") or {}, entry.get("operation") or {}
            if (not isinstance(receipt, dict) or not isinstance(operation, dict)
                    or entry.get("target_key_hash") != digest or receipt.get("target_key_hash") != digest
                    or receipt.get("source_epoch") != epoch or operation.get("source_epoch") != epoch
                    or operation.get("interface_name") != "web." + table):
                raise denied
            verified = True
    if not verified:
        raise denied
    return state


def _verify_donghua_delivery_owner(state, identity, digest, *, binding: str, epoch: str):
    from ..database import clinical_connection as clinical

    tables = state.get("tables")
    if not isinstance(tables, dict):
        return False
    interfaces = set()
    for table in _DONGHUA_TABLES:
        rows = tables.get(table, [])
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or tuple(row.get(k) for k in _COORDINATES) != identity
            for row in rows
        ):
            return False
        if rows:
            interfaces.add("web." + table)
    if not interfaces or clinical.source_binding() != binding:
        return False
    try:
        engine = clinical.get_engine()
        if engine is None:
            return False
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                conn.exec_driver_sql("SET LOCAL statement_timeout=3000")
                records = conn.execute(text("""
                    SELECT r.interface_name, r.source_epoch, r.generation,
                           (c.source_epoch=r.source_epoch AND c.activation=r.activation
                            AND c.mapping_hash=r.mapping_hash) AS matches_contract
                    FROM sync_delivery.receipt r LEFT JOIN sync_delivery.contract c
                      ON c.interface_name=r.interface_name
                    WHERE r.target_key_hash=:digest
                      AND r.interface_name IN ('web.admission_record','web.discharge_record')
                    LIMIT 3
                """), {"digest": digest}).mappings().all()
    except (SQLAlchemyError, clinical.ClinicalSourceConfigurationError):
        raise HTTPException(503, "机构归属回执暂不可核验") from None
    seen = set()
    for record in records:
        interface = record["interface_name"]
        if (interface in seen or str(record["source_epoch"]) != epoch
                or record["matches_contract"] is not True or not record["generation"] or record["generation"] < 1):
            return False
        seen.add(interface)
    return bool(seen & interfaces)


def require_retry_record_institutes(actor_id: str, record_refs: object) -> None:
    """每次重试重新读取账号权限；旧任务创建者身份不等于当前机构授权。"""
    scope = saved_result_institute_scope(actor_id)
    if not isinstance(record_refs, list) or not record_refs:
        raise HTTPException(403, "重试任务缺少可信病历范围")
    for ref in record_refs:
        if not isinstance(ref, dict) or not all(isinstance(ref.get(key), str) and ref[key].strip()
                for key in ("institute_id", "patient_id", "visit_id")):
            raise HTTPException(403, "重试任务缺少可信病历范围")
        check_saved_result_institute(scope, ref["institute_id"])

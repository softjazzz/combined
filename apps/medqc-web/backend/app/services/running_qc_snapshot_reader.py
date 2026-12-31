"""运行病历质控历史结果与冻结病历原文快照统一读取服务（A4 + A5）。

权威复用边界：
- 病例三坐标身份：``app.services.case_identity.CaseRef``；
- 原文快照存储与校验：``app.services.case_material_snapshot``（``load_reference`` / ``load``）；
- 历史批任务只读尝试：``CustomQCWorkspaceService.get_batch_job_attempt``（严禁用 ``get_batch_job`` 防重试替换历史 T18）
  与 ``get_batch_job_luxian_0609_record_result``；
- 父子分片与重试血缘定位：``app.services.material_job_lineage.resolve_material_job_id``（T19）；
- 统一角色投影：``app.services.qc_workspace.result_role_projection``（T13）。

安全与正确性不变量：
- 绝不吞掉 ``ImportError`` / ``MaterialSnapshotError`` / 数据库读取异常并伪装为「未保存快照」；
- 显式传入的 ``job_id`` 必须属于所选 ``qc_date`` 正式冻结批次或其合法根/分片血缘，错配立即拒绝（T11）；
- 071 冻结快照路径与完整批次路径均独立核验原文快照（T12/T20），且统一走权威角色投影（T13）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from typing import Any, Callable, Optional

import sqlalchemy as sa

from ..database import connection as db_conn
from . import case_material_snapshot
from .case_identity import CaseRef
from .custom_qc_workspace_service import (
    CustomQCWorkspaceService,
    customer_safe_projection_key,
)
from .material_job_lineage import MaterialLineageError, resolve_material_job_id
from .qc_workspace.result_role_projection import (
    is_restricted_result_viewer,
    project_saved_result,
)


RESTRICTED_EMPTY_VISIBILITY_NOTICE = (
    "当前视角仅展示已确认问题（S02），无可见项不代表全部合规。"
)

_TABLE_TITLE_MAP: dict[str, str] = {
    "admission_record": "入院记录",
    "first_course_record": "首次病程记录",
    "daily_course_record": "日常病程记录",
    "consultation_record": "会诊记录",
    "surgery_record": "手术记录",
    "discharge_record": "出院记录",
    "death_record": "死亡记录",
    "rescue_record": "抢救记录",
    "exam_item_report": "检查报告",
    "labtest_item_report": "检验报告",
    "pathology_exam_report": "病理报告",
    "inpat_order": "住院医嘱",
}


class SnapshotReadError(RuntimeError):
    """历史结果或原文快照真实读取异常（禁止伪装为未保存快照）。"""


class SnapshotBatchMismatchError(ValueError):
    """请求传入的 job_id 与所选 qc_date 正式冻结批次及其合法血缘不匹配（T11）。"""


@dataclass(frozen=True)
class HistoricalJobLineageResolution:
    """所选质控日正式批次对应的结果任务与材料任务血缘解析结果。"""

    authoritative_job_id: Optional[str]
    root_job_id: Optional[str]
    target_shard_job_id: Optional[str]
    material_job_id: Optional[str]
    allowed_job_ids: frozenset[str]
    target_job: Optional[dict[str, Any]]


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _default_workspace_service() -> CustomQCWorkspaceService:
    return CustomQCWorkspaceService(readonly=True)


def _batch_jobs_table_exists(workspace: Any) -> bool:
    """判断当前数据库是否已初始化 custom_qc_batch_jobs 表（隔离 SQLite 单测可能未建此表）。"""
    # 若调用方显式注入了测试替身或自定义 workspace，则直接走其方法
    if not isinstance(workspace, CustomQCWorkspaceService):
        return True
    factory = getattr(db_conn, "SessionLocal", None)
    if factory is None:
        return False
    try:
        with factory() as session:
            conn = session.connection() if hasattr(session, "connection") else session.get_bind()
            if conn is None:
                return False
            insp = sa.inspect(conn)
            schema = getattr(workspace._batch_job_table, "schema", None)
            if insp.has_table("custom_qc_batch_jobs", schema=schema):
                return True
            if schema is not None and insp.has_table("custom_qc_batch_jobs", schema=None):
                return True
            return False
    except Exception as exc:
        raise SnapshotReadError(f"检查历史批任务表可用性失败: {exc}") from exc


def _load_attempt_with_raw_filters(
    workspace: Any,
    job_id: str,
) -> Optional[dict[str, Any]]:
    """严格经 get_batch_job_attempt 读取单次历史尝试（禁止 get_batch_job 替换），并在可用时补齐 raw filters_json 供血缘校验。"""
    norm_id = _safe_str(job_id)
    if not norm_id:
        return None
    if not _batch_jobs_table_exists(workspace):
        return None
    getter = getattr(workspace, "get_batch_job_attempt", None)
    if not callable(getter):
        raise SnapshotReadError("批任务服务缺少只读历史尝试入口 get_batch_job_attempt")
    try:
        try:
            job = getter(job_id=norm_id, created_by=None)
        except TypeError:
            job = getter(norm_id)
    except Exception as exc:
        raise SnapshotReadError(f"读取历史批任务尝试失败 job_id={norm_id}: {exc}") from exc
    if job is None:
        return None
    if not isinstance(job, Mapping):
        raise SnapshotReadError(f"历史批任务尝试返回格式异常 job_id={norm_id}")
    result = dict(job)
    # 若该尝试含 retry_lineage 且需要原始 filters_json 校验哈希，则从批任务表只读补齐 _claim_filters_json
    if (
        isinstance(workspace, CustomQCWorkspaceService)
        and "filters_json" not in result
        and "_claim_filters_json" not in result
        and isinstance(result.get("filters"), Mapping)
        and result["filters"].get("retry_lineage") is not None
    ):
        factory = getattr(db_conn, "SessionLocal", None)
        if factory is not None:
            with factory() as session:
                raw_row = (
                    session.execute(
                        sa.select(workspace._batch_job_table.c.filters_json).where(
                            workspace._batch_job_table.c.id == norm_id
                        )
                    )
                    .mappings()
                    .first()
                )
                if raw_row and isinstance(raw_row.get("filters_json"), str):
                    result["_claim_filters_json"] = raw_row["filters_json"]
    return result


def _job_has_record_refs(job: Mapping[str, Any]) -> bool:
    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    raw_refs = filters.get("record_refs")
    if not isinstance(raw_refs, list):
        raw_refs = job.get("record_refs")
    return isinstance(raw_refs, list) and len(raw_refs) > 0


def _job_contains_case(job: Mapping[str, Any], identity: tuple[str, str, str]) -> bool:
    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    raw_refs = filters.get("record_refs")
    if not isinstance(raw_refs, list):
        raw_refs = job.get("record_refs")
    if not isinstance(raw_refs, list):
        return False
    for raw in raw_refs:
        if not isinstance(raw, Mapping):
            continue
        tri = (
            _safe_str(raw.get("institute_id")),
            _safe_str(raw.get("patient_id")),
            _safe_str(raw.get("visit_id") or raw.get("record_id")),
        )
        if tri == identity:
            return True
    return False


def _collect_run_candidate_job_ids(
    official_run: Optional[Mapping[str, Any]],
    case_row: Optional[Mapping[str, Any]],
) -> tuple[Optional[str], list[str]]:
    """收集所选日期正式批次登记的根任务与全部分片任务编号。"""
    candidates: list[str] = []

    def _push(val: Any) -> None:
        text = _safe_str(val)
        if text and text not in candidates:
            candidates.append(text)

    root_job_id: Optional[str] = None
    if isinstance(official_run, Mapping):
        run_batch_id = _safe_str(official_run.get("batch_job_id")) or None
        root_job_id = run_batch_id
        _push(run_batch_id)
        summary = official_run.get("summary") if isinstance(official_run.get("summary"), Mapping) else {}
        shards = summary.get("shards") if isinstance(summary.get("shards"), Mapping) else {}
        for sid in shards.get("shard_job_ids") or []:
            _push(sid)
        _push(summary.get("root_job_id"))

    if isinstance(case_row, Mapping):
        _push(case_row.get("latest_job_id"))
        if not root_job_id:
            root_job_id = _safe_str(case_row.get("latest_job_id")) or None

    return root_job_id, candidates


def _job_record_ref_identities(job: Mapping[str, Any]) -> set[tuple[str, str, str]]:
    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    raw_refs = filters.get("record_refs")
    if not isinstance(raw_refs, list):
        raw_refs = job.get("record_refs")
    identities: set[tuple[str, str, str]] = set()
    if not isinstance(raw_refs, list):
        return identities
    for raw in raw_refs:
        if not isinstance(raw, Mapping):
            continue
        tri = (
            _safe_str(raw.get("institute_id")),
            _safe_str(raw.get("patient_id")),
            _safe_str(raw.get("visit_id") or raw.get("record_id")),
        )
        if all(tri):
            identities.add(tri)
    return identities


def _official_shard_job_ids(official_run: Optional[Mapping[str, Any]]) -> list[str]:
    if not isinstance(official_run, Mapping):
        return []
    summary = official_run.get("summary") if isinstance(official_run.get("summary"), Mapping) else {}
    shards = summary.get("shards") if isinstance(summary.get("shards"), Mapping) else {}
    result: list[str] = []
    for sid in shards.get("shard_job_ids") or []:
        text = _safe_str(sid)
        if text and text not in result:
            result.append(text)
    return result


def _is_verified_scheduled_leaf_shard_root(
    job: Mapping[str, Any],
    official_run: Optional[Mapping[str, Any]],
) -> bool:
    """判断任务是否为真实全院定时分片产生的首片根任务（job_kind=leaf 且挂载 child_job_ids）。"""
    job_id = _safe_str(job.get("id"))
    if not job_id:
        return False
    if _safe_str(job.get("job_kind"), default="leaf").lower() != "leaf":
        return False
    if _safe_str(job.get("parent_job_id")):
        return False
    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    if filters.get("retry_lineage") is not None or _safe_str(filters.get("parent_job_id")):
        return False
    daily_sched = filters.get("daily_schedule")
    if not isinstance(daily_sched, Mapping):
        return False
    if _safe_str(daily_sched.get("trigger_mode")).lower() != "scheduled":
        return False
    sched_root = _safe_str(daily_sched.get("root_job_id"))
    if sched_root and sched_root != job_id:
        return False
    shard_index = daily_sched.get("shard_index")
    if shard_index is not None:
        try:
            if int(shard_index) != 0:
                return False
        except (TypeError, ValueError):
            return False
    child_ids = [_safe_str(c) for c in (job.get("child_job_ids") or []) if _safe_str(c)]
    declared_shards = _official_shard_job_ids(official_run)
    if not child_ids and len(declared_shards) <= 1:
        return False
    if declared_shards and job_id not in declared_shards:
        return False
    return True


def _verify_scheduled_leaf_shard_link(
    *,
    child_job: Mapping[str, Any],
    root_job: Mapping[str, Any],
    official_run: Optional[Mapping[str, Any]],
    identity: tuple[str, str, str],
    lookup_attempt: Callable[[str], Optional[dict[str, Any]]],
) -> str:
    """严格校验真实全院定时分片（leaf -> root leaf）同组血缘、临床源、权限及三键唯一归属。

    验证通过后返回权威材料归属任务编号（root_job_id，与 batch_worker 写入规则一致）；
    任一校验失败立即抛出 ``SnapshotReadError``，绝不跨任务借用材料。
    """
    from .clinical_sources import saved_snapshot
    from ..database.clinical_connection import ClinicalSourceConfigurationError

    child_id = _safe_str(child_job.get("id"))
    root_id = _safe_str(root_job.get("id"))
    if not child_id or not root_id or child_id == root_id:
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_identity_invalid")
    if _safe_str(child_job.get("job_kind"), default="leaf").lower() != "leaf":
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_kind_invalid")
    if not _is_verified_scheduled_leaf_shard_root(root_job, official_run):
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_root_invalid")

    child_filters = child_job.get("filters") if isinstance(child_job.get("filters"), Mapping) else {}
    root_filters = root_job.get("filters") if isinstance(root_job.get("filters"), Mapping) else {}
    if child_filters.get("retry_lineage") is not None:
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_retry_lineage_conflict")
    row_parent = _safe_str(child_job.get("parent_job_id"))
    filter_parent = _safe_str(child_filters.get("parent_job_id"))
    if row_parent != root_id or (filter_parent and filter_parent != root_id):
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_parent_mismatch")

    root_children = [_safe_str(c) for c in (root_job.get("child_job_ids") or []) if _safe_str(c)]
    if child_id not in root_children:
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_not_registered_in_root")

    declared_shards = _official_shard_job_ids(official_run)
    if declared_shards and (root_id not in declared_shards or child_id not in declared_shards):
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_not_in_official_group")

    child_sched = child_filters.get("daily_schedule")
    root_sched = root_filters.get("daily_schedule")
    if not isinstance(child_sched, Mapping) or not isinstance(root_sched, Mapping):
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_schedule_metadata_missing")
    if _safe_str(child_sched.get("trigger_mode")).lower() != "scheduled":
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_trigger_mode_invalid")
    if _safe_str(child_sched.get("root_job_id")) != root_id:
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_root_job_id_mismatch")
    try:
        child_idx = int(child_sched.get("shard_index"))
    except (TypeError, ValueError):
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_index_invalid") from None
    if child_idx < 1:
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_index_invalid")
    for field in ("shard_total", "source_id", "qc_date"):
        c_val = _safe_str(child_sched.get(field))
        r_val = _safe_str(root_sched.get(field))
        if c_val and r_val and c_val != r_val:
            raise SnapshotReadError(f"历史定时分片血缘校验失败: shard_{field}_mismatch")

    # 保持与 material_job_lineage._same_scope 同等级别的创建者与临床源一致性校验
    if not _safe_str(child_job.get("created_by")) or _safe_str(child_job.get("created_by")) != _safe_str(
        root_job.get("created_by")
    ):
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_owner_mismatch")
    try:
        same_source = saved_snapshot(dict(child_filters)) == saved_snapshot(dict(root_filters))
    except (ValueError, ClinicalSourceConfigurationError):
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_clinical_source_invalid") from None
    if not same_source:
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_clinical_source_mismatch")

    # 校验目标病例三键在同组分片中归属唯一，防止跨片重复或错配归属
    child_refs = _job_record_ref_identities(child_job)
    if not child_refs:
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_case_identity_missing")
    if all(identity):
        if identity not in child_refs:
            raise SnapshotBatchMismatchError(
                f"请求的批次分片（{child_id}）不包含目标病历，已拒绝错配读取"
            )
        group_ids: list[str] = [root_id, *root_children]
        for sid in declared_shards:
            if sid not in group_ids:
                group_ids.append(sid)
        owners: list[str] = []
        for sid in group_ids:
            doc = root_job if sid == root_id else (child_job if sid == child_id else lookup_attempt(sid))
            if isinstance(doc, Mapping) and identity in _job_record_ref_identities(doc):
                owners.append(sid)
        if owners != [child_id]:
            raise SnapshotReadError("历史定时分片血缘校验失败: shard_case_ownership_not_unique")

    return root_id


def _assert_unique_case_ownership_in_scheduled_group(
    *,
    root_job: Mapping[str, Any],
    owner_job_id: str,
    official_run: Optional[Mapping[str, Any]],
    identity: tuple[str, str, str],
    lookup_attempt: Callable[[str], Optional[dict[str, Any]]],
) -> None:
    if not all(identity):
        return
    root_id = _safe_str(root_job.get("id"))
    group_ids: list[str] = [root_id]
    for cid in root_job.get("child_job_ids") or []:
        text = _safe_str(cid)
        if text and text not in group_ids:
            group_ids.append(text)
    for sid in _official_shard_job_ids(official_run):
        if sid not in group_ids:
            group_ids.append(sid)
    owners: list[str] = []
    for sid in group_ids:
        doc = root_job if sid == root_id else lookup_attempt(sid)
        if isinstance(doc, Mapping) and identity in _job_record_ref_identities(doc):
            owners.append(sid)
    if len(owners) > 1 or (owners and owners[0] != owner_job_id):
        raise SnapshotReadError("历史定时分片血缘校验失败: shard_case_ownership_not_unique")


def resolve_historical_job_lineage(
    *,
    official_run: Optional[Mapping[str, Any]],
    case_row: Optional[Mapping[str, Any]],
    identity: tuple[str, str, str],
    requested_job_id: Optional[str] = None,
    workspace: Any = None,
) -> HistoricalJobLineageResolution:
    """严格绑定所选 qc_date 正式冻结批次及其合法根/分片血缘，拒绝跨日/越权错配 job_id（T11/T18/T19）。"""
    ws = workspace if workspace is not None else _default_workspace_service()
    req_job_id = _safe_str(requested_job_id)
    root_job_id, candidate_ids = _collect_run_candidate_job_ids(official_run, case_row)

    attempt_cache: dict[str, Optional[dict[str, Any]]] = {}

    def _lookup_attempt(jid: str) -> Optional[dict[str, Any]]:
        key = _safe_str(jid)
        if not key:
            return None
        if key not in attempt_cache:
            attempt_cache[key] = _load_attempt_with_raw_filters(ws, key)
        return attempt_cache[key]

    allowed_ids: set[str] = set(candidate_ids)

    # 展开已登记根任务下的合法子分片（支持非首片分片定位 T19）
    expanded_queue = list(candidate_ids)
    seen_expand: set[str] = set()
    while expanded_queue:
        cur_id = expanded_queue.pop(0)
        if cur_id in seen_expand:
            continue
        seen_expand.add(cur_id)
        job_doc = _lookup_attempt(cur_id)
        if not isinstance(job_doc, Mapping):
            continue
        parent_id = _safe_str(job_doc.get("parent_job_id"))
        if parent_id:
            allowed_ids.add(parent_id)
            if not root_job_id:
                root_job_id = parent_id
        for child_id in job_doc.get("child_job_ids") or []:
            cid = _safe_str(child_id)
            if cid:
                allowed_ids.add(cid)
                if cid not in seen_expand:
                    expanded_queue.append(cid)

    # T11 严格防错配：前端显式传入 job_id 时必须命中该日期冻结批次或其合法根/子分片血缘，
    # 且若显式传入的是非 parent 子/叶分片，必须实际包含目标病例，严禁静默改读其他分片并错标 job_id！
    target_job: Optional[dict[str, Any]] = None
    if req_job_id:
        if not allowed_ids or req_job_id not in allowed_ids:
            raise SnapshotBatchMismatchError(
                f"请求的批次编号（{req_job_id}）与所选质控日正式冻结批次不匹配，已拒绝跨日或未授权读取"
            )
        req_doc = _lookup_attempt(req_job_id)
        if isinstance(req_doc, Mapping):
            req_kind = _safe_str(req_doc.get("job_kind"), default="leaf").lower()
            is_scheduled_shard_root = _is_verified_scheduled_leaf_shard_root(req_doc, official_run)
            if req_kind != "parent" and not is_scheduled_shard_root:
                if all(identity) and _job_has_record_refs(req_doc) and not _job_contains_case(req_doc, identity):
                    raise SnapshotBatchMismatchError(
                        f"请求的批次分片（{req_job_id}）不包含目标病历，已拒绝错配读取"
                    )
                target_job = req_doc
            elif is_scheduled_shard_root:
                # 真实全院定时分片：首片本身为 leaf 且承载首片病例，同时挂载后续分片 child_job_ids
                if all(identity) and _job_contains_case(req_doc, identity):
                    _assert_unique_case_ownership_in_scheduled_group(
                        root_job=req_doc,
                        owner_job_id=req_job_id,
                        official_run=official_run,
                        identity=identity,
                        lookup_attempt=_lookup_attempt,
                    )
                    target_job = req_doc
                else:
                    matched_shards: list[dict[str, Any]] = []
                    shard_scan_ids: list[str] = []
                    for cid in req_doc.get("child_job_ids") or []:
                        text = _safe_str(cid)
                        if text and text not in shard_scan_ids:
                            shard_scan_ids.append(text)
                    for sid in _official_shard_job_ids(official_run):
                        if sid != req_job_id and sid not in shard_scan_ids:
                            shard_scan_ids.append(sid)
                    for child_id in shard_scan_ids:
                        child_doc = _lookup_attempt(child_id)
                        if isinstance(child_doc, Mapping) and all(identity) and _job_contains_case(child_doc, identity):
                            matched_shards.append(child_doc)
                    if len(matched_shards) > 1:
                        raise SnapshotReadError("历史定时分片血缘校验失败: shard_case_ownership_not_unique")
                    if len(matched_shards) == 1:
                        target_job = matched_shards[0]
                    elif all(identity) and _job_has_record_refs(req_doc):
                        raise SnapshotBatchMismatchError(
                            f"请求的批次（{req_job_id}）及其已登记分片不包含目标病历，已拒绝错配读取"
                        )
                    else:
                        target_job = req_doc
            else:
                # 传入 parent 根任务时，扫描其全部子分片定位真实承载该病例的分片（T19）
                for child_id in req_doc.get("child_job_ids") or []:
                    child_doc = _lookup_attempt(_safe_str(child_id))
                    if isinstance(child_doc, Mapping) and all(identity) and _job_contains_case(child_doc, identity):
                        target_job = child_doc
                        break
                if target_job is None:
                    if all(identity) and _job_has_record_refs(req_doc) and not _job_contains_case(req_doc, identity):
                        raise SnapshotBatchMismatchError(
                            f"请求的批次（{req_job_id}）不包含目标病历，已拒绝错配读取"
                        )
                    target_job = req_doc

    # 未显式指定 job_id（或指定 job_id 无批任务表记录，仅 071/快照）时，定位承载该病例的分片或根任务
    if target_job is None and not req_job_id:
        ordered_search: list[str] = []
        for cid in candidate_ids:
            if cid not in ordered_search:
                ordered_search.append(cid)
        for aid in sorted(allowed_ids):
            if aid not in ordered_search:
                ordered_search.append(aid)

        # 先寻找包含该病例三坐标的 child/leaf 分片（T19：非首片分片）
        matched_leaf_shards: list[dict[str, Any]] = []
        for cid in ordered_search:
            doc = _lookup_attempt(cid)
            if not isinstance(doc, Mapping):
                continue
            kind = _safe_str(doc.get("job_kind"), default="leaf").lower()
            if kind != "parent" and all(identity) and _job_contains_case(doc, identity):
                matched_leaf_shards.append(doc)
        if len(matched_leaf_shards) > 1:
            raise SnapshotReadError("历史定时分片血缘校验失败: shard_case_ownership_not_unique")
        if len(matched_leaf_shards) == 1:
            target_job = matched_leaf_shards[0]
        # 若未在子分片命中，回退到首个已存在的批任务尝试（如 parent 则再查其子分片）
        if target_job is None:
            for cid in ordered_search:
                doc = _lookup_attempt(cid)
                if isinstance(doc, Mapping):
                    kind = _safe_str(doc.get("job_kind"), default="leaf").lower()
                    if kind == "parent":
                        for child_id in doc.get("child_job_ids") or []:
                            child_doc = _lookup_attempt(_safe_str(child_id))
                            if isinstance(child_doc, Mapping) and all(identity) and _job_contains_case(child_doc, identity):
                                target_job = child_doc
                                break
                        if target_job is not None:
                            break
                    target_job = doc
                    break

    target_shard_job_id = (
        _safe_str(target_job.get("id"))
        if isinstance(target_job, Mapping)
        else (req_job_id or (candidate_ids[0] if candidate_ids else None))
    )
    resolved_root_job_id = root_job_id or target_shard_job_id

    # 通过权威 material_job_lineage.resolve_material_job_id 解析真实材料归属任务编号（T19）；
    # 若为真实全院定时分片（leaf -> root leaf），则严格按同组血缘与三键唯一归属校验并绑定根任务材料。
    material_job_id: Optional[str] = resolved_root_job_id or target_shard_job_id
    if isinstance(target_job, Mapping):
        try:
            material_job_id = resolve_material_job_id(target_job, _lookup_attempt)
            if _is_verified_scheduled_leaf_shard_root(target_job, official_run):
                _assert_unique_case_ownership_in_scheduled_group(
                    root_job=target_job,
                    owner_job_id=_safe_str(target_job.get("id")),
                    official_run=official_run,
                    identity=identity,
                    lookup_attempt=_lookup_attempt,
                )
        except MaterialLineageError as exc:
            filters = target_job.get("filters") if isinstance(target_job.get("filters"), Mapping) else {}
            parent_id = _safe_str(target_job.get("parent_job_id") or filters.get("parent_job_id"))
            if (
                parent_id
                and filters.get("retry_lineage") is None
                and _safe_str(target_job.get("job_kind"), default="leaf").lower() == "leaf"
            ):
                parent_doc = _lookup_attempt(parent_id)
                if isinstance(parent_doc, Mapping) and _is_verified_scheduled_leaf_shard_root(
                    parent_doc, official_run
                ):
                    material_job_id = _verify_scheduled_leaf_shard_link(
                        child_job=target_job,
                        root_job=parent_doc,
                        official_run=official_run,
                        identity=identity,
                        lookup_attempt=_lookup_attempt,
                    )
                    resolved_root_job_id = parent_id
                else:
                    raise SnapshotReadError(f"历史批任务材料血缘校验失败: {exc}") from exc
            elif (
                target_job.get("parent_job_id")
                or filters.get("parent_job_id")
                or filters.get("retry_lineage") is not None
            ):
                raise SnapshotReadError(f"历史批任务材料血缘校验失败: {exc}") from exc
            else:
                material_job_id = _safe_str(target_job.get("id")) or resolved_root_job_id

    # 始终标记真实承载结果的分片/批次编号（绝不将其他分片编号错标在结果上）
    authoritative_job_id = target_shard_job_id or resolved_root_job_id or req_job_id
    return HistoricalJobLineageResolution(
        authoritative_job_id=authoritative_job_id,
        root_job_id=resolved_root_job_id,
        target_shard_job_id=target_shard_job_id,
        material_job_id=material_job_id,
        allowed_job_ids=frozenset(allowed_ids),
        target_job=target_job,
    )


def project_snapshot_items_for_viewer(
    items: Sequence[Mapping[str, Any]],
    *,
    current_user: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], Optional[str]]:
    """统一走权威 result_role_projection 投影历史快照明细（A5 / T13）。

    普通医生与受限演示账号仅保留已确认问题（S02 / status == non_compliant），
    绝不泄露 S01/S03 及工程诊断字段；过滤后为空时返回明确提示，严禁推定全部合规。
    """
    restricted = is_restricted_result_viewer(current_user)
    normalized_rows: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        row = dict(raw)
        bcode = _safe_str(row.get("business_status_code")).upper()
        st = _safe_str(row.get("status") or row.get("result_status")).lower()
        if not st and bcode:
            st = {
                "S01": "compliant",
                "S02": "non_compliant",
                "S03": "not_applicable",
                "S04": "data_gap",
                "S05": "uncertain",
                "S06": "not_executed",
                "S07": "technical_error",
            }.get(bcode, "")
            if st:
                row["status"] = st
        normalized_rows.append(row)

    projected = project_saved_result(
        {"items": normalized_rows},
        restricted=restricted,
        single_record=True,
    )
    projected_items = list(projected.get("items") or [])
    visibility_notice = (
        RESTRICTED_EMPTY_VISIBILITY_NOTICE
        if (restricted and not projected_items)
        else None
    )
    return projected_items, visibility_notice


def load_historical_batch_job_result_with_meta(
    *,
    job_id: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    current_user: Mapping[str, Any],
    workspace: Any = None,
    target_job: Optional[Mapping[str, Any]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """仅按精确历史尝试读取该批次已保存结果，并返回降级诊断元数据。

    当底层完整结果返回 ``technical_error`` 等损坏/异常状态时，不静默吞掉，
    而是显式返回 ``(None, degradation_info)``，供调用方在降级展示 071 冻结日报事实时附带明确提示。
    """
    normalized_job_id = _safe_str(job_id)
    if not normalized_job_id:
        return None, None
    ws = workspace if workspace is not None else _default_workspace_service()
    job = dict(target_job) if isinstance(target_job, Mapping) else _load_attempt_with_raw_filters(ws, normalized_job_id)
    if not isinstance(job, Mapping):
        return None, None
    actual_job_id = _safe_str(job.get("id") or job.get("job_id"))
    if actual_job_id != normalized_job_id:
        return None, None

    ref = CaseRef(
        institute_id=_safe_str(institute_id),
        patient_id=_safe_str(patient_id),
        visit_id=_safe_str(visit_id),
    )
    try:
        projection_key = customer_safe_projection_key()
        raw_result = ws.get_batch_job_luxian_0609_record_result(
            job=job,
            ref=ref,
            projection_key=projection_key,
        )
    except Exception as exc:
        raise SnapshotReadError(
            f"读取历史批次单病历结果失败 job_id={normalized_job_id}: {exc}"
        ) from exc

    if not isinstance(raw_result, Mapping):
        return None, None
    raw_state = _safe_str(raw_result.get("state")).lower()
    if raw_state != "ready":
        if raw_state and raw_state not in {"not_found", "missing", "pending", "queued", "empty"}:
            return None, {
                "degraded": True,
                "state": raw_state,
                "reason_code": _safe_str(
                    raw_result.get("reason_code"), default="canonical_result_unavailable"
                ),
            }
        return None, None
    if _safe_str(raw_result.get("job_id")) != normalized_job_id:
        return None, {
            "degraded": True,
            "state": "job_id_mismatch",
            "reason_code": "canonical_result_job_id_mismatch",
        }
    items = raw_result.get("items")
    if not isinstance(items, list) or not items:
        return None, None

    restricted = is_restricted_result_viewer(current_user)
    projected = project_saved_result(
        dict(raw_result),
        restricted=restricted,
        single_record=True,
    )
    projected["read_only"] = True
    return projected, None


def try_load_historical_batch_job_result(
    *,
    job_id: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    current_user: Mapping[str, Any],
    workspace: Any = None,
    target_job: Optional[Mapping[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """仅按精确历史尝试（get_batch_job_attempt）读取该批次已保存结果，绝不回退最新重试或吞掉真实读取异常。"""
    projected, _degradation = load_historical_batch_job_result_with_meta(
        job_id=job_id,
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=visit_id,
        current_user=current_user,
        workspace=workspace,
        target_job=target_job,
    )
    return projected


def check_historical_document_snapshot(
    *,
    job_id: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    fallback_job_id: Optional[str] = None,
) -> tuple[bool, Optional[dict[str, Any]], Optional[str]]:
    """通过 case_material_snapshot.load_reference 独立核验历史原文快照存在性（绝不吞异常）。

    返回 ``(exists, reference_meta, resolved_material_job_id)``。
    """
    identity = (_safe_str(institute_id), _safe_str(patient_id), _safe_str(visit_id))
    candidates: list[str] = []
    for cand in (job_id, fallback_job_id):
        norm = _safe_str(cand)
        if norm and norm not in candidates:
            candidates.append(norm)
    if not candidates or not all(identity):
        return False, None, None

    for candidate_job_id in candidates:
        try:
            ref_meta = case_material_snapshot.load_reference(candidate_job_id, identity)
        except case_material_snapshot.MaterialSnapshotError as exc:
            raise SnapshotReadError(
                f"历史病历原文快照引用校验失败（{exc}）"
            ) from exc
        except Exception as exc:
            raise SnapshotReadError(f"检查历史病历原文快照失败: {exc}") from exc
        if isinstance(ref_meta, Mapping) and ref_meta.get("fingerprint"):
            return True, dict(ref_meta), candidate_job_id

    return False, None, candidates[0]


def _extract_documents_from_material_snapshot(
    snapshot: Mapping[str, Any],
    *,
    identity: tuple[str, str, str],
) -> list[dict[str, Any]]:
    """将 case-material-v1 冻结快照内容规范化为只读病历文书列表。"""
    docs: list[dict[str, Any]] = []

    # 1. 标准 documents 列表或容器
    raw_docs_container = snapshot.get("documents")
    raw_docs_list: Any = None
    if isinstance(raw_docs_container, Mapping):
        raw_docs_list = raw_docs_container.get("documents")
    elif isinstance(raw_docs_container, Sequence) and not isinstance(raw_docs_container, (str, bytes)):
        raw_docs_list = raw_docs_container

    if isinstance(raw_docs_list, Sequence) and not isinstance(raw_docs_list, (str, bytes)):
        for idx, raw_doc in enumerate(raw_docs_list, start=1):
            if not isinstance(raw_doc, Mapping):
                continue
            src_table = _safe_str(raw_doc.get("source_table") or raw_doc.get("document_type") or raw_doc.get("doc_type"))
            title = _safe_str(
                raw_doc.get("title")
                or raw_doc.get("document_name")
                or _TABLE_TITLE_MAP.get(src_table)
                or src_table
                or f"冻结文书 {idx}"
            )
            content = _safe_str(
                raw_doc.get("content")
                or raw_doc.get("record_content")
                or raw_doc.get("text")
                or raw_doc.get("body")
            )
            record_time = _safe_str(
                raw_doc.get("record_time")
                or raw_doc.get("record_datetime")
                or raw_doc.get("submit_time")
                or raw_doc.get("report_time")
            )
            docs.append(
                {
                    "document_id": _safe_str(raw_doc.get("document_id") or raw_doc.get("id"), default=f"snap-doc-{idx}"),
                    "title": title,
                    "document_type": _safe_str(raw_doc.get("document_type") or src_table or "clinical_document"),
                    "source_table": src_table or "snapshot_documents",
                    "record_time": record_time or None,
                    "content": content,
                }
            )

    # 2. 结构化临床表 tables（case_material_snapshot 标准物化格式）
    tables = snapshot.get("tables")
    if not docs and isinstance(tables, Mapping):
        for table_name, rows in tables.items():
            if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
                continue
            table_key = _safe_str(table_name)
            base_title = _TABLE_TITLE_MAP.get(table_key, table_key)
            for idx, row in enumerate(rows, start=1):
                if not isinstance(row, Mapping):
                    continue
                if str(row.get("is_deleted") or "").strip().lower() in {"1", "true", "yes"}:
                    continue
                rec_time = _safe_str(
                    row.get("record_time")
                    or row.get("record_datetime")
                    or row.get("report_datetime")
                    or row.get("report_time")
                    or row.get("submit_time")
                )
                primary_text = _safe_str(
                    row.get("content")
                    or row.get("record_content")
                    or row.get("body")
                    or row.get("exam_conclusion")
                    or row.get("report_content")
                )
                if not primary_text:
                    # 拼接非元数据字段为只读文本摘要
                    parts: list[str] = []
                    skip_keys = {
                        "institute_id",
                        "patient_id",
                        "visit_id",
                        "is_deleted",
                        "_source_table",
                    }
                    for k, v in row.items():
                        if k in skip_keys or v is None or str(v).strip() == "":
                            continue
                        parts.append(f"{k}: {v}")
                    primary_text = "\n".join(parts)
                if not primary_text:
                    continue
                docs.append(
                    {
                        "document_id": _safe_str(
                            row.get("document_id") or row.get("report_id") or row.get("id"),
                            default=f"{table_key}-{idx}",
                        ),
                        "title": _safe_str(row.get("title") or row.get("document_name"), default=base_title),
                        "document_type": table_key,
                        "source_table": table_key,
                        "record_time": rec_time or None,
                        "content": primary_text,
                    }
                )

    # 3. 简洁冻结快照体（例如仅含 body / text / content 字段的合成或归档快照）
    if not docs:
        body_text = _safe_str(
            snapshot.get("body") or snapshot.get("content") or snapshot.get("text")
        )
        if body_text:
            docs.append(
                {
                    "document_id": f"{identity[2]}-snapshot-body",
                    "title": _safe_str(snapshot.get("title"), default="当日冻结病历快照"),
                    "document_type": "frozen_material_snapshot",
                    "source_table": "case_material_snapshot",
                    "record_time": _safe_str(snapshot.get("captured_at") or snapshot.get("record_time")) or None,
                    "content": body_text,
                }
            )
        else:
            # 快照确实存在但不含标准正文键时，如实序列化只读内容而不伪装缺失
            filtered_view = {
                k: v
                for k, v in snapshot.items()
                if k not in {"protocol", "binding", "fingerprint", "identity"}
            }
            if filtered_view:
                docs.append(
                    {
                        "document_id": f"{identity[2]}-snapshot-raw",
                        "title": "当日冻结病历快照",
                        "document_type": "frozen_material_snapshot",
                        "source_table": "case_material_snapshot",
                        "record_time": _safe_str(snapshot.get("captured_at")) or None,
                        "content": json.dumps(filtered_view, ensure_ascii=False, indent=2, default=str),
                    }
                )

    return docs


def load_historical_document_snapshot(
    *,
    job_id: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    fallback_job_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """通过 case_material_snapshot.load 严格读取历史保存病历原文（绝不回退 current）。

    无快照返回 ``None``；校验/完整性/IO 异常抛出 ``SnapshotReadError``。
    """
    identity = (_safe_str(institute_id), _safe_str(patient_id), _safe_str(visit_id))
    candidates: list[str] = []
    for cand in (job_id, fallback_job_id):
        norm = _safe_str(cand)
        if norm and norm not in candidates:
            candidates.append(norm)
    if not candidates or not all(identity):
        return None

    for candidate_job_id in candidates:
        try:
            ref_meta = case_material_snapshot.load_reference(candidate_job_id, identity)
            if ref_meta is None:
                continue
            snapshot = case_material_snapshot.load(candidate_job_id, identity)
        except case_material_snapshot.MaterialSnapshotError as exc:
            raise SnapshotReadError(
                f"历史病历原文快照读取校验失败（{exc}）"
            ) from exc
        except Exception as exc:
            raise SnapshotReadError(f"读取历史病历原文快照失败: {exc}") from exc

        if snapshot is None:
            continue
        if not isinstance(snapshot, Mapping):
            raise SnapshotReadError("历史病历原文快照内容格式异常")

        documents = _extract_documents_from_material_snapshot(snapshot, identity=identity)
        return {
            "material_job_id": candidate_job_id,
            "fingerprint": _safe_str(snapshot.get("fingerprint") or ref_meta.get("fingerprint")) or None,
            "captured_at": _safe_str(ref_meta.get("captured_at") or snapshot.get("captured_at")) or None,
            "documents": documents,
        }

    return None


__all__ = [
    "HistoricalJobLineageResolution",
    "RESTRICTED_EMPTY_VISIBILITY_NOTICE",
    "SnapshotBatchMismatchError",
    "SnapshotReadError",
    "check_historical_document_snapshot",
    "load_historical_document_snapshot",
    "project_snapshot_items_for_viewer",
    "resolve_historical_job_lineage",
    "try_load_historical_batch_job_result",
]

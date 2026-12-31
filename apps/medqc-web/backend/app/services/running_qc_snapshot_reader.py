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
            if req_kind != "parent":
                if all(identity) and _job_has_record_refs(req_doc) and not _job_contains_case(req_doc, identity):
                    raise SnapshotBatchMismatchError(
                        f"请求的批次分片（{req_job_id}）不包含目标病历，已拒绝错配读取"
                    )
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
        for cid in ordered_search:
            doc = _lookup_attempt(cid)
            if not isinstance(doc, Mapping):
                continue
            kind = _safe_str(doc.get("job_kind"), default="leaf").lower()
            if kind != "parent" and all(identity) and _job_contains_case(doc, identity):
                target_job = doc
                break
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

    # 通过权威 material_job_lineage.resolve_material_job_id 解析真实材料归属任务编号（T19）
    material_job_id: Optional[str] = resolved_root_job_id or target_shard_job_id
    if isinstance(target_job, Mapping):
        try:
            material_job_id = resolve_material_job_id(target_job, _lookup_attempt)
        except MaterialLineageError as exc:
            # 仅当尝试确实带 parent/retry_lineage 却血缘损坏时视为错误，禁止借用他任务材料
            filters = target_job.get("filters") if isinstance(target_job.get("filters"), Mapping) else {}
            if (
                target_job.get("parent_job_id")
                or filters.get("parent_job_id")
                or filters.get("retry_lineage") is not None
            ):
                raise SnapshotReadError(f"历史批任务材料血缘校验失败: {exc}") from exc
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
    normalized_job_id = _safe_str(job_id)
    if not normalized_job_id:
        return None
    ws = workspace if workspace is not None else _default_workspace_service()
    job = dict(target_job) if isinstance(target_job, Mapping) else _load_attempt_with_raw_filters(ws, normalized_job_id)
    if not isinstance(job, Mapping):
        return None
    actual_job_id = _safe_str(job.get("id") or job.get("job_id"))
    if actual_job_id != normalized_job_id:
        return None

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
        return None
    if _safe_str(raw_result.get("state")).lower() != "ready":
        return None
    if _safe_str(raw_result.get("job_id")) != normalized_job_id:
        return None
    items = raw_result.get("items")
    if not isinstance(items, list) or not items:
        return None

    restricted = is_restricted_result_viewer(current_user)
    projected = project_saved_result(
        dict(raw_result),
        restricted=restricted,
        single_record=True,
    )
    projected["read_only"] = True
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

from app.services.case_material_snapshot import MaterialSnapshotError
from app.services.material_admission import safe_material_failure
from typing import List, Dict, Any, Literal, Mapping, Optional, Sequence

from collections import OrderedDict
import asyncio
import copy
import threading
import time
import uuid
import json
import hashlib
import logging
import os
import stat
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from fastapi import APIRouter, Body, HTTPException, Query, Request, Depends
from fastapi.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from datetime import date, datetime, timedelta, timezone

from ..services.luxian_0609.phase_scope import get_luxian_0609_acceptance_only_rule_ids
from ..services.sample_validation_rule_sets import get_luxian_0609_customer_delivery_rule_ids
from ..core.response import success_response, error_response, get_trace_id, ErrorCode, StatusCode
from ..core.audit import audit_event
from ..services.sichuan_qc_service import SichuanQCService
from ..services.llm_config_loader import LLMConfigLoader
from ..services.qc_input_adapters import evaluate_running_final_bundle
from ..services.fast_screen_qc import (
    normalize_execution_strategy,
)
from ..services.detached_task_runner import submit_detached_task
from ..services.qc_dispatch.dispatcher import (
    QCDispatchEntrypointError,
    assert_new_qc_task_dispatch_ready,
    should_submit_detached_qc_task,
)
from ..services.qc_dispatch.repository import QCDispatchSchemaUnavailable
from ..services.qc_rule_sets import get_sichuan_rule_set, list_sichuan_rule_sets
from ..services.luxian_0609 import (
    LUXIAN_0609_RULE_SET_KEY,
    LUXIAN_0609_RULE_SET_NAME,
    build_luxian_0609_package_plan_from_settings,
    filter_luxian_0609_rules_by_documents,
    get_luxian_0609_rule,
    load_luxian_0609_dependency_inventory,
    load_luxian_0609_rules,
    review_luxian_0609_batch_job,
)
from ..services.qc_workspace.result_role_projection import project_saved_result
from ..services.luxian_0609_rule_catalog import attach_luxian_0609_customer_policy
from ..services.sc_rule_launch_tier import (
    load_sc_intrinsic_launch_tier_map,
    resolve_sc_intrinsic_launch_tier,
)
from ..core.supabase_client import get_supabase
from ..core.settings import get_settings
from ..core.security import (
    require_admin,
    require_global_qc_rule_admin,
    require_roles,
    get_current_user,
)
from ..services.product_activation import require_product_activation
from ..services.custom_qc_workspace_service import (
    CustomQCWorkspaceService,
    LX0609_CUSTOMER_RESULT_CONTRACT_ERROR,
    customer_safe_projection_key,
    is_sample_validation_batch_job,
    project_batch_job_overview,
    project_customer_safe_batch_job,
    resolve_batch_job_origin,
)
from ..services.luxian_0609_result_export_service import (
    export_filtered_record_results_workbook,
    export_single_record_result_html,
)
from ..services.custom_qc_sample_pool_service import CustomQCSamplePoolService
from ..services.luxian_0609.remediation_draft import generate_remediation_draft
from ..services.luxian_0609.remediation_copy_control import (
    RemediationCopyControlConflict,
    RemediationCopyControlError,
    is_remediation_copy_enabled,
    load_remediation_copy_control,
    save_remediation_copy_control,
)
from ..services.luxian_0609.remediation_copy_materials import (
    load_job_bound_frozen_material,
)
from ..services.luxian_0609.remediation_copy_registry import (
    REMEDIATION_COPY_RULE_IDS,
)
from ..services.luxian_0609.remediation_copy_service import (
    build_disabled_remediation_copy_payload,
    build_remediation_copy_payload,
)
from ..schemas.qc_sichuan import QcResultFeedbackRequest
from ..services.qc_workspace.result_feedback_demo_store import (
    ResultFeedbackDemoConflict,
    ResultFeedbackDemoNotFound,
    ResultFeedbackDemoStore,
    ResultFeedbackDemoStoreUnavailable,
    contains_sensitive_feedback_text,
)
from ..services.case_identity import CaseRef, case_refs_from_records
from ..services.luxian_0609.evaluation_horizon import (
    build_record_evaluation_horizon_snapshot,
)
from ..services.luxian_0609.surgery_procedure_catalog import (
    CATALOG_VERSION as SURGERY_PROCEDURE_CATALOG_VERSION,
    OPERATION_CATEGORIES,
    SURGERY_CATEGORY,
    load_surgery_procedure_catalog,
)
from ..services.qc_reference_catalog_service import (
    LX0609_REFERENCE_CATALOGS_FILTER_KEY,
    activate_live_institute_catalogs,
    capture_catalog_snapshots_for_institutes,
)
from ..services.luxian_0609.rule_decision_settings import (
    assert_luxian_0609_customer_native_delivery_ready,
    capture_luxian_0609_task_settings,
    capture_luxian_0609_task_runtime,
    LX0609_TASK_SETTINGS_FILTER_KEY,
    LX0609_TASK_RUNTIME_FILTER_KEY,
    resolve_mainline_rule_decision_settings,
)
from ..services.luxian_0609.native_package import (
    assert_luxian_0609_formal_package_plan_native_only,
)
from ..services.luxian_0609.phase_scope import (
    PAUSED_CUSTOMER_RULE_REASONS_FILTER_KEY,
    freeze_luxian_0609_paused_rule_reasons,
    partition_luxian_0609_rule_scope,
)
from ..services.sample_validation_rule_sets import (
    LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS,
    LUXIAN_0916_QC_RULE_SET_KEY,
    is_workspace_batch_draft_id,
)
from ..services.sichuan_workspace_batch_worker import (
    _assert_luxian_0609_formal_customer_rule_ids,
    _luxian_0609_rollback_rule_ids,
    _enforce_sc_source_guard,
    _resolve_workspace_bundle_scene,
    _normalize_quality_profile,
    _normalize_bucket_strategy,
    _normalize_refine_threshold,
    _normalize_batch_output_mode,
    _normalize_max_refine_candidates,
    _normalize_run_mode,
    _build_record_status_counts as _build_record_status_counts,
    _build_result_performance_profile,
    _sanitize_trace_value,
    _result_diagnostic_trace,
    run_sichuan_workspace_batch_job,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/qc/sichuan", tags=["qc-sichuan"])

# 任务详情返回 409 时附带的任务状态响应头（需在 CORS expose_headers 中暴露）
BATCH_JOB_STATUS_HEADER = "X-Batch-Job-Status"


@router.get("/surgery-procedure-catalog")
async def surgery_procedure_catalog(
    request: Request,
    keyword: str = Query(default="", max_length=100, description="手术操作编码或名称"),
    category: str = Query(default="", description="手术或操作分类"),
    effective_level: str = Query(default="", description="生效手术等级"),
    source: str = Query(default="", description="等级口径来源"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "qc_staff", "sync_admin", "super_admin")
    ),
):
    """分页查询质控引擎正在使用的手术/操作分级目录（兼容入口，自动叠加当前院区有效覆盖）。"""

    institute_id = ""
    try:
        from ..services.saved_result_access import saved_result_institute_scope

        scoped = await run_in_threadpool(
            saved_result_institute_scope, _current_user_id(current_user)
        )
        institute_id = str(scoped or "").strip()
    except Exception:
        institute_id = ""

    with activate_live_institute_catalogs(institute_id):
        catalog = load_surgery_procedure_catalog()
    normalized_keyword = str(keyword or "").strip().casefold()
    normalized_category = str(category or "").strip()
    normalized_level = str(effective_level or "").strip()
    normalized_source = str(source or "").strip()

    filtered = [
        item
        for item in catalog
        if (
            not normalized_keyword
            or normalized_keyword in item.code.casefold()
            or normalized_keyword in item.name.casefold()
        )
        and (
            not normalized_category
            or item.category == normalized_category
            or (
                normalized_category == "operation"
                and item.category in OPERATION_CATEGORIES
            )
        )
        and (not normalized_level or item.effective_level == normalized_level)
        and (not normalized_source or item.source == normalized_source)
    ]
    level_rank = {"四级": 4, "三级": 3, "二级": 2, "一级": 1}
    filtered.sort(
        key=lambda item: (
            item.category != SURGERY_CATEGORY,
            -level_rank.get(item.effective_level, 0),
            item.code,
        )
    )
    start = (page - 1) * page_size
    page_items = filtered[start : start + page_size]

    surgery_count = sum(item.category == SURGERY_CATEGORY for item in catalog)
    level_four_count = sum(
        item.category == SURGERY_CATEGORY and item.effective_level == "四级"
        for item in catalog
    )
    source_labels = {
        "hospital_override": "本院覆盖",
        "hospital_custom": "本院新增",
        "hospital_performance": "院内绩效分配",
        "national_catalog": "2025年国家临床版目录",
    }
    return success_response(
        data={
            "version": SURGERY_PROCEDURE_CATALOG_VERSION,
            "policy": {
                "level_priority": "院内绩效分配优先于2025年国家临床版手术分级目录",
                "conditional_level_four": "条件四级按四级手术执行",
                "category_boundary": "治疗性操作、诊断性操作不按手术触发；介入治疗按手术触发",
            },
            "summary": {
                "total": len(catalog),
                "surgery": surgery_count,
                "operation": len(catalog) - surgery_count,
                "level_four_surgery": level_four_count,
            },
            "filter_options": {
                "categories": [SURGERY_CATEGORY, *sorted(OPERATION_CATEGORIES)],
                "levels": ["四级", "三级", "二级", "一级"],
                "sources": [
                    {"value": key, "label": label}
                    for key, label in source_labels.items()
                ],
            },
            "items": [
                {
                    "code": item.code,
                    "name": item.name,
                    "category": item.category,
                    "effective_level": item.effective_level,
                    "raw_level": item.raw_level,
                    "source": item.source,
                    "source_label": source_labels.get(item.source, "国家目录"),
                }
                for item in page_items
            ],
            "total": len(filtered),
            "page": page,
            "page_size": page_size,
            "total_pages": (len(filtered) + page_size - 1) // page_size,
        },
        message="获取手术操作分级目录成功",
        trace_id=get_trace_id(request),
    )








def _luxian_0609_compatibility_rule_ids(
    customer_rule_ids: List[str] | tuple[str, ...],
    *,
    settings: Any,
) -> tuple[str, ...]:
    """按当前族开关计算仍会进入兼容链的旧执行规则。"""

    if not customer_rule_ids:
        return ()
    settings = resolve_mainline_rule_decision_settings(settings)
    if not getattr(settings, "LUXIAN_0609_CUSTOMER_AGGREGATION_ENABLED", False):
        return _luxian_0609_rollback_rule_ids(customer_rule_ids)
    plan = build_luxian_0609_package_plan_from_settings(
        inventory=load_luxian_0609_dependency_inventory(),
        selected_rule_ids=customer_rule_ids,
        settings=settings,
    )
    return plan.compatibility_execution_rule_ids

# 全局服务实例（将在启动时初始化）
service: Optional[SichuanQCService] = None
_rule_source_monitor_task: Optional[asyncio.Task] = None












def _build_workspace_record_scene_snapshot(
    records: Sequence[Dict[str, Any]],
    *,
    query_scope: str,
    primary_documents_only: bool = False,
) -> List[Dict[str, str]]:
    from ..services.luxian_0609.clinical_material_policy import clinical_record_scene
    snapshot: List[Dict[str, str]] = []
    for record in records:
        record_id = str(record.get("record_id") or record.get("visit_id") or "").strip()
        if not record_id:
            continue
        record_ref = CaseRef.from_mapping(record)
        normalized_record_scene = (clinical_record_scene(record) if primary_documents_only
                                   else str(record.get("scope") or "").strip().lower())
        record_scene = (
            normalized_record_scene
            if normalized_record_scene in {"running", "final"}
            else "unknown"
        )
        snapshot.append(
            {
                "record_id": record_id,
                **(
                    {
                        **record_ref.as_dict(),
                        "record_key": record_ref.as_key(),
                    }
                    if all(record_ref)
                    else {}
                ),
                "record_scene": record_scene,
                **({"scene_policy": record["qc_scene_policy"],
                    "scene_reason": record["qc_scene_reason"],
                    "scene_source": record["qc_scene_source"],
                    "scene_verified_at": record["qc_scene_verified_at"],
                    "discharge_state": record["qc_discharge_state"],
                    "discharge_time_status": record["qc_discharge_time_status"]}
                   if "qc_scene_policy" in record else {}),
                "resolved_scene": (
                    record_scene if primary_documents_only
                    else _resolve_workspace_bundle_scene(query_scope=query_scope, record_scope=normalized_record_scene)
                ),
                "discharge_snapshot": str(
                    (record.get("qc_discharge_datetime") if primary_documents_only and "qc_admission_datetime" in record
                     else record.get("discharge_datetime") or record.get("discharge_date")) or ""
                ).strip(),
            }
        )
    return sorted(snapshot, key=lambda item: item.get("record_key") or item["record_id"])


async def _rule_source_monitor_loop() -> None:
    while True:
        try:
            settings = get_settings()
            interval_seconds = max(15, int(getattr(settings, "QC_SC_RULE_SOURCE_MONITOR_INTERVAL_SECONDS", 60) or 60))
            qc_service = await get_qc_service()
            # 监控任务仅告警，不在此处阻断请求。
            qc_service.assert_sc_rule_source_ready(
                context="rules_source_monitor",
                block_batch=False,
            )
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("规则来源巡检异常: %s", exc, exc_info=True)
            await asyncio.sleep(30)


def start_rule_source_monitor() -> None:
    global _rule_source_monitor_task
    settings = get_settings()
    enabled = bool(getattr(settings, "QC_SC_RULE_SOURCE_MONITOR_ENABLED", False)) or str(settings.ENV or "").strip().lower() == "production"
    if not enabled:
        return
    if _rule_source_monitor_task and not _rule_source_monitor_task.done():
        return
    loop = asyncio.get_running_loop()
    _rule_source_monitor_task = loop.create_task(_rule_source_monitor_loop(), name="qc-rule-source-monitor")
    logger.info("已启动 SC 规则来源巡检任务")


async def stop_rule_source_monitor() -> None:
    global _rule_source_monitor_task
    task = _rule_source_monitor_task
    _rule_source_monitor_task = None
    if not task:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

async def init_qc_service():
    """初始化质控服务，从数据库加载配置"""
    global service
    # Loader 本身只在明确没有持久配置时选择 env；身份损坏或读取失败必须原样
    # 失败关闭，不能在 HTTP/Worker 外层再次吞错并悄悄切到另一 Provider。
    config = await LLMConfigLoader.load_config(config_name="default", user_id=None)
    service = SichuanQCService(config)
    logger.info(
        "✅ 四川质控服务初始化成功: model=%s, source=%s",
        service.client.model,
        service.client.config_source,
    )

async def get_qc_service() -> SichuanQCService:
    """
    依赖注入：获取配置好的质控服务实例

    Returns:
        使用数据库配置的SichuanQCService实例
    """
    global service
    from ..services.llm_endpoint_settings import snapshot
    endpoint_version = snapshot()["version"]
    current_version = (getattr(getattr(service, "client", None), "endpoint_settings_snapshot", {}) or {}).get("version", 0)
    if service is None or current_version != endpoint_version:
        # 替换服务引用，不就地改动已经领取任务的客户端。
        await init_qc_service()
    return service


class SichuanEvaluateRequest(BaseModel):
    document_id: str
    document_content: Optional[str] = None
    document_type: Optional[str] = "病程记录"
    document_types: Optional[List[str]] = None
    rule_ids: Optional[List[str]] = None
    bundle_input: Optional[Dict[str, Any]] = None
    use_multi_document_mode: Optional[bool] = False
    patient_info: Optional[Dict[str, str]] = None
    documents_by_type: Optional[Dict[str, Any]] = None
    # Optional preloaded grouped rules from frontend
    rules_by_document_type: Optional[Dict[str, List[Dict[str, Any]]]] = None
    # Optional LLM overrides for experimentation
    model: Optional[str] = None
    provider: Optional[str] = None
    # Persistence control (default on)
    persist: Optional[bool] = True
    # Prompt optimization mode (default: plan_a)
    prompt_mode: Optional[str] = "plan_a"
    # ── 质控引擎高级配置（前端高级设置面板） ──
    # 每批发给 LLM 的最大规则数（分段模式）
    max_rules_per_batch: Optional[int] = None
    # LLM 最大并发调用数（分段模式）
    max_concurrency: Optional[int] = None
    # LLM 温度参数
    temperature: Optional[float] = None
    # LLM 最大输出 token 数
    max_tokens: Optional[int] = None


class SichuanBatchDocument(BaseModel):
    document_id: str
    document_content: str
    document_type: Optional[str] = "病程记录"


class SichuanBatchRequest(BaseModel):
    documents: List[SichuanBatchDocument]


class SichuanBundleEvaluateRequest(BaseModel):
    scene: Optional[str] = None
    institute_id: Optional[str] = None
    patient_id: Optional[str] = None
    visit_id: Optional[str] = None
    bundle_input: Optional[Dict[str, Any]] = None
    rule_ids: Optional[List[str]] = None
    model: Optional[str] = None
    schema: Optional[str] = "public"


class SichuanRuleVisitEvaluateRequest(BaseModel):
    rule_id: str
    institute_id: str
    patient_id: str
    visit_id: str
    source_schema: Optional[str] = None
    bundle_schema: Optional[str] = "public"
    force_refresh_bundle: Optional[bool] = False
    model: Optional[str] = None


class SichuanWorkspaceBatchJobCreateRequest(BaseModel):
    diagnostic_capture: bool = False
    rule_ids: Optional[List[str]] = None
    rule_set_key: Optional[str] = None
    execution_strategy: Optional[str] = None
    quality_profile: Optional[str] = None
    bucket_strategy: Optional[str] = None
    batch_output_mode: Optional[str] = None
    enable_selective_refine: Optional[bool] = None
    refine_confidence_threshold: Optional[float] = None
    max_refine_candidates: Optional[int] = None
    scope: str = "final"
    sync_scope: Literal["all", "today_inpatient"] = "all"
    department: Optional[str] = None
    doctor: Optional[str] = None
    date_field: str = "discharge"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    keyword: Optional[str] = None
    record_ids: Optional[List[str]] = None
    record_refs: Optional[List[Dict[str, str]]] = None
    run_mode: Optional[str] = None


class Luxian0609RecordResultExportRequest(BaseModel):
    scope: Literal["all", "running", "final"] = "all"
    department: Optional[str] = None
    doctor: Optional[str] = None
    date_field: Literal["visit", "admission", "discharge"] = "admission"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    keyword: Optional[str] = None
    record_refs: Optional[List[Dict[str, str]]] = None


class SaveQCResultRequest(BaseModel):
    mode: str
    document_type: str
    rule_ids: List[str]
    medical_text: Optional[str] = None  # 原始病历文本
    medical_text_length: int
    stats: Dict[str, Any]
    performance: Dict[str, Any]
    results: Optional[List[Dict[str, Any]]] = None
    payload: Optional[Dict[str, Any]] = None
    document_id: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    model: Optional[str] = None  # 使用的模型名称


_SAVED_QC_RESULT_ADMIN_ROLES = {"admin", "sync_admin", "super_admin"}


def _saved_qc_results_directory() -> Path:
    """文件型历史质控结果的唯一存储根目录。"""

    return Path(__file__).resolve().parent.parent / "storage" / "qc_results"


def _normalize_saved_qc_result_id(value: str) -> str:
    """仅接受服务端生成的规范 UUID，杜绝把路由参数当作路径或 glob。"""

    normalized = str(value or "").strip().lower()
    try:
        parsed = str(uuid.UUID(normalized))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=404, detail="质控结果不存在") from exc
    if parsed != normalized:
        raise HTTPException(status_code=404, detail="质控结果不存在")
    return parsed


def _can_read_all_saved_qc_results(current_user: Optional[Dict[str, Any]]) -> bool:
    return bool(_extract_user_roles(current_user).intersection(_SAVED_QC_RESULT_ADMIN_ROLES))


def _can_read_saved_qc_result(data: Dict[str, Any], current_user: Dict[str, Any]) -> bool:
    if _can_read_all_saved_qc_results(current_user):
        return True
    owner_id = str(data.get("created_by") or "").strip()
    return bool(owner_id) and owner_id == _current_user_id(current_user)


def _saved_qc_result_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    """兼容历史空值，避免保存了 ``payload: null`` 的旧文件导致读取 500。"""

    payload = data.get("payload")
    return payload if isinstance(payload, dict) else {}


def _saved_qc_result_model(data: Dict[str, Any]) -> Optional[str]:
    payload = _saved_qc_result_payload(data)
    evaluation_summary = payload.get("evaluation_summary")
    evaluation_summary = evaluation_summary if isinstance(evaluation_summary, dict) else {}
    llm_info = payload.get("llm_info") or data.get("llm_info") or {}
    llm_info = llm_info if isinstance(llm_info, dict) else {}
    return data.get("model") or evaluation_summary.get("model") or llm_info.get("model")


def _is_saved_qc_result_file_within_directory(filepath: Path, base_dir: Path) -> bool:
    try:
        # 结果目录内的符号链接或 Windows 重解析点也不得作为可读取结果入口，
        # 即使其解析后仍落在目录内。
        file_stat = filepath.lstat()
        if filepath.is_symlink() or (
            getattr(file_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return False
        return stat.S_ISREG(file_stat.st_mode) and filepath.parent.resolve() == base_dir.resolve()
    except OSError:
        return False


def _saved_qc_result_file_identity(file_stat: os.stat_result) -> tuple[int, int]:
    """返回打开前后必须保持一致的目录项身份。"""

    return (file_stat.st_dev, file_stat.st_ino)


def _read_saved_qc_result_file(filepath: Path, base_dir: Path) -> Any:
    """从已绑定身份的描述符读取历史结果，阻止检查后路径被替换。

    ``detail``、``history``、``latest`` 共用这一边界：先拒绝链接、重解析点、
    非普通文件和目录外路径；随后以 ``lstat -> open -> fstat/lstat`` 绑定初始
    目录项、打开描述符和当前目录项为同一文件，最后才解析 JSON。
    """

    initial_stat = filepath.lstat()
    if filepath.is_symlink() or (
        getattr(initial_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise OSError("历史质控结果不允许使用链接或重解析点")
    if not stat.S_ISREG(initial_stat.st_mode):
        raise OSError("历史质控结果必须是普通文件")
    if filepath.parent.resolve() != base_dir.resolve():
        raise OSError("历史质控结果位于存储目录之外")

    open_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    file_descriptor = os.open(filepath, open_flags)
    try:
        opened_stat = os.fstat(file_descriptor)
        current_stat = filepath.lstat()
        if filepath.is_symlink() or (
            getattr(current_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise OSError("历史质控结果在读取期间变为链接或重解析点")
        if not stat.S_ISREG(opened_stat.st_mode) or not stat.S_ISREG(current_stat.st_mode):
            raise OSError("历史质控结果在读取期间不再是普通文件")
        initial_identity = _saved_qc_result_file_identity(initial_stat)
        if (
            _saved_qc_result_file_identity(opened_stat) != initial_identity
            or _saved_qc_result_file_identity(current_stat) != initial_identity
        ):
            raise OSError("历史质控结果在读取期间被替换")

        with os.fdopen(file_descriptor, "r", encoding="utf-8", closefd=False) as file:
            return json.load(file)
    finally:
        os.close(file_descriptor)


def _saved_qc_result_sort_mtime(filepath: Path) -> float:
    """排序不得跟随链接；并发消失的目录项排到末尾后由受控读取跳过。"""

    try:
        return filepath.lstat().st_mtime
    except OSError:
        return float("-inf")


def _load_saved_qc_result_by_id(result_id: str) -> Optional[Dict[str, Any]]:
    """在唯一根目录内按规范 UUID 精确定位，不使用用户输入拼接路径。"""

    base_dir = _saved_qc_results_directory()
    if not base_dir.exists():
        return None
    candidates = [base_dir / f"{result_id}.json"]
    candidates.extend(
        sorted(
            base_dir.glob(f"{result_id}_*.json"),
            key=_saved_qc_result_sort_mtime,
            reverse=True,
        )
    )
    for candidate in candidates:
        try:
            data = _read_saved_qc_result_file(candidate, base_dir)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取质控结果文件失败 %s: %s", candidate, exc)
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("id") or "").strip().lower() == result_id:
            return data
    return None


def _grade_from_rate(rate: float) -> str:
    return "A" if rate >= 90 else "B" if rate >= 75 else "C"


def _current_user_id(current_user: Dict[str, Any]) -> str:
    return (
        str(current_user.get("id") or current_user.get("user_id") or current_user.get("username") or "")
        .strip()
        or "anonymous"
    )


def _is_workspace_batch_job(job: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(job, dict):
        return False
    return is_workspace_batch_draft_id(job.get("draft_id"))


def _compact_workspace_summary(summary: Dict[str, Any], rule_results: List[Dict[str, Any]]) -> Dict[str, Any]:
    compact_summary = dict(summary)
    issue_summaries: List[Dict[str, Any]] = []
    for rule_result in rule_results:
        if not isinstance(rule_result, dict):
            continue
        for item in list(rule_result.get("items") or []):
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or item.get("result_status") or "").strip().lower()
            if status not in {
                "non_compliant",
                "ai_suggested_non_compliant",
                "data_gap",
                "uncertain",
                "not_executed",
                "technical_error",
            }:
                continue
            rule_id = str(item.get("qc_point_id") or item.get("rule_code") or item.get("rule_id") or "").strip()
            conclusion = ""
            decision = item.get("decision") if isinstance(item.get("decision"), dict) else {}
            if isinstance(decision, dict):
                conclusion = str(decision.get("conclusion") or "").strip()
            if not conclusion:
                conclusion = str(item.get("findings") or item.get("rule_name") or "").strip()
            issue_summaries.append(
                {
                    "rule_id": rule_id,
                    "status": status,
                    "text": conclusion[:80],
                }
            )
            if len(issue_summaries) >= 6:
                break
        if len(issue_summaries) >= 6:
            break
    if issue_summaries:
        compact_summary["history_issue_summaries"] = issue_summaries
    compact_summary.pop("rule_results", None)
    review_report = compact_summary.get("review_report")
    if isinstance(review_report, dict):
        compact_review = dict(review_report)
        compact_review.pop("findings", None)
        compact_summary["review_report"] = compact_review
    return compact_summary


def _project_customer_safe_batch_job_or_409(job: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return project_customer_safe_batch_job(
            job,
            hmac_key=customer_safe_projection_key(),
        )
    except ValueError as exc:
        if str(exc) != LX0609_CUSTOMER_RESULT_CONTRACT_ERROR:
            raise
        raise HTTPException(
            status_code=409,
            detail="历史质控结果交付合同不完整，无法安全展示",
        ) from exc


def _hydrate_luxian_canonical_batch_job_or_409(
    *, workspace: Any, job: Dict[str, Any]
) -> Dict[str, Any]:
    """详情读取只消费通过 Envelope 校验的 Canonical 结果。"""

    status = str(job.get("status") or "").strip().lower()
    summary = job.get("summary") if isinstance(job.get("summary"), dict) else {}
    allow_partial = (
        status == "failed"
        and str(summary.get("execution_status") or "").strip().lower() == "partial_failed"
    )
    if status != "completed" and not allow_partial:
        return job
    try:
        canonical_items = workspace._load_batch_job_canonical_items(
            job=job,
            allow_partial=allow_partial,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="批量质控 Canonical 结果不完整，无法安全展示",
        ) from exc
    hydrated = dict(job)
    hydrated["items"] = canonical_items
    raw_failures = hydrated.get("failed_records")
    if isinstance(raw_failures, list) and raw_failures:
        from ..services.qc_workspace.canonical_result_store import keyed_ref

        proj_key = customer_safe_projection_key()
        hydrated_failures: List[Any] = []
        for row in raw_failures:
            if not isinstance(row, dict):
                hydrated_failures.append(row)
                continue
            row_copy = dict(row)
            existing_ref = str(row_copy.get("record_ref") or "").strip()
            if not (
                existing_ref.startswith("rec_")
                and len(existing_ref) == 28
                and all(ch in "0123456789abcdef" for ch in existing_ref[4:])
            ):
                case_ref = CaseRef.from_mapping(row_copy)
                if all(case_ref):
                    row_copy["record_ref"] = keyed_ref(
                        "rec", case_ref.as_key(), hmac_key=proj_key
                    )
            hydrated_failures.append(row_copy)
        hydrated["failed_records"] = hydrated_failures
    hydrated["rule_results"] = []
    hydrated_summary = dict(hydrated.get("summary") or {})
    hydrated_summary.pop("rule_results", None)
    hydrated["summary"] = hydrated_summary
    hydrated["children"] = []
    hydrated["child_jobs"] = []
    return hydrated


def _workspace_batch_response_item(job: Dict[str, Any], *, compact: bool = False) -> Dict[str, Any]:
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    summary = job.get("summary") if isinstance(job.get("summary"), dict) else {}
    rule_set_candidates = {
        str(filters.get("rule_set_key") or "").strip(),
        str(filters.get("rule_set_id") or "").strip(),
        str(summary.get("rule_set_key") or "").strip(),
        str(summary.get("rule_set_id") or "").strip(),
        str(job.get("rule_set_key") or "").strip(),
        str(job.get("rule_set_id") or "").strip(),
        str(job.get("rule_code") or "").strip(),
    }
    if LUXIAN_0609_RULE_SET_KEY in rule_set_candidates:
        safe_job = _project_customer_safe_batch_job_or_409(job)
        if compact:
            safe_job = dict(safe_job)
            safe_job["items"] = []
            safe_job["failed_records"] = []
            safe_job["rule_results"] = []
            safe_job["children"] = []
            safe_job["child_jobs"] = []
            safe_summary = dict(safe_job.get("summary") or {})
            safe_review = safe_summary.get("review_report")
            if isinstance(safe_review, dict):
                safe_review = dict(safe_review)
                safe_review.pop("findings", None)
                safe_summary["review_report"] = safe_review
            safe_job["summary"] = safe_summary
        return safe_job
    selected_rule_ids = list(filters.get("selected_rule_ids") or [])
    rule_ids = list(filters.get("rule_ids") or [])
    response_job = dict(job)
    if compact:
        rule_results = list(response_job.get("rule_results") or [])
        response_job["summary"] = _compact_workspace_summary(summary, rule_results)
        response_job["items"] = []
        response_job["failed_records"] = []
        response_job["rule_results"] = []
        response_job["children"] = []
        response_job["child_jobs"] = []
    is_sample_validation = is_sample_validation_batch_job(job)
    return {
        **response_job,
        "execution_mode": "batch",
        "is_sample_validation": is_sample_validation,
        "task_origin": resolve_batch_job_origin(job),
        "rule_count": int(summary.get("rule_count") or filters.get("rule_count") or job.get("rule_count") or 0),
        "customer_rule_count": int(filters.get("customer_rule_count") or job.get("customer_rule_count") or 0),
        "execution_rule_count": int(filters.get("execution_rule_count") or job.get("execution_rule_count") or 0),
        "draft_ids": selected_rule_ids or rule_ids,
        "rule_set_key": str(filters.get("rule_set_key") or ""),
        "rule_set_name": str(filters.get("rule_set_name") or ""),
        "rule_set_version": str(filters.get("rule_set_version") or ""),
        "execution_strategy": str((summary.get("execution_strategy") or filters.get("execution_strategy")) or ""),
        "quality_profile": str((summary.get("quality_profile") or filters.get("quality_profile")) or ""),
        "bucket_strategy": str((summary.get("bucket_strategy") or filters.get("bucket_strategy")) or ""),
        "batch_output_mode": str((summary.get("batch_output_mode") or filters.get("batch_output_mode")) or ""),
        "max_refine_candidates": int((summary.get("max_refine_candidates") or filters.get("max_refine_candidates") or 0) or 0),
        "refine_summary": summary.get("refine_summary"),
    }


def _project_luxian_0916_shared_job(job: Dict[str, Any]) -> Dict[str, Any]:
    """共享只读视图仅移除任务私有元数据，0916 规则结果字段保持原样。"""

    response = dict(_workspace_batch_response_item(job))
    for private_key in ("created_by", "filters", "rule_results", "children", "child_jobs"):
        response.pop(private_key, None)
    response["read_only"] = True
    return response












def _normalize_scope(scope: Optional[str]) -> str:
    value = str(scope or "").strip().lower()
    if value not in {"all", "running", "final"}:
        return "all"
    return value


def _normalize_date_field(date_field: Optional[str]) -> str:
    value = str(date_field or "").strip().lower()
    if value not in {"visit", "admission", "discharge"}:
        return "admission"
    return value
























































def _debug_evidence_projection(item: Dict[str, Any]) -> Dict[str, Any]:
    """为调试快照保留两种结构化证据字段，并避免投影时丢失定位信息。"""

    projected = dict(item)
    evidence_items = item.get("evidence_items")
    customer_evidence = item.get("customer_evidence")
    canonical = evidence_items if isinstance(evidence_items, list) else []
    customer = customer_evidence if isinstance(customer_evidence, list) else []
    generic_evidence = item.get("evidence")
    if not canonical and not customer and isinstance(generic_evidence, list):
        canonical = generic_evidence
        customer = generic_evidence
    # Canonical 结果和客户 Envelope 的历史任务可能只保存其中一侧；
    # 调试快照补齐缺失侧，但不改写已有数组或业务状态。
    if not canonical and customer:
        canonical = customer
    if not customer and canonical:
        customer = canonical
    removed_keys: set[str] = set()
    projected["evidence_items"] = _sanitize_trace_value(canonical, removed_keys)
    projected["customer_evidence"] = _sanitize_trace_value(customer, removed_keys)
    return projected


def _debug_snapshot_items(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按批量任务真实结果来源收集调试条目（父任务优先使用子任务）。"""

    children = [
        child
        for child in list(job.get("child_jobs") or job.get("children") or [])
        if isinstance(child, dict)
    ]
    sources = children or [job]
    items: List[Dict[str, Any]] = []
    for source in sources:
        items.extend(item for item in list(source.get("items") or []) if isinstance(item, dict))
    if not items:
        # 兼容尚未把 rule_results 展平到 items_json 的历史任务。
        for source in sources:
            for rule_result in list(source.get("rule_results") or []):
                if isinstance(rule_result, dict):
                    for raw_item in list(rule_result.get("items") or []):
                        if not isinstance(raw_item, dict):
                            continue
                        item = dict(raw_item)
                        item.setdefault("rule_job_id", rule_result.get("id"))
                        item.setdefault("rule_code", rule_result.get("rule_code"))
                        item.setdefault("rule_name", rule_result.get("rule_name"))
                        items.append(item)
    if not items:
        summary = job.get("summary") if isinstance(job.get("summary"), dict) else {}
        for rule_result in list(summary.get("rule_results") or []):
            if isinstance(rule_result, dict):
                for raw_item in list(rule_result.get("items") or []):
                    if not isinstance(raw_item, dict):
                        continue
                    item = dict(raw_item)
                    item.setdefault("rule_job_id", rule_result.get("id"))
                    item.setdefault("rule_code", rule_result.get("rule_code"))
                    item.setdefault("rule_name", rule_result.get("rule_name"))
                    items.append(item)
    return [_debug_evidence_projection(item) for item in items]


_DEBUG_SNAPSHOT_SUMMARY_FIELDS = (
    "rule_set_key",
    "rule_set_name",
    "rule_set_version",
    "execution_status",
    "execution_strategy",
    "quality_profile",
    "bucket_strategy",
    "batch_output_mode",
    "run_mode",
    "progress",
    "status_breakdown",
    "record_status_breakdown",
    "executor_breakdown",
    "cache_breakdown",
    "cot_summary",
    "automatic_failed_rule_retry",
    "refine_summary",
    "total_records",
    "success_count",
    "failed_count",
    "failed_record_count",
    "issue_records",
    "compliant_records",
    "not_applicable_records",
    "not_executed_records",
    "uncertain_records",
    "data_quality_gap_count",
    "rejected_by_system_count",
    "technical_error_internal_count",
    "semantic_llm_call_count",
    "semantic_extraction_invalid_count",
    "semantic_extraction_failures",
    "total_tokens",
    "total_prompt_tokens",
    "total_completion_tokens",
    "total_processing_time",
    "wall_clock_time",
    "first_result_latency",
    "completed_rule_count",
    "failed_rule_count",
    "retry_status",
    "retry_attempt",
    "retry_pending_count",
    "retry_remaining_count",
    "retry_recovered_count",
    "updated_at",
)


def _debug_snapshot_summary(job: Dict[str, Any]) -> Dict[str, Any]:
    """只返回调试页消费的汇总，避免把规则结果和逐病例性能明细重复传输。"""

    summary = job.get("summary") if isinstance(job.get("summary"), dict) else {}
    removed_keys: set[str] = set()
    return {
        field: _sanitize_trace_value(summary[field], removed_keys)
        for field in _DEBUG_SNAPSHOT_SUMMARY_FIELDS
        if field in summary
    }


def _build_debug_snapshot(
    job: Dict[str, Any],
    *,
    rule_job_id: Optional[str] = None,
    item_limit: int = 30,
) -> Dict[str, Any]:
    rules = list(job.get("rule_results") or [])
    if rule_job_id:
        rules = [item for item in rules if str(item.get("id") or "") == str(rule_job_id)]
    current_rule = (
        next((item for item in rules if str(item.get("status") or "").lower() == "running"), None)
        or (rules[0] if rules else None)
    )
    all_items = _debug_snapshot_items(job)
    all_failed = list(job.get("failed_records") or [])
    if rule_job_id:
        all_items = [item for item in all_items if str(item.get("rule_job_id") or "") == str(rule_job_id)]
        all_failed = [item for item in all_failed if str(item.get("rule_job_id") or "") == str(rule_job_id)]

    return {
        "job_id": job.get("id"),
        "status": job.get("status"),
        "scope": job.get("scope"),
        "execution_mode": job.get("execution_mode") or "batch",
        "rule_count": int((job.get("summary") or {}).get("rule_count") or len(job.get("rule_results") or [])),
        "filtered_rule_count": len(rules),
        "summary": _debug_snapshot_summary(job),
        "current_rule": {
            "rule_job_id": current_rule.get("id"),
            "rule_code": current_rule.get("rule_code"),
            "rule_name": current_rule.get("rule_name"),
            "progress": current_rule.get("progress") or {},
        } if current_rule else None,
        "rules": [
            {
                "rule_job_id": item.get("id"),
                "rule_code": item.get("rule_code"),
                "rule_name": item.get("rule_name"),
                "status": item.get("status"),
                "progress": item.get("progress") or {},
                "debug": item.get("debug") or {},
                "total_records": item.get("total_records"),
                "success_count": item.get("success_count"),
                "failed_count": item.get("failed_count"),
                "issue_records": item.get("issue_records"),
                "compliant_records": item.get("compliant_records"),
                "total_tokens": item.get("total_tokens"),
                "total_processing_time": item.get("total_processing_time"),
                "error_message": item.get("error_message"),
                "updated_at": item.get("updated_at"),
            }
            for item in rules
        ],
        "recent_items": all_items[:max(1, int(item_limit or 30))],
        "recent_failed_records": all_failed[:max(1, int(item_limit or 30))],
        "updated_at": (job.get("summary") or {}).get("updated_at") or job.get("updated_at"),
    }




def _extract_user_roles(current_user: Optional[Dict[str, Any]]) -> set[str]:
    if not current_user:
        return set()
    roles = current_user.get("roles")
    normalized: set[str] = set()
    if isinstance(roles, list):
        normalized.update(str(role).strip().lower() for role in roles if str(role).strip())
    role = str(current_user.get("role") or "").strip().lower()
    if role:
        normalized.add(role)
    return normalized


def _can_view_result_trace(current_user: Optional[Dict[str, Any]]) -> bool:
    return bool(_extract_user_roles(current_user).intersection({"admin", "sync_admin", "super_admin"}))


def _can_export_record_results(current_user: Optional[Dict[str, Any]]) -> bool:
    if not current_user:
        return False
    from ..core.demo_policy import is_demo_business_full_access

    if _is_restricted_demo_account(current_user) and not is_demo_business_full_access(current_user):
        return False
    return bool(
        _extract_user_roles(current_user).intersection(
            {"admin", "qc_manager", "sync_admin", "super_admin"}
        )
    )


_DEMO_FULL_RESULT_ROLES = frozenset({"sync_admin", "super_admin", "developer"})
_CONFIRMED_ISSUES_FULL_RESULT_ROLES = frozenset(
    {"admin", "qc_manager", "qc_staff", "sync_admin", "super_admin", "developer"}
)
_BATCH_JOB_SUPER_ADMIN_ROLES = frozenset({"super_admin", "sync_admin"})
_QC_SICHUAN_ADMIN_ROLES = frozenset({"admin", "super_admin", "sync_admin"})
_QC_SICHUAN_OPERATOR_ROLES = frozenset({"admin", "qc_manager", "sync_admin", "super_admin"})


def _is_batch_job_super_admin(current_user: Optional[Dict[str, Any]]) -> bool:
    """超级管理员（super_admin / sync_admin）允许跨用户诊断与管理批量质控任务。"""
    if not isinstance(current_user, dict):
        return False
    return bool(_extract_user_roles(current_user).intersection(_BATCH_JOB_SUPER_ADMIN_ROLES))


def _batch_job_owner_filter(current_user: Dict[str, Any]) -> Optional[str]:
    return None if _is_batch_job_super_admin(current_user) else _current_user_id(current_user)


def _is_restricted_demo_account(current_user: Optional[Dict[str, Any]]) -> bool:
    """委托统一后端角色策略模块判定受限演示账号。"""
    from ..services.qc_workspace.result_role_projection import is_restricted_demo_account

    return is_restricted_demo_account(current_user)


def _is_confirmed_issues_only_viewer(current_user: Optional[Dict[str, Any]]) -> bool:
    """委托统一后端角色策略模块判定仅看已确认问题的角色（受限演示账号或纯医生）。"""
    from ..services.qc_workspace.result_role_projection import is_restricted_result_viewer

    return is_restricted_result_viewer(current_user)


def _reject_restricted_demo_account(
    current_user: Optional[Dict[str, Any]],
    detail: str = "演示账号禁止执行该操作",
) -> None:
    if _is_restricted_demo_account(current_user):
        raise HTTPException(status_code=403, detail=detail)


def _reject_non_business_demo_exec(
    current_user: Optional[Dict[str, Any]],
    detail: str = "受限演示账号禁止执行该试跑操作",
) -> None:
    from ..core.demo_policy import is_demo_business_full_access

    if _is_restricted_demo_account(current_user) and not is_demo_business_full_access(current_user):
        raise HTTPException(status_code=403, detail=detail)


def _can_view_raw_llm_output(current_user: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(current_user, dict):
        return False
    return bool(_extract_user_roles(current_user).intersection(_DEMO_FULL_RESULT_ROLES))


def _require_global_admin(
    current_user: Optional[Dict[str, Any]],
    detail: str = "仅全局管理员允许执行该操作",
) -> None:
    require_global_qc_rule_admin(current_user, detail=detail)


def _can_review_batch_job(current_user: Optional[Dict[str, Any]]) -> bool:
    if not current_user:
        return False
    return bool(_extract_user_roles(current_user).intersection(_QC_SICHUAN_OPERATOR_ROLES))


def _resolve_batch_job_institute_scope_sync(current_user: Dict[str, Any]) -> Optional[str]:
    from ..services import saved_result_access
    from ..services.defect_rectification_service import RectificationError
    from ..services.report_institute_scope import authorized_report_institute

    actor_id = _current_user_id(current_user)
    roles = _extract_user_roles(current_user)
    institute_scope = saved_result_access.saved_result_institute_scope(actor_id)
    if institute_scope is None and "sync_admin" not in roles:
        raw_inst = current_user.get("institute_id")
        if isinstance(raw_inst, str) and raw_inst.strip():
            return raw_inst.strip()
        if (
            getattr(saved_result_access.saved_result_institute_scope, "__module__", "")
            == saved_result_access.__name__
        ):
            try:
                return authorized_report_institute(actor_id)
            except RectificationError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from None
            except Exception:
                raise HTTPException(status_code=503, detail="账号机构权限来源暂不可用") from None
    return institute_scope


def _project_saved_result_for_viewer(
    payload: Dict[str, Any], current_user: Optional[Dict[str, Any]], *, single_record: bool = False
) -> Dict[str, Any]:
    return project_saved_result(
        payload, restricted=_is_confirmed_issues_only_viewer(current_user), single_record=single_record,
    )


# 兼容已有直接调用者，角色选择与响应结构处理均委托给统一投影。
def _trim_batch_job_for_demo_account(payload: Dict[str, Any]) -> Dict[str, Any]:
    return project_saved_result(payload, restricted=True)


def _trim_batch_job_record_result_for_demo_account(payload: Dict[str, Any]) -> Dict[str, Any]:
    return project_saved_result(payload, restricted=True, single_record=True)


def _enrich_admin_mixed_critical_value_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    return project_saved_result(payload, restricted=False)


def _request_scoped_qc_service(
    qc_service: Any,
    *,
    current_user: Optional[Dict[str, Any]],
    model: Optional[str] = None,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
) -> Any:
    """返回请求级隔离的质控服务浅拷贝，严禁原地修改全局共享 client 参数。"""
    normalized_model = str(model).strip() if isinstance(model, str) and model.strip() else None
    has_override = bool(
        normalized_model is not None or temperature is not None or max_tokens is not None
    )
    if not has_override:
        return qc_service
    if not _extract_user_roles(current_user).intersection(_QC_SICHUAN_ADMIN_ROLES):
        raise HTTPException(status_code=403, detail="仅管理员允许覆写模型配置")
    scoped_service = copy.copy(qc_service)
    client = getattr(qc_service, "client", None)
    if client is not None:
        scoped_client = copy.copy(client)
        if normalized_model is not None:
            scoped_client.model = normalized_model
        if temperature is not None:
            scoped_client.temperature = temperature
        if max_tokens is not None:
            scoped_client.max_tokens = max_tokens
        scoped_service.client = scoped_client
    rule_engine = getattr(qc_service, "rule_engine", None)
    if rule_engine is not None and hasattr(scoped_service, "_generate_with_current_client"):
        scoped_rule_engine = copy.copy(rule_engine)
        if hasattr(scoped_rule_engine, "_llm_generate"):
            scoped_rule_engine._llm_generate = scoped_service._generate_with_current_client
        scoped_service.rule_engine = scoped_rule_engine
    return scoped_service


def _extract_bundle_institute_id(bundle_input: Any) -> Optional[str]:
    if not isinstance(bundle_input, dict):
        return None
    for candidate in (
        bundle_input.get("institute_id"),
        (bundle_input.get("case") or {}).get("institute_id") if isinstance(bundle_input.get("case"), dict) else None,
        (bundle_input.get("identity") or {}).get("institute_id") if isinstance(bundle_input.get("identity"), dict) else None,
        (bundle_input.get("record") or {}).get("institute_id") if isinstance(bundle_input.get("record"), dict) else None,
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate
    return None


def _job_belongs_to_institute_scope(job: Dict[str, Any], institute_scope: Optional[str]) -> bool:
    """校验批量任务所含病历全部属于指定机构范围；非全局账号缺少可验证机构归属时 fail-closed。"""
    if institute_scope is None:
        return True
    if not isinstance(job, dict):
        return False
    from ..services.medical_records.detail_service import resolve_customer_test_owner_institute

    owner_cache: Dict[tuple[str, str], Optional[str]] = {}

    def _matches_scope(raw_inst: Any, *, visit_id: Any = None, patient_id: Any = None) -> bool:
        if not isinstance(raw_inst, str) or not raw_inst.strip():
            return False
        clean_inst = raw_inst.strip()
        if clean_inst == institute_scope:
            return True
        if clean_inst == "CUSTOMER_TEST":
            v = str(visit_id or "").strip()
            p = str(patient_id or "").strip()
            if not (v or p):
                return False
            cache_key = (v, p)
            if cache_key not in owner_cache:
                owner_cache[cache_key] = resolve_customer_test_owner_institute(
                    visit_id=v or None,
                    patient_id=p or None,
                )
            return owner_cache[cache_key] == institute_scope
        return False

    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    record_refs = filters.get("record_refs")
    items = job.get("items")
    checked = False
    if isinstance(record_refs, list) and record_refs:
        for ref in record_refs:
            if not isinstance(ref, dict):
                return False
            if not _matches_scope(
                ref.get("institute_id"),
                visit_id=ref.get("visit_id"),
                patient_id=ref.get("patient_id"),
            ):
                return False
        checked = True
    if isinstance(items, list) and items:
        for item in items:
            if not isinstance(item, dict):
                return False
            item_inst = item.get("institute_id")
            if item_inst is not None:
                if not _matches_scope(
                    item_inst,
                    visit_id=item.get("visit_id") or item.get("record_id"),
                    patient_id=item.get("patient_id"),
                ):
                    return False
                checked = True
            elif not checked:
                return False
    if checked:
        return True
    filter_inst = filters.get("institute_id")
    if isinstance(filter_inst, str) and filter_inst.strip() and filter_inst == institute_scope:
        if int(job.get("total_records") or 0) == 0:
            return True
    return False


def _parse_history_date_bound(value: str, *, field_name: str) -> tuple[bool, date | datetime]:
    text = str(value or "").strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            return True, date.fromisoformat(text)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{field_name} 日期格式无效") from exc
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{field_name} 时间格式无效") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return False, parsed


def _parse_history_timestamp(value: Any) -> Optional[tuple[date, datetime]]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            parsed_date = date.fromisoformat(text)
            return parsed_date, datetime(parsed_date.year, parsed_date.month, parsed_date.day)
        except ValueError:
            return None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    local_date = parsed.date()
    utc_naive = parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo is not None else parsed
    return local_date, utc_naive


def _history_created_at_in_range(
    created_at: Any,
    start_bound: Optional[tuple[bool, date | datetime]],
    end_bound: Optional[tuple[bool, date | datetime]],
) -> bool:
    if start_bound is None and end_bound is None:
        return True
    parsed = _parse_history_timestamp(created_at)
    if parsed is None:
        return False
    created_date, created_dt_utc = parsed
    if start_bound is not None:
        is_date_only, bound_val = start_bound
        if is_date_only:
            if created_date < bound_val:
                return False
        elif created_dt_utc < bound_val:
            return False
    if end_bound is not None:
        is_date_only, bound_val = end_bound
        if is_date_only:
            if created_date > bound_val:
                return False
        elif created_dt_utc > bound_val:
            return False
    return True




def _trace_pick(item: Dict[str, Any], keys: List[str]) -> Dict[str, Any]:
    return {key: item.get(key) for key in keys if key in item and item.get(key) is not None}




def _flatten_batch_job_items(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = [item for item in list(job.get("items") or []) if isinstance(item, dict)]
    for child_key in ("children", "child_jobs"):
        child_jobs = job.get(child_key)
        if not isinstance(child_jobs, list):
            continue
        for child in child_jobs:
            if isinstance(child, dict):
                items.extend(_flatten_batch_job_items(child))
    return items


def _matches_trace_item(
    item: Dict[str, Any],
    *,
    record_id: Optional[str] = None,
    visit_id: Optional[str] = None,
    record_ref: Optional[str] = None,
    rule_id: Optional[str] = None,
) -> bool:
    if record_ref and str(item.get("record_ref") or "").strip() != str(record_ref).strip():
        return False
    if record_id and str(item.get("record_id") or "").strip() != str(record_id).strip():
        return False
    if visit_id and str(item.get("visit_id") or "").strip() != str(visit_id).strip():
        return False
    if rule_id:
        normalized_rule_id = str(rule_id).strip().upper()
        item_rule_ids = {
            str(item.get("rule_id") or "").strip().upper(),
            str(item.get("rule_code") or "").strip().upper(),
            str(item.get("qc_point_id") or "").strip().upper(),
        }
        if normalized_rule_id not in item_rule_ids:
            return False
    return True


def _find_result_trace_item(
    job: Dict[str, Any],
    *,
    record_id: Optional[str] = None,
    visit_id: Optional[str] = None,
    record_ref: Optional[str] = None,
    rule_id: Optional[str] = None,
    item_index: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    items = _flatten_batch_job_items(job)
    if item_index is not None:
        try:
            return items[int(item_index)]
        except (IndexError, ValueError):
            return None
    return next(
        (
            item
            for item in items
            if _matches_trace_item(
                item,
                record_id=record_id,
                visit_id=visit_id,
                record_ref=record_ref,
                rule_id=rule_id,
            )
        ),
        None,
    )


def _build_result_trace_snapshot(job: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
    removed_keys: set[str] = set()
    audit = item.get("audit") if isinstance(item.get("audit"), dict) else {}
    decision = item.get("decision") if isinstance(item.get("decision"), dict) else {}
    trigger = item.get("trigger") if isinstance(item.get("trigger"), dict) else {}
    dependencies = item.get("dependencies") if isinstance(item.get("dependencies"), dict) else {}
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    review = item.get("review") if isinstance(item.get("review"), dict) else {}
    diagnostic_trace = _result_diagnostic_trace(
        item,
        metadata,
        evidence_items=item.get("evidence_items") if isinstance(item.get("evidence_items"), list) else [],
        status=str(item.get("status") or ""),
    )

    source_execution_results = (
        audit.get("source_execution_results")
        or audit.get("mapped_results")
        or audit.get("bottom_results")
        or decision.get("source_execution_results")
        or decision.get("mapped_results")
        or diagnostic_trace.get("source_execution_results")
        or []
    )
    if not isinstance(source_execution_results, list):
        source_execution_results = [source_execution_results]
    if not trigger and isinstance(diagnostic_trace.get("trigger_decision"), dict):
        trigger = dict(diagnostic_trace.get("trigger_decision") or {})

    aggregation_trace = {
        "final_status": item.get("status"),
        "display_status": item.get("display_status"),
        "result_status": item.get("result_status"),
        "final_decision_source": item.get("final_decision_source") or metadata.get("final_decision_source"),
        "postprocess_label": item.get("postprocess_label"),
        "postprocess_reason": item.get("postprocess_reason") or diagnostic_trace.get("postprocess_reason"),
        "aggregation_reason": item.get("aggregation_reason") or diagnostic_trace.get("aggregation_reason"),
        "first_pass_status": item.get("first_pass_status"),
        "adjudicated_display_status": item.get("adjudicated_display_status"),
        "adjudicator_reason": item.get("adjudicator_reason"),
        "customer_display_guard": (
            metadata.get("customer_display_guard")
            or audit.get("customer_display_guard")
            or decision.get("customer_display_guard")
        ),
        "rule_requirement_match": item.get("rule_requirement_match"),
        "source_execution_count": len(source_execution_results),
    }

    final_result = _trace_pick(
        item,
        [
            "rule_id",
            "rule_code",
            "qc_point_id",
            "rule_name",
            "record_ref",
            "record_id",
            "visit_id",
            "patient_name",
            "department",
            "status",
            "display_status",
            "result_status",
            "reason_code",
            "is_compliant",
            "defect_level",
            "conclusion",
            "findings",
            "evidence",
            "suggestion",
            "target_document_type",
            "document_type",
            "rule_family",
            "trace_id",
            "model_version",
            "executor_type",
            "source_rule_id",
            "source_status",
            "source_conclusion",
            "source_evidence",
            "trigger_decision",
            "aggregation_reason",
            "postprocess_reason",
        ],
    )
    performance_profile = item.get("performance_profile")
    if not isinstance(performance_profile, dict):
        performance_profile = metadata.get("performance_profile") if isinstance(metadata.get("performance_profile"), dict) else {}
    if not performance_profile:
        performance_profile = _build_result_performance_profile(item)
    return {
        "job_id": job.get("id"),
        "job_status": job.get("status"),
        "rule_set_key": job.get("rule_set_key"),
        "rule_set_name": job.get("rule_set_name"),
        "final_result": _sanitize_trace_value(final_result, removed_keys),
        "aggregation_trace": _sanitize_trace_value(aggregation_trace, removed_keys),
        "trigger": _sanitize_trace_value(trigger, removed_keys),
        "dependencies": _sanitize_trace_value(dependencies, removed_keys),
        "decision": _sanitize_trace_value(decision, removed_keys),
        "audit": _sanitize_trace_value(audit, removed_keys),
        "review": _sanitize_trace_value(review, removed_keys),
        "evidence_items": _sanitize_trace_value(item.get("evidence_items") or [], removed_keys),
        "source_execution_results": _sanitize_trace_value(source_execution_results, removed_keys),
        "diagnostic_trace": _sanitize_trace_value(diagnostic_trace, removed_keys),
        "performance_profile": _sanitize_trace_value(performance_profile, removed_keys),
        "safety": {
            "sensitive_fields_removed": sorted(removed_keys),
            "raw_output_returned": False,
            "note": "诊断追踪仅返回聚合链路和脱敏后的证据摘要，不返回模型原始输出或完整病历正文。",
        },
    }


@router.post("/evaluate-fast")
async def evaluate_fast(
    request: Request,
    req: SichuanEvaluateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    """
    快速质控模式：一次 API 调用评估所有规则

    与 /evaluate 的区别：
    - /evaluate: 逐条规则调用 LLM（串行模式）
    - /evaluate-fast: 一次调用评估所有规则（快速模式）

    支持的 prompt_mode 参数：
    - current: 当前模式（只使用 rule_id + name + description）
    - plan_a: 方案A - 精简版（提取【检查要点】）
    - plan_b: 方案B - 完整版（使用完整 custom_prompt）
    - plan_c: 方案C - 平衡版（提取【检查要点】+【判定逻辑】）
    """
    try:
        _reject_non_business_demo_exec(current_user, "演示账号禁止执行快速质控试跑")
        scoped_qc_service = _request_scoped_qc_service(
            qc_service,
            current_user=current_user,
            model=req.model,
        )

        # 调用快速质控方法（传递 prompt_mode）
        result = await scoped_qc_service.evaluate_document_fast(
            document_id=req.document_id,
            content=req.document_content,
            document_type=req.document_type or "病程记录",
            rule_ids=req.rule_ids,
            prompt_mode=req.prompt_mode or "plan_a"
        )

        return result
    except HTTPException:
        raise
    except Exception:
        logger.exception("快速质控评估失败")
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail="快速质控评估失败，请稍后重试")


@router.post("/evaluate")
async def evaluate(
    request: Request,
    req: SichuanEvaluateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    try:
        _reject_non_business_demo_exec(current_user, "演示账号禁止执行质控试跑")
        scoped_qc_service = _request_scoped_qc_service(
            qc_service,
            current_user=current_user,
            model=req.model,
            temperature=req.temperature,
            max_tokens=req.max_tokens,
        )
        _enforce_sc_source_guard(
            scoped_qc_service,
            context="evaluate",
            rule_ids=req.rule_ids,
            block_batch=False,
        )
        # running/final bundle 直入旧规则链入口（不依赖独立 runtime）
        if isinstance(req.bundle_input, dict) and req.bundle_input:
            bundle_institute = _extract_bundle_institute_id(req.bundle_input)
            with activate_live_institute_catalogs(bundle_institute):
                bundle_result = await evaluate_running_final_bundle(
                    qc_service=scoped_qc_service,
                    bundle_input=req.bundle_input,
                    rule_ids=req.rule_ids,
                )
            if req.persist:
                _persist_evaluation_to_db(req.document_id, bundle_result)
            return bundle_result

        if not str(req.document_content or "").strip():
            raise HTTPException(status_code=422, detail="document_content 不能为空（bundle_input 模式除外）")

        if req.use_multi_document_mode:
            # Prefer frontend-provided grouped rules; fallback to fetching from Supabase
            rules_by_document_type = req.rules_by_document_type
            if rules_by_document_type is None and req.document_types:
                try:
                    # Get rules grouped by document type from Supabase
                    supabase = get_supabase()
                    if supabase is not None:
                        async def _exec(q):
                            try:
                                exec_async = getattr(q, "execute_async", None)
                                if callable(exec_async):
                                    return await exec_async()
                            except Exception:
                                pass
                            return q.execute()

                        resp = await _exec(supabase.table("qc_rules").select("*").eq("is_active", True).limit(1000))
                        all_rules = resp.data or []

                        # Group rules by applicable document types
                        rules_by_document_type = {}
                        for rule in all_rules:
                            # Prefer top-level field, then fallback to nested check_logic.applicable_documents
                            applicable_docs = (
                                rule.get("applicable_documents")
                                or (rule.get("check_logic") or {}).get("applicable_documents")
                                or []
                            )
                            if isinstance(applicable_docs, str):
                                applicable_docs = [d.strip() for d in applicable_docs.split(",") if d.strip()]
                            try:
                                normalized_docs = [str(d).strip() for d in (applicable_docs or [])]
                            except Exception:
                                normalized_docs = []

                            for doc_type in (req.document_types or []):
                                if doc_type and any(doc_type.lower() == d.lower() for d in normalized_docs):
                                    if doc_type not in rules_by_document_type:
                                        rules_by_document_type[doc_type] = []
                                    rules_by_document_type[doc_type].append(rule)
                except Exception as e:
                    print(f"Warning: Failed to fetch grouped rules: {e}")
                    rules_by_document_type = None
            
            md = await scoped_qc_service.evaluate_multi_document(
                document_id=req.document_id,
                document_content=req.document_content,
                document_types=req.document_types,
                preclassified_documents=req.documents_by_type,
                rules_by_document_type=rules_by_document_type,
            )

            # Build legacy-compatible response
            response = {
                "document_id": req.document_id,
                "evaluation_summary": {
                    "total_rules": md["overall_summary"]["total_rules"],
                    "compliant_rules": md["overall_summary"]["compliant_rules"],
                    "not_applicable": md["overall_summary"].get("not_applicable", 0),
                    "issues_found": md["overall_summary"].get("issues_found", md["overall_summary"]["critical_violations"]),
                    "compliance_rate": md["overall_summary"]["compliance_rate"],
                    "overall_grade": md["overall_summary"]["overall_grade"],
                    "critical_violations": md["overall_summary"]["critical_violations"],
                    "document_breakdown": md["overall_summary"]["document_breakdown"],
                },
                "performance_metrics": {
                    "processing_time": md["total_processing_time"],
                    "token_usage": md["total_token_usage"],
                    "estimated_cost": md["total_token_usage"] / 1000 * 0.002,
                },
                "evaluation_results": [
                    item
                    for d in md["document_results"].values()
                    for item in d.get("evaluation_results", [])
                ],
                "optimization_metrics": md["optimization_metrics"],
                "document_results": md["document_results"],
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "success",
                "mode": "multi_document",
            }
            # Persist (best-effort)
            if req.persist:
                _persist_evaluation_to_db(req.document_id, response)
            return response
        else:
            # ── P1 收口：单文书主路径统一走 orchestrator（保持响应壳兼容） ──
            result = await scoped_qc_service.evaluate_document(
                document_id=req.document_id,
                content=req.document_content,
                document_type=req.document_type or "病程记录",
                rule_ids=req.rule_ids,
            )

            summary = result.get("evaluation_summary", {}) or {}
            token_usage = int(((result.get("token_usage") or {}).get("total_tokens")) or 0)
            processing_time = float(result.get("api_time") or 0.0)
            compliance_rate = float(summary.get("compliance_rate", 100.0) or 100.0)

            response = {
                "document_id": req.document_id,
                "evaluation_summary": {
                    "total_rules": summary.get("total_rules", 0),
                    "compliant_rules": summary.get("compliant_rules", 0),
                    "not_applicable": summary.get("not_applicable", 0),
                    "issues_found": summary.get("issues_found", 0),
                    "compliance_rate": round(compliance_rate, 2),
                    "overall_grade": _grade_from_rate(compliance_rate),
                    "critical_violations": summary.get("issues_found", 0),
                    "model": summary.get("model", scoped_qc_service.client.model),
                    "executor_breakdown": summary.get("executor_breakdown") or {},
                    "cache_breakdown": summary.get("cache_breakdown") or {},
                    "pack_metrics": summary.get("pack_metrics") or {},
                },
                "performance_metrics": {
                    "processing_time": processing_time,
                    "token_usage": token_usage,
                    "estimated_cost": token_usage / 1000 * 0.002,
                    "llm_calls": int((summary.get("executor_breakdown") or {}).get("llm", 0) or 0),
                },
                "evaluation_results": result.get("evaluation_results", []),
                "sections_summary": [],
                "optimization_metrics": {
                    "token_savings_rate": 0.0,
                    "estimated_original_tokens": token_usage,
                    "actual_tokens_saved": 0,
                    "cost_savings": 0.0,
                },
                "trace": result.get("trace") or [],
                "executor_breakdown": result.get("executor_breakdown") or {},
                "cache_breakdown": result.get("cache_breakdown") or {},
                "pack_metrics": result.get("pack_metrics") or {},
                "llm_info": {
                    "model": scoped_qc_service.client.model,
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "success",
                "mode": "orchestrated",
            }
            if req.persist:
                _persist_evaluation_to_db(req.document_id, response)
            return response
    except HTTPException:
        raise
    except Exception:
        logger.exception("四川省质控评估失败")
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail="四川省质控评估失败，请稍后重试")


@router.post("/evaluate-bundle")
async def evaluate_bundle(
    request: Request,
    req: SichuanBundleEvaluateRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "sync_admin", "super_admin")
    ),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    try:
        _reject_non_business_demo_exec(current_user, "演示账号禁止执行质控试跑")
        from ..services.saved_result_access import (
            check_saved_result_institute,
            saved_result_institute_scope,
        )

        institute_scope = await run_in_threadpool(
            saved_result_institute_scope, _current_user_id(current_user)
        )
        bundle_institute = _extract_bundle_institute_id(req.bundle_input)
        if req.institute_id is not None and str(req.institute_id).strip():
            check_saved_result_institute(institute_scope, req.institute_id)
        if bundle_institute is not None:
            check_saved_result_institute(institute_scope, bundle_institute)
        if institute_scope is not None and not (
            (isinstance(req.institute_id, str) and req.institute_id.strip())
            or bundle_institute is not None
        ):
            raise HTTPException(status_code=403, detail="缺少可信病历机构范围")

        scoped_qc_service = _request_scoped_qc_service(
            qc_service,
            current_user=current_user,
            model=req.model,
        )
        _enforce_sc_source_guard(
            scoped_qc_service,
            context="evaluate_bundle",
            rule_ids=req.rule_ids,
            block_batch=False,
        )
        target_catalog_institute = (
            str(req.institute_id or "").strip()
            or str(bundle_institute or "").strip()
            or str(institute_scope or "").strip()
        )
        with activate_live_institute_catalogs(target_catalog_institute):
            result = await evaluate_running_final_bundle(
                qc_service=scoped_qc_service,
                scene=req.scene,
                institute_id=req.institute_id,
                patient_id=req.patient_id,
                visit_id=req.visit_id,
                bundle_input=req.bundle_input,
                rule_ids=list(req.rule_ids or []),
                schema=str(req.schema or "public").strip() or "public",
            )
        return success_response(
            data=result,
            message="bundle 质控评估完成",
            trace_id=get_trace_id(request),
        )
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception:
        logger.exception("bundle 质控评估失败")
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail="bundle 质控评估失败，请稍后重试")


@router.post("/evaluate-rule-for-visit")
async def evaluate_rule_for_visit(
    request: Request,
    req: SichuanRuleVisitEvaluateRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "sync_admin", "super_admin")
    ),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    try:
        _reject_non_business_demo_exec(current_user, "演示账号禁止执行规则试跑")
        from ..services.saved_result_access import (
            check_saved_result_institute,
            saved_result_institute_scope,
        )

        institute_scope = await run_in_threadpool(
            saved_result_institute_scope, _current_user_id(current_user)
        )
        check_saved_result_institute(institute_scope, req.institute_id)
        scoped_qc_service = _request_scoped_qc_service(
            qc_service,
            current_user=current_user,
            model=req.model,
        )
        _enforce_sc_source_guard(
            scoped_qc_service,
            context="evaluate_rule_for_visit",
            rule_ids=[req.rule_id],
            block_batch=False,
        )
        with activate_live_institute_catalogs(req.institute_id):
            result = await scoped_qc_service.evaluate_rule_for_visit(
                rule_id=req.rule_id,
                institute_id=req.institute_id,
                patient_id=req.patient_id,
                visit_id=req.visit_id,
                source_schema=req.source_schema,
                bundle_schema=str(req.bundle_schema or "public").strip() or "public",
                force_refresh_bundle=bool(req.force_refresh_bundle),
            )
        return success_response(
            data=result,
            message="规则级 visit 质控评估完成",
            trace_id=get_trace_id(request),
        )
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception:
        logger.exception("规则级 visit 质控失败")
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail="规则级 visit 质控失败，请稍后重试")


@router.post("/evaluate/batch")
async def evaluate_batch(
    request: Request,
    req: SichuanBatchRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "super_admin")
    ),
    qc_service: SichuanQCService = Depends(get_qc_service)
):
    try:
        _reject_non_business_demo_exec(current_user, "演示账号禁止执行批量质控试跑")
        _enforce_sc_source_guard(
            qc_service,
            context="evaluate_batch",
            rule_ids=None,
            block_batch=False,
        )
        payloads = [
            {
                "document_id": d.document_id,
                "content": d.document_content,
                "document_type": d.document_type or "病程记录",
            }
            for d in req.documents
        ]
        results = await qc_service.evaluate_batch(payloads)

        total_documents = len(results)
        successful_evaluations = len([r for r in results])
        total_tokens = sum(int(r.get("token_usage", {}).get("total_tokens", 0)) for r in results)
        total_processing_time = sum(float(r.get("api_time", 0.0)) for r in results)

        total_rules_evaluated = 0
        total_compliant_rules = 0
        eval_summaries = []

        for r in results:
            doc_total_rules = int(r.get("total_rules", 0))
            total_rules_evaluated += doc_total_rules
            rate = float(r.get("evaluation_summary", {}).get("compliance_rate", 0.0))
            compliant = int(doc_total_rules * rate / 100.0) if doc_total_rules else 0
            total_compliant_rules += compliant
            eval_summaries.append(
                {
                    "document_id": r.get("document_id", "unknown"),
                    "total_rules": doc_total_rules,
                    "compliant_rules": compliant,
                    "compliance_rate": rate,
                    "overall_grade": _grade_from_rate(rate),
                    "processing_time": float(r.get("api_time", 0.0)),
                    "token_usage": int(r.get("token_usage", {}).get("total_tokens", 0)),
                    "critical_violations": int(r.get("evaluation_summary", {}).get("issues_found", 0)),
                }
            )

        response = {
            "batch_summary": {
                "total_documents": total_documents,
                "successful_evaluations": successful_evaluations,
                "success_rate": (successful_evaluations / total_documents * 100) if total_documents > 0 else 0,
                "total_rules_evaluated": total_rules_evaluated,
                "total_compliant_rules": total_compliant_rules,
                "overall_compliance_rate": (total_compliant_rules / total_rules_evaluated * 100) if total_rules_evaluated > 0 else 0,
            },
            "performance_metrics": {
                "total_processing_time": total_processing_time,
                "avg_processing_time": total_processing_time / successful_evaluations if successful_evaluations > 0 else 0,
                "total_token_usage": total_tokens,
                "avg_token_usage": total_tokens / successful_evaluations if successful_evaluations > 0 else 0,
                "total_estimated_cost": total_tokens / 1000 * 0.002,
            },
            "optimization_metrics": {
                "token_savings_rate": 0.80,
                "estimated_original_tokens": total_tokens * 5,
                "actual_tokens_saved": total_tokens * 4,
                "total_cost_savings": total_tokens * 4 / 1000 * 0.002,
            },
            "evaluation_results": eval_summaries,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "success",
        }
        return response
    except HTTPException:
        raise
    except Exception:
        logger.exception("四川省批量质控评估失败")
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail="四川省批量质控评估失败，请稍后重试")


def _sichuan_workspace_service(*, readonly: bool = False) -> CustomQCWorkspaceService:
    return CustomQCWorkspaceService(readonly=readonly)


def get_result_feedback_demo_store() -> ResultFeedbackDemoStore:
    """反馈演示版 Store 依赖。

    这里不在应用启动时访问反馈表；表未迁移时只在反馈请求期间返回 503，
    保证质控结果读取链不被新功能拖垮。
    """

    return ResultFeedbackDemoStore()


def _project_demo_feedback_record_context(
    items: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    identities: Dict[tuple[str, str, str], Dict[str, str]] = {}
    for item in items:
        identity = item.get("_record_identity")
        if not isinstance(identity, dict):
            continue
        key = (
            str(identity.get("institute_id") or "").strip(),
            str(identity.get("patient_id") or "").strip(),
            str(identity.get("visit_id") or "").strip(),
        )
        if all(key):
            identities[key] = {
                "institute_id": key[0],
                "patient_id": key[1],
                "visit_id": key[2],
            }

    records_by_identity: Dict[tuple[str, str, str], Dict[str, Any]] = {}
    if identities:
        try:
            records = _sichuan_workspace_service().collect_records(
                scope="all",
                department=None,
                doctor=None,
                date_field="admission",
                start_date=None,
                end_date=None,
                keyword=None,
                record_refs=list(identities.values()),
            )
        except Exception:
            logger.warning("读取质控反馈病例展示信息失败", exc_info=True)
            records = []
        for record in records:
            key = (
                str(record.get("institute_id") or "").strip(),
                str(record.get("patient_id") or "").strip(),
                str(record.get("visit_id") or record.get("record_id") or "").strip(),
            )
            if all(key):
                records_by_identity[key] = record

    projected: List[Dict[str, Any]] = []
    for item in items:
        identity = item.get("_record_identity")
        identity_key = (
            str(identity.get("institute_id") or "").strip(),
            str(identity.get("patient_id") or "").strip(),
            str(identity.get("visit_id") or "").strip(),
        ) if isinstance(identity, dict) else ("", "", "")
        record = records_by_identity.get(identity_key, {})
        visit_id = str(record.get("visit_id") or identity_key[2] or "").strip()
        safe_item = {
            key: value
            for key, value in item.items()
            if not str(key).startswith("_")
        }
        safe_item.update(
            {
                "patient_name": str(record.get("patient_name") or "").strip(),
                "record_number": str(
                    record.get("inpat_no")
                    or record.get("mr_no")
                    or visit_id
                    or ""
                ).strip(),
                "visit_id": visit_id,
                "department": str(record.get("department") or "").strip(),
                "care_phase": str(record.get("scope") or "").strip(),
            }
        )
        projected.append(safe_item)
    return projected


def _require_demo_feedback_account(current_user: Dict[str, Any]) -> Dict[str, Any]:
    """固定反馈集合允许演示账号和sync_admin超级管理员操作。"""

    if "sync_admin" in _extract_user_roles(current_user):
        return current_user

    user_id = str(current_user.get("id") or current_user.get("user_id") or "").strip()
    email = str(current_user.get("email") or "").strip().lower()
    if user_id != "admin-001" or email != "admin@medqc.com":
        raise HTTPException(status_code=403, detail="当前账号不支持质控结果反馈演示")
    return current_user


def _require_demo_feedback_reader(current_user: Dict[str, Any]) -> Dict[str, Any]:
    """同步管理员可查看演示反馈，提交仍仅允许原固定演示账号。"""
    if "sync_admin" in _extract_user_roles(current_user):
        return current_user
    return _require_demo_feedback_account(current_user)


def _parse_demo_feedback_payload(body: Dict[str, Any]) -> QcResultFeedbackRequest:
    """把校验错误收敛为安全文案，避免 422 回显用户输入。"""

    try:
        payload = QcResultFeedbackRequest.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail="反馈参数不符合要求") from exc
    if contains_sensitive_feedback_text(payload.comment):
        raise HTTPException(status_code=400, detail="说明中不能填写患者身份或联系方式")
    return payload


def _raise_demo_feedback_store_error(exc: Exception) -> None:
    if isinstance(exc, ResultFeedbackDemoStoreUnavailable):
        raise HTTPException(status_code=503, detail="反馈功能暂不可用") from exc
    if isinstance(exc, ResultFeedbackDemoNotFound):
        raise HTTPException(status_code=404, detail="质控结果不存在") from exc
    if isinstance(exc, ResultFeedbackDemoConflict):
        raise HTTPException(status_code=409, detail="质控结果无法唯一确认") from exc
    raise exc


def _shared_sample_pool_service() -> CustomQCSamplePoolService:
    return CustomQCSamplePoolService()


_SHARED_SAMPLE_JOB_READ_ROLES = frozenset({"admin", "qc_manager", "sync_admin"})
_SHARED_SAMPLE_JOB_SOURCES = frozenset(
    {"manual_problem_sample_pool", "manual_sample_formal_fast_screen_full"}
)


def _resolve_shared_sample_pool_latest_job(
    *,
    workspace: CustomQCWorkspaceService,
    job_id: str,
    current_user: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    if not _extract_user_roles(current_user).intersection(_SHARED_SAMPLE_JOB_READ_ROLES):
        return None
    from ..services.saved_result_access import saved_result_institute_scope

    try:
        institute_scope = saved_result_institute_scope(_current_user_id(current_user))
    except HTTPException as exc:
        if exc.status_code == 403:
            return None
        raise
    resolved = _shared_sample_pool_service().resolve_unique_pool_id_for_latest_job(
        job_id=job_id
    )
    if not resolved:
        return None
    pool_id, job_created_by = resolved
    job = workspace.get_batch_job(job_id=job_id, created_by=job_created_by)
    if not _is_workspace_batch_job(job):
        return None
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    if str(filters.get("sample_pool_id") or "").strip() != pool_id:
        return None
    source = str(filters.get("source") or "").strip().lower()
    if source not in _SHARED_SAMPLE_JOB_SOURCES:
        return None
    if not _job_belongs_to_institute_scope(job, institute_scope):
        return None
    return job


async def _run_sichuan_workspace_batch_job(job_id: str) -> None:
    from ..services.qc_diagnostics.support_store import capture_for_job, finalize
    workspace = _sichuan_workspace_service()
    capture = capture_for_job(workspace, job_id)
    try:
        get_batch_job_for_processing = getattr(workspace, "get_batch_job_for_processing", None)
        job = (
            get_batch_job_for_processing(job_id=job_id)
            if callable(get_batch_job_for_processing)
            else {}
        )
        filters = job.get("filters") if isinstance(job, dict) and isinstance(job.get("filters"), dict) else {}
        if str(filters.get("rule_set_key") or "").strip() == LUXIAN_0916_QC_RULE_SET_KEY:
            from ..services.luxian_0916.batch_worker import run_luxian_0916_batch_job

            qc_service = await get_qc_service()
            await run_luxian_0916_batch_job(
                job_id,
                workspace=workspace,
                # 0916 每份病历只发一次受控语义提取请求，直接复用系统全局
                # HTTP 槽位；不再维护质控集专属的并发配置。
                max_record_concurrency=qc_service.client.http_max_concurrency,
            )
        else:
            await run_sichuan_workspace_batch_job(
                job_id, workspace=workspace, qc_service_provider=get_qc_service,
                diagnostic_capture=capture,
            )
    finally:
        if capture is not None:
            finalize(job_id)


def resume_queued_luxian_0609_workspace_jobs() -> int:
    """应用重启时重投持久化队列；多进程重复投递由正式 Worker 的领取 CAS 拦截。"""

    job_ids = _sichuan_workspace_service().list_queued_luxian_0609_batch_job_ids()
    for job_id in job_ids:
        submit_detached_task(
            "sichuan_workspace_batch_job_startup_resume",
            _run_sichuan_workspace_batch_job,
            job_id,
        )
    if job_ids:
        logger.info("重新投递 %d 个尚未领取的 LX0609 批量质控任务", len(job_ids))
    return len(job_ids)


_LX0609_RECOVERY_MONITOR: asyncio.Task[None] | None = None
_LX0609_RECOVERY_SCAN_SECONDS = 30
_LX0609_LEASE_STALE_AFTER = timedelta(minutes=3)


def recover_stale_legacy_luxian_0609_jobs(
    workspace: Optional[CustomQCWorkspaceService] = None,
    *,
    stale_before: Optional[datetime] = None,
    submit_job: Any = None,
) -> dict[str, tuple[str, ...]]:
    """巡检失联 legacy 任务；仅做租约过期围栏终结，不再自动派生业务续跑任务。"""
    _ = submit_job
    svc = workspace if workspace is not None else _sichuan_workspace_service()
    cutoff = stale_before if stale_before is not None else (datetime.utcnow() - _LX0609_LEASE_STALE_AFTER)
    expired = tuple(svc.fail_stale_luxian_0609_running_jobs(stale_before=cutoff))
    return {"expired": expired, "resumed": ()}


async def _monitor_luxian_0609_stale_attempts() -> None:
    while True:
        await asyncio.sleep(_LX0609_RECOVERY_SCAN_SECONDS)
        try:
            outcome = await asyncio.to_thread(recover_stale_legacy_luxian_0609_jobs)
            if outcome["expired"]:
                logger.warning(
                    "已停止 %d 个续约过期的 LX0609 执行尝试",
                    len(outcome["expired"]),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("LX0609 任务续约巡检失败")


def start_luxian_0609_task_recovery_monitor() -> None:
    global _LX0609_RECOVERY_MONITOR
    if _LX0609_RECOVERY_MONITOR is None or _LX0609_RECOVERY_MONITOR.done():
        _LX0609_RECOVERY_MONITOR = asyncio.create_task(_monitor_luxian_0609_stale_attempts())


async def stop_luxian_0609_task_recovery_monitor() -> None:
    global _LX0609_RECOVERY_MONITOR
    task = _LX0609_RECOVERY_MONITOR
    _LX0609_RECOVERY_MONITOR = None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class RunningInspectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    institute_id: str = Field(min_length=1, max_length=256)
    patient_id: str = Field(min_length=1, max_length=256)
    visit_id: str = Field(min_length=1, max_length=256)
    source_id: str = Field(min_length=1, max_length=100)
    # 只有用户明确点击试评，才可调用执行器。时间从服务端快照取得。
    evaluate_snapshot: str | None = Field(default=None, max_length=40)


@router.post("/workspace/running-inspection")
async def inspect_running_record(
    request: Request,
    payload: RunningInspectionRequest,
    current_user: Dict[str, Any] = Depends(require_product_activation),
    _role_guard: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "sync_admin", "super_admin")
    ),
):
    """独立预检。只读当前授权病例，未接入底册时不给未核实病例放行。"""
    from ..services.ward_assistant.access import (
        authorize_ward_case, resolve_request_clinical_source_id,
    )
    from ..services.running_qc import load_trial_case, trial_view, evaluate_trial
    from ..services.clinical_scene_admission import scene_rejection
    from ..services.saved_result_access import saved_result_institute_scope
    from ..services.ordinary_case_owner import require_batch_case_institutes, verified_batch_aliases

    if not _extract_user_roles(current_user).intersection(_QC_SICHUAN_OPERATOR_ROLES):
        raise HTTPException(403, "无权进行运行质控预检")
    source = resolve_request_clinical_source_id(request, payload.source_id)
    ref = CaseRef(payload.institute_id, payload.patient_id, payload.visit_id)
    institute = await run_in_threadpool(saved_result_institute_scope, _current_user_id(current_user))
    aliases = frozenset()
    if institute is not None and ref.institute_id != institute:
        aliases = await run_in_threadpool(verified_batch_aliases, current_user, institute, (ref,))
    require_batch_case_institutes(institute, (ref,), aliases)
    await run_in_threadpool(authorize_ward_case, request, current_user, **ref.as_dict(), require_write=False)
    workspace = _sichuan_workspace_service(readonly=True)
    records, rejected = await run_in_threadpool(
        workspace.collect_records_for_admission, scope="running", department=None, doctor=None,
        date_field="admission", start_date=None, end_date=None, keyword=None, record_ids=None,
        record_refs=(ref,), institute_id=institute, verified_aliases=aliases,
    )
    if len(records) != 1 or CaseRef.from_mapping(records[0]) != ref:
        raise HTTPException(404, "所选住院记录不可用")
    record = records[0]
    verified = (not rejected and not scene_rejection(record, "running")
                and record.get("qc_scene_reason") == "verified_inpatient_state")
    blocked = (record.get("qc_scope") == "final" or record.get("qc_discharge_datetime")
               or record.get("qc_discharge_time_status") in {"present", "conflict"}
               or record.get("qc_scene_reason") in {"discharge_state_conflict", "discharge_document_unconfirmed"})
    base = {"formal": bool(verified and not blocked), "checks": [],
            "status": "BLOCKED" if blocked else "VERIFIED" if verified else "UNVERIFIED"}
    # 仅由服务端注册按临床来源和住院三键授权的读取器。禁止从请求接收名单、正文和状态。
    reader = getattr(request.app.state, "running_roster_reader", None)
    if (blocked or verified or reader is None or _is_confirmed_issues_only_viewer(current_user)):
        if payload.evaluate_snapshot is not None:
            raise HTTPException(409, "状态已变更或未开放试评，请重新核验")
        return success_response(data=base)
    try:
        snapshot = await run_in_threadpool(reader, source, ref)
        if snapshot is None and payload.evaluate_snapshot is None:
            return success_response(data=base)
        case = load_trial_case(snapshot, ref)
        view = trial_view(case)
        if payload.evaluate_snapshot is not None:
            if (case.status != "HIGH" or payload.evaluate_snapshot != view["as_of"]
                    or not any(item["phase"] == "ready" for item in view["checks"])):
                raise HTTPException(409, "资料已变化或尚未具备试评条件，请重新核验")
            qc = await get_qc_service()
            settings = resolve_mainline_rule_decision_settings(get_settings())
            checks = await evaluate_trial(case, llm_client=qc.adjudicator_client, settings=settings)
            latest = load_trial_case(await run_in_threadpool(reader, source, ref), ref)
            if latest != case:
                raise HTTPException(409, "资料已变化，请重新核验")
            view = trial_view(case, checks)
        return success_response(data=view)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "在院试评暂不可用，请重新核验") from None


@router.post("/workspace/batch-jobs")
async def create_workspace_batch_job(
    request: Request,
    payload: SichuanWorkspaceBatchJobCreateRequest,
    current_user: Dict[str, Any] = Depends(require_product_activation),
    _role_guard: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "sync_admin", "super_admin")
    ),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    return await admit_workspace_batch_job(request, payload, current_user, qc_service)


async def admit_workspace_batch_job(request, payload, current_user, qc_service, *, scheduled_origin=None):
    """手动与定时共用接纳owner；定时来源不是HTTP输入字段。"""
    institute_scope: Optional[str] = None
    if scheduled_origin is None:
        if not _extract_user_roles(current_user).intersection(_QC_SICHUAN_OPERATOR_ROLES):
            raise HTTPException(status_code=403, detail="当前账号无权创建四川规则批量任务")
        from ..services.saved_result_access import saved_result_institute_scope

        institute_scope = await run_in_threadpool(
            saved_result_institute_scope, _current_user_id(current_user)
        )
    requested_rule_set = get_sichuan_rule_set(payload.rule_set_key)
    if payload.diagnostic_capture:
        _reject_restricted_demo_account(current_user, "演示账号禁止采集排障诊断包")
        if not set(current_user.get("roles", [])).intersection({"admin", "super_admin"}):
            raise HTTPException(403, "仅管理员可采集完整排障包")
        if payload.rule_set_key != LUXIAN_0609_RULE_SET_KEY or len(payload.record_refs or []) != 1:
            raise HTTPException(422, "排障采集仅支持单病历泸县0609质控")
    if payload.rule_set_key and not requested_rule_set:
        raise HTTPException(status_code=422, detail=f"未知规则集: {payload.rule_set_key}")

    requested_payload_rule_ids = [
        str(item or "").strip().upper()
        for item in (payload.rule_ids or [])
        if str(item or "").strip()
    ]
    acceptance_only = get_luxian_0609_acceptance_only_rule_ids()
    if acceptance_only.intersection(requested_payload_rule_ids):
        raise HTTPException(422, "待验收规则仅支持客户样本验证显式选择")
    requested_rule_set_rule_ids = list(
        requested_payload_rule_ids
        or (requested_rule_set.rule_ids if requested_rule_set else ())
    )
    if requested_rule_set and requested_rule_set.key == LUXIAN_0609_RULE_SET_KEY:
        if not requested_payload_rule_ids:
            requested_rule_set_rule_ids = list(get_luxian_0609_customer_delivery_rule_ids())
        requested_rule_set_rule_ids = [
            rule_id
            for rule_id in requested_rule_set_rule_ids
            if str(rule_id).strip().upper() not in LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS
            and (requested_payload_rule_ids or str(rule_id).strip().upper() not in acceptance_only)
        ]
        if requested_payload_rule_ids and not requested_rule_set_rule_ids:
            raise HTTPException(status_code=422, detail="所选规则不在当前客户运行范围")
    try:
        direct_native_rule_ids = _assert_luxian_0609_formal_customer_rule_ids(
            rule_set_key=(requested_rule_set.key if requested_rule_set else ""),
            rule_ids=tuple(requested_rule_set_rule_ids),
            context="workspace_batch_create",
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    is_direct_native_selection = bool(
        requested_rule_set
        and requested_rule_set.key == LUXIAN_0609_RULE_SET_KEY
        and requested_rule_set_rule_ids
        and len(direct_native_rule_ids) == len(set(requested_rule_set_rule_ids))
    )
    active_customer_rule_ids, pending_customer_rule_ids = (
        partition_luxian_0609_rule_scope(direct_native_rule_ids)
        if is_direct_native_selection
        else ((), ())
    )

    if requested_rule_set:
        rule_ids = (
            list(active_customer_rule_ids)
            if is_direct_native_selection
            else list(requested_rule_set.rule_ids)
        )
        effective_scope = (
            payload.scope
            if is_direct_native_selection
            else requested_rule_set.scope or payload.scope
        )
        rule_set_key = requested_rule_set.key
        rule_set_name = requested_rule_set.name
        rule_set_version = requested_rule_set.version
        execution_strategy = normalize_execution_strategy(requested_rule_set.execution_strategy)
        quality_profile = requested_rule_set.quality_profile
        bucket_strategy = requested_rule_set.bucket_strategy
        batch_output_mode = requested_rule_set.batch_output_mode
        enable_selective_refine = requested_rule_set.enable_selective_refine
        refine_confidence_threshold = requested_rule_set.refine_confidence_threshold
        max_refine_candidates = requested_rule_set.max_refine_candidates
    else:
        rule_ids = [str(item).strip() for item in (payload.rule_ids or []) if str(item).strip()]
        effective_scope = payload.scope
        rule_set_key = ""
        rule_set_name = ""
        rule_set_version = ""
        execution_strategy = normalize_execution_strategy(payload.execution_strategy)
        quality_profile = _normalize_quality_profile(payload.quality_profile)
        bucket_strategy = _normalize_bucket_strategy(payload.bucket_strategy)
        batch_output_mode = _normalize_batch_output_mode(
            payload.batch_output_mode,
            quality_profile=quality_profile,
        )
        enable_selective_refine = bool(payload.enable_selective_refine is True)
        refine_confidence_threshold = _normalize_refine_threshold(payload.refine_confidence_threshold)
        max_refine_candidates = _normalize_max_refine_candidates(payload.max_refine_candidates)

    if not rule_ids:
        raise HTTPException(status_code=422, detail="rule_ids 不能为空")
    if is_direct_native_selection and payload.record_ids:
        raise HTTPException(
            status_code=422,
            detail="LX0609质控任务不接受 record_ids，请改用 record_refs",
        )
    task_settings_snapshot = None
    task_runtime_snapshot = None
    if is_direct_native_selection:
        effective_settings = resolve_mainline_rule_decision_settings(get_settings())
        try:
            assert_luxian_0609_customer_native_delivery_ready(
                effective_settings,
                context="workspace_batch_create",
            )
            formal_package_plan = build_luxian_0609_package_plan_from_settings(
                inventory=load_luxian_0609_dependency_inventory(),
                selected_rule_ids=direct_native_rule_ids,
                settings=effective_settings,
            )
            assert_luxian_0609_formal_package_plan_native_only(
                formal_package_plan,
                context="workspace_batch_create",
            )
            task_settings_snapshot = capture_luxian_0609_task_settings(effective_settings)
            task_runtime_snapshot = capture_luxian_0609_task_runtime(qc_service)
        except ValueError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    compatibility_rule_ids = (
        formal_package_plan.compatibility_execution_rule_ids
        if is_direct_native_selection
        else tuple(rule_ids)
    )
    if compatibility_rule_ids:
        _enforce_sc_source_guard(
            qc_service,
            context="workspace_batch_create",
            rule_ids=list(compatibility_rule_ids),
            block_batch=True,
        )

    workspace = _sichuan_workspace_service()
    normalized_scope = _normalize_scope(effective_scope)
    run_mode = _normalize_run_mode(payload.run_mode) if payload.run_mode else "parallel"
    try:
        requested_record_refs = (
            case_refs_from_records(payload.record_refs or []) if payload.record_refs else ()
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if payload.record_refs and len(requested_record_refs) != len(payload.record_refs):
        raise HTTPException(status_code=422, detail="record_refs 不可重复")
    from ..services.ordinary_case_owner import require_batch_case_institutes, verified_batch_aliases
    verified_aliases = frozenset()
    if scheduled_origin is None:
        if institute_scope is not None and is_direct_native_selection and (
            not requested_record_refs or any(ref.institute_id != institute_scope for ref in requested_record_refs)
        ):
            verified_aliases = await run_in_threadpool(
                verified_batch_aliases, current_user, institute_scope, requested_record_refs
            )
        require_batch_case_institutes(institute_scope, requested_record_refs, verified_aliases)
    collect_kwargs: Dict[str, Any] = dict(
        scope=normalized_scope,
        department=payload.department,
        doctor=payload.doctor,
        date_field=_normalize_date_field(payload.date_field),
        start_date=payload.start_date,
        end_date=payload.end_date,
        keyword=payload.keyword,
        record_ids=None if requested_record_refs else payload.record_ids or None,
        record_refs=requested_record_refs or None,
    )
    if payload.sync_scope == "today_inpatient":
        collect_kwargs["sync_scope"] = payload.sync_scope
    scheduled_running_as_of = ""
    if scheduled_origin is not None:
        collect_kwargs["institute_id"] = scheduled_origin["institute_id"]
        if normalized_scope == "running":
            scheduled_running_as_of = str(scheduled_origin.get("running_as_of") or "").strip()
            if scheduled_running_as_of:
                collect_kwargs["running_as_of"] = scheduled_running_as_of
    elif institute_scope is not None:
        collect_kwargs["institute_id"] = institute_scope
    if verified_aliases:
        collect_kwargs["verified_aliases"] = verified_aliases
    from ..services.data_pipeline_settings import PipelineError
    from ..services.running_qc_inpatient_adapter import (
        InpatientRosterAdapterError,
        get_active_inpatient_roster_adapter,
        is_inpatient_roster_adapter_enabled,
    )
    from ..services.running_qc_worker_adapter import (
        INPATIENT_SOURCE_MODE,
        collect_inpatient_roster_admission_records,
    )

    admission_reader = getattr(workspace, "collect_records_for_admission", None)
    running_blocked_cases: list[dict[str, Any]] = []
    inpatient_admission_meta: Optional[dict[str, Any]] = None
    active_inpatient_adapter = (
        get_active_inpatient_roster_adapter(request)
        if normalized_scope == "running"
        else None
    )
    use_inpatient_roster = bool(
        normalized_scope == "running"
        and (
            active_inpatient_adapter is not None
            or (
                scheduled_origin is not None
                and str(scheduled_origin.get("inpatient_source_mode") or "") == INPATIENT_SOURCE_MODE
            )
            or is_inpatient_roster_adapter_enabled()
        )
    )
    try:
        if use_inpatient_roster:
            if active_inpatient_adapter is None:
                raise HTTPException(
                    status_code=503,
                    detail="独立在院数据源只读适配器不可用，运行质控已拒绝回退出院库",
                )
            effective_running_as_of = scheduled_running_as_of or (
                datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
            )
            try:
                records, roster_blocked, inpatient_admission_meta = await run_in_threadpool(
                    collect_inpatient_roster_admission_records,
                    active_inpatient_adapter,
                    source_id=str(
                        (scheduled_origin or {}).get("source_id")
                        or active_inpatient_adapter.source_id
                    ),
                    institute_id=collect_kwargs.get("institute_id"),
                    department=payload.department,
                    running_as_of=effective_running_as_of,
                    expected_batch_id=(scheduled_origin or {}).get("inpatient_roster_batch_id"),
                    expected_sha256=(scheduled_origin or {}).get("inpatient_roster_sha256"),
                    record_refs=requested_record_refs or None,
                )
            except InpatientRosterAdapterError as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.user_message) from exc
            if roster_blocked:
                if scheduled_origin is not None:
                    running_blocked_cases.extend(roster_blocked)
                else:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "code": "case_scene_admission_failed",
                            "message": "所选病例在院底册状态未满足运行质控可执行条件，请核对逐项原因。",
                            "cases": roster_blocked,
                        },
                    )
        elif is_direct_native_selection and callable(admission_reader):
            records, scene_rejections = admission_reader(**collect_kwargs)
            if scene_rejections:
                if scheduled_origin is not None and normalized_scope == "running":
                    # 凌晨全院运行质控不得因个别未核验/冲突病例一票否决整院：
                    # 先按可靠 selection_index 将未通过准入的病例从执行候选中切出并完整保留至 blocked_cases
                    rejected_indices: set[int] = set()
                    for rej in scene_rejections:
                        if not isinstance(rej, Mapping):
                            continue
                        raw_idx = rej.get("selection_index")
                        if isinstance(raw_idx, int) and 0 <= raw_idx < len(records):
                            rejected_indices.add(raw_idx)
                            rej_clean = {k: v for k, v in rej.items() if k != "selection_index"}
                            merged_blocked = {
                                **dict(records[raw_idx]),
                                **rej_clean,
                                "original_selection_index": raw_idx,
                                "roster_status": str(
                                    records[raw_idx].get("roster_status")
                                    or rej.get("discharge_state")
                                    or rej.get("scene")
                                    or "CONFLICT"
                                ).upper(),
                            }
                            running_blocked_cases.append(merged_blocked)
                        else:
                            running_blocked_cases.append(
                                {k: v for k, v in rej.items() if k != "selection_index"}
                            )
                    if rejected_indices:
                        records = [
                            rec
                            for idx, rec in enumerate(records)
                            if idx not in rejected_indices
                        ]
                else:
                    raise HTTPException(status_code=422, detail={
                        "code": "case_scene_admission_failed",
                        "message": "所选病例场景未确认或与质控范围不符，请核对逐项原因。",
                        "cases": scene_rejections,
                    })
        else:
            records = workspace.collect_records(**collect_kwargs)
    except HTTPException:
        raise
    except PipelineError as exc:
        msg = (
            "当前东华 CDM 数据源不支持「今日在院」实时筛选，请切换为「全部」或直接勾选具体病历后发起质控"
            if exc.code == "clinical_source_live_status_not_supported"
            else exc.code
        )
        raise HTTPException(status_code=exc.status, detail=msg) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if normalized_scope == "running" and records:
        from ..services.luxian_0609.clinical_material_policy import has_running_admission_basis

        admission_eligible_records: list[dict[str, Any]] = []
        admission_missing_rejections: list[dict[str, Any]] = []
        for rec in records:
            ok_basis, basis_reason = has_running_admission_basis(
                rec,
                evaluation_cutoff=scheduled_running_as_of or None,
            )
            if ok_basis:
                admission_eligible_records.append(rec)
            else:
                admission_missing_rejections.append(
                    {
                        **dict(rec),
                        "code": basis_reason or "missing_admission_basis",
                        "reason": (
                            "病例入院或核验晚于冻结截止时刻，不纳入本截面质控"
                            if basis_reason in {"future_admission_after_cutoff", "future_verification_after_cutoff"}
                            else "病例在院状态未满足可执行条件，暂缓执行"
                            if str(basis_reason or "").startswith("roster_status_not_executable:")
                            else "缺少有效入院记录及可靠入院登记时间，仅作观察，不进入运行质控执行与分母"
                        ),
                        "roster_status": "OBSERVATION_ONLY",
                        "observation_only": True,
                    }
                )
        if admission_missing_rejections:
            if scheduled_origin is not None:
                running_blocked_cases.extend(admission_missing_rejections)
                records = admission_eligible_records
            else:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "running_admission_basis_missing",
                        "message": "所选病例缺少有效入院记录或可靠入院登记时间，仅作观察，禁止进入运行质控执行。",
                        "cases": admission_missing_rejections,
                    },
                )

    running_shard_plan = None
    if scheduled_origin is not None:
        if any(str(record.get("institute_id") or "") != scheduled_origin["institute_id"] for record in records):
            raise HTTPException(403, "定时计划候选机构不匹配")
        if normalized_scope == "running":
            from ..services.running_qc_scheduled_pipeline import (
                plan_running_hospital_shards,
                resolve_running_case_cohort,
            )

            try:
                running_shard_plan = plan_running_hospital_shards(
                    records,
                    shard_group_id=str(scheduled_origin["run_id"]),
                    blocked_records=running_blocked_cases,
                    shard_size=int(scheduled_origin.get("shard_size") or 500),
                    max_records=int(scheduled_origin.get("max_records") or 20000),
                    evaluation_cutoff=scheduled_running_as_of or None,
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            records = list(running_shard_plan.shards[0]) if running_shard_plan.shards else []
            frozen_refs: list[dict[str, Any]] = []
            for r in running_shard_plan.eligible_cases:
                r_status, r_verified, r_trial = resolve_running_case_cohort(r)
                frozen_item: dict[str, Any] = {
                    "institute_id": str(r.get("institute_id") or ""),
                    "patient_id": str(r.get("patient_id") or ""),
                    "visit_id": str(r.get("visit_id") or r.get("record_id") or ""),
                    "department": str(r.get("department") or ""),
                    "attending_doctor": str(r.get("attending_doctor") or ""),
                    "roster_status": r_status,
                    "verified_inpatient": r_verified,
                    "is_trial": r_trial,
                    "source_id": str(r.get("source_id") or scheduled_origin.get("source_id") or ""),
                    "qc_scene_reason": str(r.get("qc_scene_reason") or ""),
                    "qc_scene_source": str(r.get("qc_scene_source") or ""),
                    "qc_scene_verified_at": r.get("qc_scene_verified_at") or r.get("checked_at"),
                    "qc_admission_datetime": r.get("qc_admission_datetime") or r.get("admission_at"),
                    "admission_at": r.get("admission_at") or r.get("qc_admission_datetime"),
                    "admission_precision": r.get("admission_precision"),
                    "has_valid_admission_record": r.get("has_valid_admission_record"),
                    "time_eligible": r.get("time_eligible"),
                    "content_eligible": r.get("content_eligible"),
                }
                if isinstance(r.get("admission_basis"), Mapping):
                    frozen_item["admission_basis"] = dict(r["admission_basis"])
                frozen_refs.append(frozen_item)
            scheduled_origin = {
                **scheduled_origin,
                **(inpatient_admission_meta or {}),
                "shard_group_id": running_shard_plan.shard_group_id,
                "shard_index": 0,
                "shard_total": max(1, len(running_shard_plan.shards)),
                "frozen_total_records": running_shard_plan.total_frozen_cases,
                "frozen_denominator_refs": frozen_refs,
                "blocked_cases": list(running_shard_plan.blocked_cases),
            }
        elif len(records) > scheduled_origin["max_records"]:
            raise HTTPException(422, "定时计划病历超过单次上限，请缩小筛选范围")
    if not records:
        raise HTTPException(status_code=422, detail="当前筛选条件下没有可执行病历")

    try:
        effective_record_refs = case_refs_from_records(records)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="病历缺少完整三坐标，无法创建质控任务") from exc
    if scheduled_origin is None:
        require_batch_case_institutes(institute_scope, effective_record_refs, verified_aliases)
    if requested_record_refs and set(effective_record_refs) != set(requested_record_refs):
        raise HTTPException(status_code=422, detail="所选病历与服务端匹配结果不一致，请刷新后重试")
    if payload.record_ids and not requested_record_refs:
        refs_by_visit: Dict[str, set[CaseRef]] = {}
        for ref in effective_record_refs:
            refs_by_visit.setdefault(ref.visit_id, set()).add(ref)
        ambiguous_visit_ids = sorted(
            visit_id for visit_id, refs in refs_by_visit.items() if len(refs) > 1
        )
        if ambiguous_visit_ids:
            raise HTTPException(
                status_code=422,
                detail="所选住院号对应多份病历，请使用三坐标重新选择",
            )
    effective_record_ids = sorted({ref.visit_id for ref in effective_record_refs})
    effective_record_ref_payload = [ref.as_dict() for ref in effective_record_refs]
    record_scene_snapshot = _build_workspace_record_scene_snapshot(
        records,
        query_scope=normalized_scope,
        primary_documents_only=is_direct_native_selection,
    )
    task_frozen_date = (
        datetime.now().astimezone().date().isoformat()
        if is_direct_native_selection
        else ""
    )
    record_evaluation_snapshot = (
        build_record_evaluation_horizon_snapshot(
            records,
            task_frozen_date=task_frozen_date,
        )
        if task_frozen_date
        else []
    )
    reference_catalogs_snapshot = (
        capture_catalog_snapshots_for_institutes(
            ref.institute_id for ref in effective_record_refs
        )
        if is_direct_native_selection
        else None
    )
    idempotency_payload = {
        **({"daily_schedule": scheduled_origin} if scheduled_origin is not None else {}),
        **(
            {
                "inpatient_source_mode": inpatient_admission_meta["inpatient_source_mode"],
                "inpatient_roster_batch_id": inpatient_admission_meta.get("inpatient_roster_batch_id"),
                "inpatient_roster_sha256": inpatient_admission_meta.get("inpatient_roster_sha256"),
                "source_id": inpatient_admission_meta.get("source_id"),
            }
            if inpatient_admission_meta is not None
            else {}
        ),
        **({LX0609_TASK_SETTINGS_FILTER_KEY: task_settings_snapshot} if task_settings_snapshot is not None else {}),
        **({LX0609_TASK_RUNTIME_FILTER_KEY: task_runtime_snapshot} if task_runtime_snapshot is not None else {}),
        **({LX0609_REFERENCE_CATALOGS_FILTER_KEY: reference_catalogs_snapshot} if reference_catalogs_snapshot is not None else {}),
        **({"diagnostic_capture": True} if payload.diagnostic_capture else {}),
        "scope": normalized_scope,
        "query_scope": normalized_scope,
        **(
            {"sync_scope": payload.sync_scope}
            if payload.sync_scope == "today_inpatient"
            else {}
        ),
        "department": payload.department or "",
        "doctor": payload.doctor or "",
        "date_field": _normalize_date_field(payload.date_field),
        "start_date": payload.start_date or "",
        "end_date": payload.end_date or "",
        "keyword": payload.keyword or "",
        "record_refs": effective_record_ref_payload,
        "record_scene_snapshot": record_scene_snapshot,
        "rule_set_key": rule_set_key,
        "rule_ids": sorted({str(rule_id).strip().upper() for rule_id in rule_ids if str(rule_id).strip()}),
        **(
            {
                "customer_rule_ids": sorted(
                    {str(rule_id).strip().upper() for rule_id in direct_native_rule_ids if str(rule_id).strip()}
                )
            }
            if is_direct_native_selection
            else {}
        ),
        "execution_strategy": execution_strategy,
        "quality_profile": quality_profile,
        "bucket_strategy": bucket_strategy,
        "batch_output_mode": batch_output_mode,
        "run_mode": run_mode,
        **({"task_frozen_date": task_frozen_date} if task_frozen_date else {}),
        **(
            {"record_evaluation_snapshot": record_evaluation_snapshot}
            if record_evaluation_snapshot
            else {}
        ),
    }
    from ..database.clinical_connection import source_binding
    binding = source_binding()
    if binding:
        idempotency_payload["clinical_source_binding"] = binding
    idempotency_digest = hashlib.sha256(
        json.dumps(idempotency_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:24]
    idempotency_key = f"sichuan-workspace-run:{idempotency_digest}"
    created_by = _current_user_id(current_user)
    for active_status in (() if scheduled_origin is not None else ("queued", "running")):
        active_jobs = workspace.list_batch_jobs(
            created_by=created_by,
            status=active_status,
            page=1,
            page_size=100,
        )
        for active_job in list(getattr(active_jobs, "items", []) or []):
            active_filters = dict(active_job.get("filters") or {})
            if active_filters.get("idempotency_key") == idempotency_key:
                return success_response(
                    data={
                        **active_job,
                        "execution_mode": "batch",
                        "rule_count": len(rule_ids),
                        "draft_ids": rule_ids,
                        "rule_set_key": rule_set_key,
                        "rule_set_name": rule_set_name,
                        "rule_set_version": rule_set_version,
                        "execution_strategy": execution_strategy,
                        "quality_profile": quality_profile,
                        "bucket_strategy": bucket_strategy,
                        "batch_output_mode": batch_output_mode,
                        "max_refine_candidates": max_refine_candidates,
                        "run_mode": run_mode,
                        "refine_summary": (active_job.get("summary") or {}).get("refine_summary"),
                        "idempotency_reused": True,
                    },
                    message="已复用运行中的四川规则批量任务",
                    trace_id=get_trace_id(request),
                )

    try:
        assert_new_qc_task_dispatch_ready(
            eligible_for_rabbitmq=rule_set_key == LUXIAN_0609_RULE_SET_KEY,
            task_runtime_snapshot=task_runtime_snapshot,
            settings=get_settings(),
        )
    except QCDispatchEntrypointError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    pseudo_draft = {
        "id": "sichuan-rule-library",
        "rule_code": "SC-BATCH",
        "name": f"{rule_set_name or '四川规则库'}批量任务({len(rule_ids)}条规则)",
        "scene": "running" if normalized_scope == "running" else "final",
    }
    try:
        job = workspace.create_batch_job(
            draft=pseudo_draft,
            created_by=created_by,
            scope=normalized_scope,
            filters={
                **({"daily_schedule": scheduled_origin} if scheduled_origin is not None else {}),
                **(
                    {
                        "inpatient_source_mode": inpatient_admission_meta["inpatient_source_mode"],
                        "inpatient_roster_batch_id": inpatient_admission_meta.get("inpatient_roster_batch_id"),
                        "inpatient_roster_sha256": inpatient_admission_meta.get("inpatient_roster_sha256"),
                        "inpatient_roster_observed_at": inpatient_admission_meta.get("inpatient_roster_observed_at"),
                        "source_id": inpatient_admission_meta.get("source_id"),
                    }
                    if inpatient_admission_meta is not None
                    else {}
                ),
                "department": payload.department,
                "doctor": payload.doctor,
                **(
                    {"sync_scope": payload.sync_scope}
                    if payload.sync_scope == "today_inpatient"
                    else {}
                ),
                "date_field": _normalize_date_field(payload.date_field),
                "start_date": payload.start_date,
                "end_date": payload.end_date,
                "keyword": payload.keyword,
                "record_refs": effective_record_ref_payload,
                "query_scope": normalized_scope,
                "rule_ids": rule_ids,
                "paused_customer_rule_ids": list(pending_customer_rule_ids),
                **(
                    {
                        PAUSED_CUSTOMER_RULE_REASONS_FILTER_KEY: freeze_luxian_0609_paused_rule_reasons(
                            pending_customer_rule_ids
                        )
                    }
                    if pending_customer_rule_ids
                    else {}
                ),
                "rule_set_key": rule_set_key,
                **({LX0609_TASK_SETTINGS_FILTER_KEY: task_settings_snapshot} if task_settings_snapshot is not None else {}),
                **({LX0609_TASK_RUNTIME_FILTER_KEY: task_runtime_snapshot} if task_runtime_snapshot is not None else {}),
                **({LX0609_REFERENCE_CATALOGS_FILTER_KEY: reference_catalogs_snapshot} if reference_catalogs_snapshot is not None else {}),
                "rule_set_name": rule_set_name,
                "rule_set_version": rule_set_version,
                "execution_strategy": execution_strategy,
                "quality_profile": quality_profile,
                "bucket_strategy": bucket_strategy,
                "batch_output_mode": batch_output_mode,
                "enable_selective_refine": enable_selective_refine,
                "refine_confidence_threshold": refine_confidence_threshold,
                "max_refine_candidates": max_refine_candidates,
                "source": "sichuan_rule_workspace",
                **({"diagnostic_capture": True} if payload.diagnostic_capture else {}),
                "run_mode": run_mode,
                **({"task_frozen_date": task_frozen_date} if task_frozen_date else {}),
                "idempotency_key": idempotency_key,
                "idempotency_payload": idempotency_payload,
                "record_scene_snapshot": record_scene_snapshot,
                **(
                    {"record_evaluation_snapshot": record_evaluation_snapshot}
                    if record_evaluation_snapshot
                    else {}
                ),
                **(
                    {
                        "selected_rule_ids": list(direct_native_rule_ids),
                        "scoped_customer_rule_ids": list(direct_native_rule_ids),
                        "active_customer_rule_ids": list(active_customer_rule_ids),
                        "pending_customer_rule_ids": list(pending_customer_rule_ids),
                        "record_rule_map": {
                            ref.as_key(): list(direct_native_rule_ids)
                            for ref in effective_record_refs
                        },
                        "validation_mode": "programmatic",
                        "customer_rule_count": len(direct_native_rule_ids),
                        "execution_rule_count": len(active_customer_rule_ids),
                        "pending_rule_count": len(pending_customer_rule_ids),
                    }
                    if is_direct_native_selection
                    else {}
                ),
            },
            record_ids=effective_record_ids,
            total_records=len(records),
            record_refs=effective_record_refs,
            draft_ids=rule_ids,
            execution_mode="multi",
            run_mode=run_mode,
            rule_count=len(rule_ids),
            **({"scheduled_run_id": scheduled_origin["run_id"]} if scheduled_origin is not None else {}),
        )
    except MaterialSnapshotError as exc:
        failure = safe_material_failure(str(exc))
        raise HTTPException(status_code=409, detail=f"{failure['message']}（{failure['code']}）") from None
    except QCDispatchSchemaUnavailable as exc:
        raise HTTPException(status_code=503, detail="质控任务调度存储尚未就绪") from exc
    # 全院运行质控超分片上限时，先为第 2..N 分片创建受控子任务并在根任务落库 child_job_ids，再统一投递后台执行
    child_shard_job_ids: list[str] = []
    created_child_shard_jobs: list[dict[str, Any]] = []
    if running_shard_plan is not None and len(running_shard_plan.shards) > 1:
        existing_child_ids = [
            str(cid) for cid in (job.get("child_job_ids") or []) if str(cid).strip()
        ]
        if existing_child_ids:
            child_shard_job_ids = existing_child_ids
        else:
            for shard_idx, shard_rows in enumerate(running_shard_plan.shards[1:], start=1):
                shard_refs = case_refs_from_records(shard_rows)
                shard_record_ids = sorted({ref.visit_id for ref in shard_refs})
                shard_ref_payload = [ref.as_dict() for ref in shard_refs]
                shard_scene_snap = _build_workspace_record_scene_snapshot(
                    shard_rows,
                    query_scope=normalized_scope,
                    primary_documents_only=is_direct_native_selection,
                )
                shard_eval_snap = (
                    build_record_evaluation_horizon_snapshot(
                        shard_rows, task_frozen_date=task_frozen_date
                    )
                    if task_frozen_date
                    else []
                )
                shard_origin = {
                    **scheduled_origin,
                    "shard_index": shard_idx,
                    "root_job_id": job["id"],
                }
                shard_job = workspace.create_batch_job(
                    draft=pseudo_draft,
                    created_by=created_by,
                    scope=normalized_scope,
                    parent_job_id=job["id"],
                    filters={
                        "daily_schedule": shard_origin,
                        **(
                            {
                                "inpatient_source_mode": inpatient_admission_meta["inpatient_source_mode"],
                                "inpatient_roster_batch_id": inpatient_admission_meta.get("inpatient_roster_batch_id"),
                                "inpatient_roster_sha256": inpatient_admission_meta.get("inpatient_roster_sha256"),
                                "inpatient_roster_observed_at": inpatient_admission_meta.get("inpatient_roster_observed_at"),
                                "source_id": inpatient_admission_meta.get("source_id"),
                            }
                            if inpatient_admission_meta is not None
                            else {}
                        ),
                        "department": payload.department,
                        "doctor": payload.doctor,
                        "date_field": _normalize_date_field(payload.date_field),
                        "start_date": payload.start_date,
                        "end_date": payload.end_date,
                        "keyword": payload.keyword,
                        "record_refs": shard_ref_payload,
                        "query_scope": normalized_scope,
                        "rule_ids": rule_ids,
                        "paused_customer_rule_ids": list(pending_customer_rule_ids),
                        "rule_set_key": rule_set_key,
                        **({LX0609_TASK_SETTINGS_FILTER_KEY: task_settings_snapshot} if task_settings_snapshot is not None else {}),
                        **({LX0609_TASK_RUNTIME_FILTER_KEY: task_runtime_snapshot} if task_runtime_snapshot is not None else {}),
                        **({LX0609_REFERENCE_CATALOGS_FILTER_KEY: reference_catalogs_snapshot} if reference_catalogs_snapshot is not None else {}),
                        "rule_set_name": rule_set_name,
                        "rule_set_version": rule_set_version,
                        "execution_strategy": execution_strategy,
                        "quality_profile": quality_profile,
                        "bucket_strategy": bucket_strategy,
                        "batch_output_mode": batch_output_mode,
                        "enable_selective_refine": enable_selective_refine,
                        "refine_confidence_threshold": refine_confidence_threshold,
                        "max_refine_candidates": max_refine_candidates,
                        "source": "sichuan_rule_workspace",
                        "run_mode": run_mode,
                        **({"task_frozen_date": task_frozen_date} if task_frozen_date else {}),
                        "idempotency_key": f"{idempotency_key}:shard:{shard_idx}",
                        "record_scene_snapshot": shard_scene_snap,
                        **({"record_evaluation_snapshot": shard_eval_snap} if shard_eval_snap else {}),
                        **(
                            {
                                "selected_rule_ids": list(direct_native_rule_ids),
                                "scoped_customer_rule_ids": list(direct_native_rule_ids),
                                "active_customer_rule_ids": list(active_customer_rule_ids),
                                "pending_customer_rule_ids": list(pending_customer_rule_ids),
                                "record_rule_map": {
                                    ref.as_key(): list(direct_native_rule_ids)
                                    for ref in shard_refs
                                },
                                "validation_mode": "programmatic",
                                "customer_rule_count": len(direct_native_rule_ids),
                                "execution_rule_count": len(active_customer_rule_ids),
                                "pending_rule_count": len(pending_customer_rule_ids),
                            }
                            if is_direct_native_selection
                            else {}
                        ),
                    },
                    record_ids=shard_record_ids,
                    total_records=len(shard_rows),
                    record_refs=shard_refs,
                    draft_ids=rule_ids,
                    execution_mode="multi",
                    run_mode=run_mode,
                    rule_count=len(rule_ids),
                )
                child_shard_job_ids.append(shard_job["id"])
                created_child_shard_jobs.append(shard_job)
            if child_shard_job_ids:
                child_summary_payload = {
                    "shard_group_id": running_shard_plan.shard_group_id,
                    "shard_total": len(running_shard_plan.shards),
                    "frozen_total_records": running_shard_plan.total_frozen_cases,
                    "shard_job_ids": [job["id"], *child_shard_job_ids],
                }
                updater = getattr(workspace, "update_parent_child_jobs", None)
                if not callable(updater):
                    raise HTTPException(
                        status_code=503,
                        detail="批量任务存储缺少父子分片持久化接口 update_parent_child_jobs",
                    )
                updated_root = updater(
                    parent_job_id=job["id"],
                    created_by=created_by,
                    child_job_ids=child_shard_job_ids,
                    child_summary=child_summary_payload,
                )
                if isinstance(updated_root, Mapping):
                    job = dict(updated_root)
                else:
                    job = {
                        **job,
                        "child_job_ids": list(child_shard_job_ids),
                        "child_summary": child_summary_payload,
                    }
    if should_submit_detached_qc_task(job):
        submit_detached_task(
            "sichuan_workspace_batch_job",
            _run_sichuan_workspace_batch_job,
            job["id"],
        )
    for shard_job in created_child_shard_jobs:
        if should_submit_detached_qc_task(shard_job):
            submit_detached_task(
                "sichuan_workspace_batch_job",
                _run_sichuan_workspace_batch_job,
                shard_job["id"],
            )
    return success_response(
        data={
            **job,
            "execution_mode": "batch",
            "rule_count": len(rule_ids),
            "draft_ids": rule_ids,
            "rule_set_key": rule_set_key,
            "rule_set_name": rule_set_name,
            "rule_set_version": rule_set_version,
            "execution_strategy": execution_strategy,
            "quality_profile": quality_profile,
            "bucket_strategy": bucket_strategy,
            "batch_output_mode": batch_output_mode,
            "max_refine_candidates": max_refine_candidates,
            "run_mode": run_mode,
            "refine_summary": None,
            "idempotency_reused": False,
            **(
                {
                    "shard_total": len(running_shard_plan.shards),
                    "shard_job_ids": [job["id"], *child_shard_job_ids],
                }
                if child_shard_job_ids
                else {}
            ),
        },
        message="四川规则批量任务已创建",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/rule-sets")
async def list_workspace_rule_sets(request: Request, current_user: Dict[str, Any] = Depends(get_current_user)):
    return success_response(
        data={"items": list_sichuan_rule_sets()},
        message="获取四川规则集成功",
        trace_id=get_trace_id(request),
    )


def _workspace_batch_list_item(job: Dict[str, Any]) -> Dict[str, Any]:
    """历史结果损坏只隔离本行，列表不交付未经校验的医学结果。"""
    try:
        return _workspace_batch_response_item(job, compact=True)
    except HTTPException as exc:
        if exc.status_code != 409 or exc.detail != "历史质控结果交付合同不完整，无法安全展示":
            raise
    # 只取任务元数据；不透传嵌套结果、原始摘要或旧结果文案。
    metadata = {
        key: job[key]
        for key in (
            "id", "status", "rule_code", "rule_name", "scope", "scene",
            "rule_set_key", "rule_set_id", "job_kind", "parent_job_id",
            "created_at", "started_at", "completed_at", "total_records",
            "success_count", "failed_count",
        )
        if key in job
    }
    metadata["rule_set_key"] = LUXIAN_0609_RULE_SET_KEY
    metadata["is_sample_validation"] = is_sample_validation_batch_job(job)
    metadata["task_origin"] = resolve_batch_job_origin(job)
    safe = _workspace_batch_response_item(metadata, compact=True)
    for container in (safe, safe["summary"]):
        for key in (
            "issue_records", "compliant_records", "uncertain_records",
            "result_count", "display_status_counts", "history_issue_summaries",
        ):
            container.pop(key, None)
    safe["error_message"] = "历史质控结果交付合同不完整，无法安全展示；请重新运行质控"
    return safe


@router.get("/workspace/batch-jobs")
async def list_workspace_batch_jobs(
    request: Request,
    status: Optional[str] = Query(None),
    scope: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    executor_type: Optional[str] = Query(None),
    cache_hit: Optional[str] = Query(None),
    created_start_date: Optional[str] = Query(None),
    created_end_date: Optional[str] = Query(None),
    record_id: Optional[str] = Query(None),
    view: Optional[str] = Query(None),
    exclude_validation: bool = Query(False, description="是否排除客户样本验证任务"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    workspace = _sichuan_workspace_service(readonly=True)
    owner_filter = _batch_job_owner_filter(current_user)
    exclude_validation_flag = exclude_validation is True
    if str(view or "").strip().lower() == "overview":
        # 质控记录页：只要任务元数据与进度，不读结果明细，也不返回结果计数。
        overview_kwargs: Dict[str, Any] = {
            "created_by": owner_filter,
            "status": status,
            "scope": scope,
            "query": q,
            "created_start_date": created_start_date,
            "created_end_date": created_end_date,
            "record_id": record_id,
            "page": page,
            "page_size": page_size,
        }
        if exclude_validation_flag:
            overview_kwargs["exclude_validation"] = True
        try:
            overview = await run_in_threadpool(workspace.list_batch_job_overviews, **overview_kwargs)
            overview_items = list(overview.items)
            overview_total = overview.total
        except TypeError:
            overview_kwargs.pop("exclude_validation", None)
            overview = await run_in_threadpool(workspace.list_batch_job_overviews, **overview_kwargs)
            overview_items = list(overview.items)
            overview_total = overview.total
            if exclude_validation_flag:
                overview_items = [
                    item for item in overview_items if not is_sample_validation_batch_job(item)
                ]
                overview_total = len(overview_items)
        return success_response(
            data={
                "items": [
                    project_batch_job_overview(item)
                    for item in overview_items
                    if _is_workspace_batch_job(item)
                ],
                "total": overview_total,
                "page": overview.page,
                "page_size": overview.page_size,
            },
            message="获取四川规则批量任务成功",
            trace_id=get_trace_id(request),
        )
    executor_filter = str(executor_type or "").strip().lower() or None
    cache_hit_filter: Optional[bool] = None
    cache_hit_value = str(cache_hit or "").strip().lower()
    if cache_hit_value in {"hit", "true", "1", "yes"}:
        cache_hit_filter = True
    elif cache_hit_value in {"miss", "false", "0", "no"}:
        cache_hit_filter = False

    list_kwargs: Dict[str, Any] = {
        "created_by": owner_filter,
        "draft_id": None,
        "status": status,
        "scope": scope,
        "executor_type": executor_filter,
        "cache_hit": cache_hit_filter,
        "created_start_date": created_start_date,
        "created_end_date": created_end_date,
        "record_id": record_id,
        "page": page,
        "page_size": page_size,
    }
    if exclude_validation_flag:
        list_kwargs["exclude_validation"] = True
    # 查询与逐行客户安全投影都是同步重活（一页可达数秒），放到线程池，避免阻塞其他请求。
    fallback_filter_validation = False
    try:
        result = await run_in_threadpool(workspace.list_batch_jobs, **list_kwargs, query=q)
    except TypeError:
        try:
            result = await run_in_threadpool(workspace.list_batch_jobs, **list_kwargs, q=q)
        except TypeError:
            list_kwargs.pop("exclude_validation", None)
            fallback_filter_validation = exclude_validation_flag
            try:
                result = await run_in_threadpool(workspace.list_batch_jobs, **list_kwargs, query=q)
            except TypeError:
                result = await run_in_threadpool(workspace.list_batch_jobs, **list_kwargs, q=q)
    raw_items = list(result.items)
    total_count = result.total
    if fallback_filter_validation:
        raw_items = [item for item in raw_items if not is_sample_validation_batch_job(item)]
        total_count = len(raw_items)
    items = await run_in_threadpool(
        lambda: [
            _workspace_batch_list_item(item)
            for item in raw_items
            if _is_workspace_batch_job(item)
        ]
    )
    restricted = _is_confirmed_issues_only_viewer(current_user)
    items = [project_saved_result(item, restricted=restricted) for item in items]
    return success_response(
        data={
            "items": items,
            "total": total_count,
            "page": result.page,
            "page_size": result.page_size,
        },
        message="获取四川规则批量任务成功",
        trace_id=get_trace_id(request),
    )


def _batch_job_status_for_header(job: Dict[str, Any]) -> str:
    """任务状态响应头取值：无业务自动补跑，直接反映任务当前状态。"""

    return str(job.get("status") or "").strip().lower() or "unknown"


@router.get("/workspace/batch-jobs/{job_id}")
async def get_workspace_batch_job(
    request: Request,
    job_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    workspace = _sichuan_workspace_service()
    owner_filter = _batch_job_owner_filter(current_user)
    shared_read = False
    job = await run_in_threadpool(
        workspace.get_batch_job,
        job_id=job_id,
        created_by=owner_filter,
    )
    if not job:
        job = await run_in_threadpool(
            _resolve_shared_sample_pool_latest_job,
            workspace=workspace,
            job_id=job_id,
            current_user=current_user,
        )
        shared_read = job is not None
    if not _is_workspace_batch_job(job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")
    job_status = _batch_job_status_for_header(job)
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    try:
        if str(filters.get("rule_set_key") or "").strip() == LUXIAN_0609_RULE_SET_KEY:
            job = await run_in_threadpool(
                _hydrate_luxian_canonical_batch_job_or_409,
                workspace=workspace,
                job=job,
            )
        if shared_read:
            if str(filters.get("rule_set_key") or "").strip() == LUXIAN_0916_QC_RULE_SET_KEY:
                response_data = _project_luxian_0916_shared_job(job)
            else:
                response_data = {
                    **await run_in_threadpool(_project_customer_safe_batch_job_or_409, job),
                    "read_only": True,
                }
        else:
            response_data = await run_in_threadpool(_workspace_batch_response_item, job)
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        # 结果无法安全展示时附带任务状态（只加响应头，响应体不变）：
        # 前端据此区分“仍在执行、稍后可读”与“已结束、结果不会再变”，避免对已结束任务无限轮询。
        raise HTTPException(
            status_code=409,
            detail=exc.detail,
            headers={**(exc.headers or {}), BATCH_JOB_STATUS_HEADER: job_status},
        ) from exc
    response_data = _project_saved_result_for_viewer(response_data, current_user)
    return success_response(
        data=response_data,
        message="获取四川规则批量任务详情成功",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/records/{record_id}/latest-result")
async def get_latest_workspace_record_result(
    request: Request,
    record_id: str,
    institute_id: str = Query(..., min_length=1, description="机构标识"),
    patient_id: str = Query(..., min_length=1, description="患者标识"),
    result_view: str = Query("latest", max_length=32, description="latest 或用户显式请求的 previous_valid"),
    anchor_job_id: Optional[str] = Query(None, min_length=1, max_length=128, description="已查看的最近一次取材失败任务"),
    current_user: Dict[str, Any] = Depends(
        require_roles(
            "admin",
            "qc_manager",
            "sync_admin",
            "super_admin",
            "dept_qc",
            "dept_director",
        )
    ),
):
    """返回全院范围内、同一三坐标病历的最新 LX0609 保存结果。

    ``result_view=previous_valid`` 只在用户点击后读取上一次可查看的有效结果：
    每一轮按自身归属与冻结材料核验，返回只读结果及原轮 job_id、record_ref、完成时间。
    """

    from ..services.doctor_case_scope import (
        get_case_access_scope,
        is_department_case_scope,
        resolve_saved_result_department_scope,
    )
    from ..services.saved_result_access import result_view_needs_donghua_proof

    # 纵深防御：按“谁授予本次完整结果读取权”校验本科室归属（含 qc_staff + dept_qc/dept_director 兼任）。
    case_scope = get_case_access_scope(request) if request is not None else None
    if not is_department_case_scope(case_scope):
        user_roles = {
            str(role).strip().lower()
            for role in (current_user.get("roles") or [])
            if str(role).strip()
        }
        if user_roles & {"dept_qc", "dept_director"} and not (
            user_roles & {"admin", "qc_manager", "sync_admin", "super_admin"}
        ):
            case_scope = await run_in_threadpool(
                resolve_saved_result_department_scope,
                _current_user_id(current_user),
            )
    if is_department_case_scope(case_scope):
        await run_in_threadpool(case_scope.require_case, institute_id, patient_id, record_id)
    # 直接调用路由函数时未经 FastAPI 解析，默认值仍是 Query 对象：按默认视图处理。
    result_view = result_view if isinstance(result_view, str) else "latest"
    anchor_job_id = anchor_job_id if isinstance(anchor_job_id, str) else None
    if result_view not in {"latest", "previous_valid"} or (anchor_job_id and result_view != "previous_valid"):
        raise HTTPException(status_code=422, detail="结果视图参数无效")
    needs_proof = await run_in_threadpool(
        result_view_needs_donghua_proof,
        _current_user_id(current_user),
        institute_id,
        visit_id=record_id,
        patient_id=patient_id,
    )
    workspace = _sichuan_workspace_service()
    if result_view == "previous_valid":
        from ..services.custom_qc_workspace_service import (
            PreviousRecordResultAnchorChanged, PreviousRecordResultConflict,
        )
        try:
            previous = await run_in_threadpool(
                workspace.get_previous_valid_luxian_0609_record_result,
                institute_id=institute_id,
                patient_id=patient_id,
                visit_id=record_id,
                anchor_job_id=anchor_job_id or "",
                **({"require_donghua_proof": True} if needs_proof else {}),
            )
        except PreviousRecordResultAnchorChanged:
            raise HTTPException(status_code=409, detail="最近一次质控任务已更新，请刷新后查看") from None
        except PreviousRecordResultConflict as error:
            detail = (
                "历史质控任务的规则范围存在冲突，无法确认可查看的历史轮次"
                if str(error) == "record_result_scope_conflict"
                else "历史质控任务的创建时间和完成时间相同，无法确认可查看的历史轮次"
            )
            raise HTTPException(status_code=409, detail=detail) from None
        if str(previous.get("state") or "") != "ready":
            raise HTTPException(status_code=404, detail="暂无可查看的历史质控结果")
        return success_response(
            data=_project_saved_result_for_viewer(previous, current_user, single_record=True),
            message="获取单病历历史质控结果成功",
            trace_id=get_trace_id(request),
        )
    result = await run_in_threadpool(
        workspace.get_latest_luxian_0609_record_result,
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=record_id,
        **({"require_donghua_proof": True} if needs_proof else {}),
    )
    if str(result.get("state") or "") == "not_found":
        raise HTTPException(status_code=404, detail="该病历暂无已保存质控结果或无访问权限")
    return success_response(
        data=_project_saved_result_for_viewer(result, current_user, single_record=True),
        message="获取单病历最新质控结果成功",
        trace_id=get_trace_id(request),
    )


@router.post("/workspace/records/{record_id}/latest-result/remediation-draft")
async def create_latest_workspace_record_remediation_draft(
    request: Request,
    record_id: str,
    body: Dict[str, Any] = Body(...),
    institute_id: str = Query(..., min_length=1, description="机构标识"),
    patient_id: str = Query(..., min_length=1, description="患者标识"),
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "sync_admin", "super_admin")
    ),
):
    """按需生成单条规则的整改草稿。

    只读取该病历已保存的最新结果，草稿不落库，也不改写质控结论与权威建议。
    """

    rule_id = str((body or {}).get("rule_id") or "").strip().upper()
    if not rule_id:
        raise HTTPException(status_code=400, detail="缺少规则编号")

    from ..services.saved_result_access import require_saved_result_institute
    await run_in_threadpool(
        require_saved_result_institute,
        _current_user_id(current_user),
        institute_id,
        visit_id=record_id,
        patient_id=patient_id,
    )
    workspace = _sichuan_workspace_service()
    result = await run_in_threadpool(
        workspace.get_latest_luxian_0609_record_result,
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=record_id,
    )
    if str(result.get("state") or "") == "not_found":
        raise HTTPException(status_code=404, detail="该病历暂无已保存质控结果或无访问权限")

    item = next(
        (
            candidate
            for candidate in list(result.get("items") or [])
            if str(candidate.get("rule_id") or "").strip().upper() == rule_id
        ),
        None,
    )
    if item is None:
        raise HTTPException(status_code=404, detail="该病历最新结果中没有这条质控点")

    draft = await generate_remediation_draft(
        item=item,
        identity_values=tuple(str(value) for value in (
            institute_id, patient_id, record_id, result.get("patient_name"), item.get("patient_name"),
        ) if value),
    )
    return success_response(
        data=draft,
        message="整改草稿生成完成" if draft.get("available") else "该结果暂不提供整改草稿",
        trace_id=get_trace_id(request),
    )


_REMEDIATION_COPY_MANAGE_ROLES = frozenset(
    {"admin", "super_admin", "sync_admin", "qc_manager"}
)
_REMEDIATION_COPY_VIEW_ROLES = (
    "admin",
    "qc_manager",
    "sync_admin",
    "super_admin",
    "dept_qc",
    "dept_director",
    "doctor",
)


class Luxian0609RemediationCopySettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    expected_revision: Optional[int] = Field(default=None, ge=0, strict=True)


class Luxian0609RemediationCopyRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    rule_id: str = Field(..., min_length=1, max_length=64)
    institute_id: Optional[str] = Field(default=None, max_length=128)
    patient_id: Optional[str] = Field(default=None, max_length=128)
    visit_id: Optional[str] = Field(default=None, max_length=128)
    job_id: Optional[str] = Field(default=None, max_length=128)
    record_ref: Optional[str] = Field(default=None, max_length=128)
    result_view: str = Field(default="latest", max_length=32)
    anchor_job_id: Optional[str] = Field(default=None, max_length=128)


def _is_remediation_copy_demo_restricted(current_user: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(current_user, dict):
        return False
    from ..storage.memory import DEFAULT_DEMO_USER_EMAILS

    email = str(current_user.get("email") or "").strip().lower()
    is_demo = (current_user.get("is_demo_account") is True) or (email in DEFAULT_DEMO_USER_EMAILS)
    if not is_demo:
        return False
    return not bool(_extract_user_roles(current_user).intersection({"sync_admin", "super_admin"}))


def _can_manage_remediation_copy_settings(current_user: Dict[str, Any]) -> bool:
    """仅持久管理角色且非受限演示账号可管理一键复制开关。"""
    if _is_remediation_copy_demo_restricted(current_user):
        return False
    req_roles = _extract_user_roles(current_user)
    if not req_roles.intersection(_REMEDIATION_COPY_MANAGE_ROLES):
        return False
    actor_id = _current_user_id(current_user)
    if not actor_id:
        return False
    from ..database.connection import SessionLocal
    from ..services.defect_rectification_service import RectificationError, _person

    if SessionLocal is None:
        return False
    try:
        with SessionLocal() as session:
            actor = _person(session, actor_id)
        persistent_roles = {str(r).strip().lower() for r in (actor.get("roles") or []) if str(r).strip()}
        return bool(persistent_roles.intersection(_REMEDIATION_COPY_MANAGE_ROLES))
    except RectificationError:
        return False
    except Exception:
        return False


def _remediation_copy_settings_view(current_user: Dict[str, Any]) -> Dict[str, Any]:
    control, source = load_remediation_copy_control()
    return {
        "enabled": bool(control.enabled),
        "source": source,
        "revision": int(control.revision),
        "updated_at": control.updated_at,
        "updated_by": control.updated_by,
        "can_manage": _can_manage_remediation_copy_settings(current_user),
    }


def _authorize_remediation_copy_case_access(
    *,
    request: Optional[Request],
    current_user: Dict[str, Any],
    institute_id: str,
    patient_id: str,
    visit_id: str,
) -> bool:
    """在读取任何结果或冻结材料前，严格按持久数据库账号角色校验机构/科室/医生病历权限。"""
    from ..database.connection import SessionLocal
    from ..services.defect_rectification_service import RectificationError, _person
    from ..services.doctor_case_scope import (
        DoctorCaseScope,
        get_case_access_scope,
        is_department_case_scope,
        resolve_doctor_case_scope,
        resolve_saved_result_department_scope,
    )
    from ..services.saved_result_access import result_view_needs_donghua_proof

    actor_id = _current_user_id(current_user)
    if not actor_id:
        raise HTTPException(status_code=403, detail="缺少可信账号身份")
    if SessionLocal is None:
        raise HTTPException(status_code=503, detail="账号机构权限来源暂不可用")
    try:
        with SessionLocal() as session:
            actor = _person(session, actor_id)
    except RectificationError:
        raise HTTPException(status_code=403, detail="账号或机构权限无效") from None
    except Exception:
        raise HTTPException(status_code=503, detail="账号机构权限来源暂不可用") from None

    # 仅信任持久账号表中的角色，绝不信任请求上下文/令牌中可能过期的角色声明来跳过科室或医生隔离。
    persistent_roles = {
        str(role).strip().lower()
        for role in (actor.get("roles") or [])
        if str(role).strip()
    }
    has_management = bool(persistent_roles.intersection(_REMEDIATION_COPY_MANAGE_ROLES))
    has_dept_readonly = bool(persistent_roles.intersection({"dept_qc", "dept_director"}))
    has_doctor = "doctor" in persistent_roles

    case_scope = get_case_access_scope(request) if request is not None else None
    if not has_management:
        if has_dept_readonly:
            if not is_department_case_scope(case_scope):
                case_scope = resolve_saved_result_department_scope(actor_id)
            if case_scope is None:
                raise HTTPException(status_code=403, detail="科室账号缺少可信科室范围")
            case_scope.require_case(institute_id, patient_id, visit_id)
            return result_view_needs_donghua_proof(
                actor_id,
                institute_id,
                visit_id=visit_id,
                patient_id=patient_id,
            )
        if has_doctor:
            if not isinstance(case_scope, DoctorCaseScope):
                case_scope = resolve_doctor_case_scope(actor_id)
            if case_scope is None:
                raise HTTPException(status_code=403, detail="医生账号缺少可信病历访问范围")
            case_scope.require_case(institute_id, patient_id, visit_id)
            return False
        raise HTTPException(status_code=403, detail="无权读取质控结果")

    if is_department_case_scope(case_scope):
        case_scope.require_case(institute_id, patient_id, visit_id)
    return result_view_needs_donghua_proof(
        actor_id,
        institute_id,
        visit_id=visit_id,
        patient_id=patient_id,
    )


def _expected_record_refs_for_coordinates(
    institute_id: str,
    patient_id: str,
    visit_id: str,
) -> set[str]:
    from ..services.custom_qc_workspace_service import _customer_record_ref
    from ..services.qc_workspace.canonical_result_store import keyed_ref

    inst = str(institute_id or "").strip()
    pat = str(patient_id or "").strip()
    vis = str(visit_id or "").strip()
    if not (inst and pat and vis):
        return set()
    projection_key = customer_safe_projection_key()
    case_key = CaseRef(institute_id=inst, patient_id=pat, visit_id=vis).as_key()
    return {
        keyed_ref("rec", case_key, hmac_key=projection_key),
        _customer_record_ref(
            {"institute_id": inst, "patient_id": pat, "visit_id": vis},
            hmac_key=projection_key,
        ),
        _customer_record_ref(
            {"institute_id": inst, "patient_id": pat, "visit_id": vis, "record_id": vis},
            hmac_key=projection_key,
        ),
    }


_REMEDIATION_COPY_JOB_CACHE_MAX_SIZE = 8
_REMEDIATION_COPY_JOB_CACHE_TTL_SECONDS = 120.0
_REMEDIATION_COPY_TERMINAL_JOB_STATUSES = frozenset(
    {"completed", "failed", "partial", "cancelled"}
)
_REMEDIATION_COPY_JOB_CACHE_LOCK = threading.Lock()
_REMEDIATION_COPY_JOB_CACHE: OrderedDict[
    tuple[Any, ...], tuple[float, Dict[str, Any]]
] = OrderedDict()
_REMEDIATION_COPY_JOB_STRIPE_LOCKS = tuple(threading.Lock() for _ in range(32))


def clear_remediation_copy_job_cache() -> None:
    """清空修改建议与一键复制的已授权终态任务短时只读缓存。"""
    with _REMEDIATION_COPY_JOB_CACHE_LOCK:
        _REMEDIATION_COPY_JOB_CACHE.clear()


def _build_remediation_job_index(
    *,
    workspace: CustomQCWorkspaceService,
    job: Dict[str, Any],
) -> Dict[str, Any]:
    """为单次已授权批任务构建按规则编号与病历引用的 O(1) 只读索引。"""
    from ..services.custom_qc_workspace_service import _customer_record_ref
    from ..services.qc_workspace.batch_record_identity import _job_case_refs
    from ..services.qc_workspace.canonical_result_store import keyed_ref

    items_by_rule: Dict[str, list[Dict[str, Any]]] = {}
    for source in (job, *(list(job.get("child_jobs") or job.get("children") or []))):
        if not isinstance(source, dict):
            continue
        for entry in list(source.get("items") or []):
            if not isinstance(entry, dict):
                continue
            item_rule = str(
                entry.get("rule_id") or entry.get("rule_code") or entry.get("qc_point_id") or ""
            ).strip().upper()
            if item_rule:
                items_by_rule.setdefault(item_rule, []).append(entry)
        summary = source.get("summary") if isinstance(source.get("summary"), dict) else {}
        for rr in list(summary.get("rule_results") or source.get("rule_results") or []):
            if not isinstance(rr, dict):
                continue
            for entry in list(rr.get("items") or []):
                if not isinstance(entry, dict):
                    continue
                item_rule = str(
                    entry.get("rule_id") or entry.get("rule_code") or entry.get("qc_point_id") or ""
                ).strip().upper()
                if item_rule:
                    items_by_rule.setdefault(item_rule, []).append(entry)

    projection_key = customer_safe_projection_key()
    candidates: list[Dict[str, Any]] = []
    try:
        case_refs = workspace.list_record_result_case_refs(job_id=str(job.get("id") or ""))
    except Exception:
        case_refs = []
    for ref in list(case_refs or ()) or _job_case_refs(job):
        ref_dict = ref.as_dict() if hasattr(ref, "as_dict") else (dict(ref) if isinstance(ref, dict) else {})
        if ref_dict:
            candidates.append(ref_dict)
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    for raw_ref in list(filters.get("record_refs") or []):
        if isinstance(raw_ref, dict):
            candidates.append(dict(raw_ref))

    ref_to_coords: Dict[str, tuple[str, str, str]] = {}
    for ref_dict in candidates:
        inst = str(ref_dict.get("institute_id") or "").strip()
        pat = str(ref_dict.get("patient_id") or "").strip()
        vis = str(ref_dict.get("visit_id") or ref_dict.get("record_id") or "").strip()
        if not (inst and pat and vis):
            continue
        coords = (inst, pat, vis)
        case_key = CaseRef(institute_id=inst, patient_id=pat, visit_id=vis).as_key()
        for candidate_ref in (
            keyed_ref("rec", case_key, hmac_key=projection_key),
            _customer_record_ref(ref_dict, hmac_key=projection_key),
            _customer_record_ref(
                {"institute_id": inst, "patient_id": pat, "visit_id": vis, "record_id": vis},
                hmac_key=projection_key,
            ),
        ):
            if candidate_ref and candidate_ref not in ref_to_coords:
                ref_to_coords[candidate_ref] = coords

    return {
        "job": job,
        "items_by_rule": items_by_rule,
        "ref_to_coords": ref_to_coords,
    }


def _load_authorized_remediation_job_bundle(
    *,
    workspace: CustomQCWorkspaceService,
    job_id: str,
    current_user: Dict[str, Any],
    not_found_detail: str,
) -> Dict[str, Any]:
    """按当前用户权限加载并水化批量/历史任务；仅对不可变终态任务做有界短时只读缓存与单飞去重。"""
    owner_filter = _batch_job_owner_filter(current_user)
    ws_identity = 0 if type(workspace) is CustomQCWorkspaceService else id(workspace)
    owner_scope_key = (
        ("all", "")
        if owner_filter is None
        else ("owner", str(owner_filter), _current_user_id(current_user) or "")
    )
    cache_key = (type(workspace), ws_identity, str(job_id), owner_scope_key)
    now = time.monotonic()
    with _REMEDIATION_COPY_JOB_CACHE_LOCK:
        cached = _REMEDIATION_COPY_JOB_CACHE.get(cache_key)
        if cached is not None:
            expires_at, bundle = cached
            if now < expires_at:
                _REMEDIATION_COPY_JOB_CACHE.move_to_end(cache_key)
                return bundle
            _REMEDIATION_COPY_JOB_CACHE.pop(cache_key, None)

    stripe_lock = _REMEDIATION_COPY_JOB_STRIPE_LOCKS[
        hash(cache_key) % len(_REMEDIATION_COPY_JOB_STRIPE_LOCKS)
    ]
    with stripe_lock:
        now = time.monotonic()
        with _REMEDIATION_COPY_JOB_CACHE_LOCK:
            cached = _REMEDIATION_COPY_JOB_CACHE.get(cache_key)
            if cached is not None:
                expires_at, bundle = cached
                if now < expires_at:
                    _REMEDIATION_COPY_JOB_CACHE.move_to_end(cache_key)
                    return bundle
                _REMEDIATION_COPY_JOB_CACHE.pop(cache_key, None)

        job = workspace.get_batch_job(job_id=job_id, created_by=owner_filter)
        if not job:
            job = _resolve_shared_sample_pool_latest_job(
                workspace=workspace,
                job_id=job_id,
                current_user=current_user,
            )
        if not _is_workspace_batch_job(job):
            raise HTTPException(status_code=404, detail=not_found_detail)
        filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
        if str(filters.get("rule_set_key") or "").strip() == LUXIAN_0609_RULE_SET_KEY:
            job = _hydrate_luxian_canonical_batch_job_or_409(
                workspace=workspace,
                job=job,
            )
        bundle = _build_remediation_job_index(workspace=workspace, job=job)
        job_status = str(job.get("status") or "").strip().lower()
        if job_status in _REMEDIATION_COPY_TERMINAL_JOB_STATUSES:
            with _REMEDIATION_COPY_JOB_CACHE_LOCK:
                _REMEDIATION_COPY_JOB_CACHE[cache_key] = (
                    time.monotonic() + _REMEDIATION_COPY_JOB_CACHE_TTL_SECONDS,
                    bundle,
                )
                _REMEDIATION_COPY_JOB_CACHE.move_to_end(cache_key)
                while len(_REMEDIATION_COPY_JOB_CACHE) > _REMEDIATION_COPY_JOB_CACHE_MAX_SIZE:
                    _REMEDIATION_COPY_JOB_CACHE.popitem(last=False)
        return bundle


def _match_record_coordinates_in_job(
    *,
    workspace: CustomQCWorkspaceService,
    job: Dict[str, Any],
    record_ref: str,
    ref_to_coords: Optional[Dict[str, tuple[str, str, str]]] = None,
) -> Optional[tuple[str, str, str]]:
    """从任务保存的 record_refs 中按安全 record_ref 服务端反解三坐标（绝不回显给前端）。"""
    target_ref = str(record_ref or "").strip()
    if not target_ref:
        return None
    if ref_to_coords is not None:
        return ref_to_coords.get(target_ref)
    from ..services.custom_qc_workspace_service import _customer_record_ref
    from ..services.qc_workspace.batch_record_identity import _job_case_refs
    from ..services.qc_workspace.canonical_result_store import keyed_ref

    projection_key = customer_safe_projection_key()
    candidates: list[Dict[str, Any]] = []
    try:
        case_refs = workspace.list_record_result_case_refs(job_id=str(job.get("id") or ""))
    except Exception:
        case_refs = []
    for ref in list(case_refs or ()) or _job_case_refs(job):
        ref_dict = ref.as_dict() if hasattr(ref, "as_dict") else (dict(ref) if isinstance(ref, dict) else {})
        if ref_dict:
            candidates.append(ref_dict)
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    for raw_ref in list(filters.get("record_refs") or []):
        if isinstance(raw_ref, dict):
            candidates.append(dict(raw_ref))

    for ref_dict in candidates:
        inst = str(ref_dict.get("institute_id") or "").strip()
        pat = str(ref_dict.get("patient_id") or "").strip()
        vis = str(ref_dict.get("visit_id") or ref_dict.get("record_id") or "").strip()
        if not (inst and pat and vis):
            continue
        case_key = CaseRef(institute_id=inst, patient_id=pat, visit_id=vis).as_key()
        if keyed_ref("rec", case_key, hmac_key=projection_key) == target_ref:
            return inst, pat, vis
        if _customer_record_ref(ref_dict, hmac_key=projection_key) == target_ref:
            return inst, pat, vis
        if _customer_record_ref(
            {"institute_id": inst, "patient_id": pat, "visit_id": vis, "record_id": vis},
            hmac_key=projection_key,
        ) == target_ref:
            return inst, pat, vis
    return None


def _extract_job_rule_item(
    *,
    job: Dict[str, Any],
    rule_id: str,
    record_ref: str = "",
    institute_id: str = "",
    patient_id: str = "",
    visit_id: str = "",
    verified_record_refs: Optional[set[str]] = None,
    items_by_rule: Optional[Dict[str, list[Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    """从已授权批量/历史任务中提取匹配规则编号与已核验病例的结果项，防止跨患者混配。"""
    normalized_rule = str(rule_id or "").strip().upper()
    target_ref = str(record_ref or "").strip()
    target_inst = str(institute_id or "").strip()
    target_pat = str(patient_id or "").strip()
    target_visit = str(visit_id or "").strip()

    allowed_refs = set(verified_record_refs or ())
    if target_ref:
        allowed_refs.add(target_ref)
    if target_inst and target_pat and target_visit:
        allowed_refs.update(
            _expected_record_refs_for_coordinates(target_inst, target_pat, target_visit)
        )

    if items_by_rule is not None:
        raw_items = list(items_by_rule.get(normalized_rule) or ())
    else:
        raw_items = []
        for source in (job, *(list(job.get("child_jobs") or job.get("children") or []))):
            if not isinstance(source, dict):
                continue
            for entry in list(source.get("items") or []):
                if isinstance(entry, dict):
                    raw_items.append(entry)
            summary = source.get("summary") if isinstance(source.get("summary"), dict) else {}
            for rr in list(summary.get("rule_results") or source.get("rule_results") or []):
                if isinstance(rr, dict):
                    for entry in list(rr.get("items") or []):
                        if isinstance(entry, dict):
                            raw_items.append(entry)

    for entry in raw_items:
        item_rule = str(
            entry.get("rule_id") or entry.get("rule_code") or entry.get("qc_point_id") or ""
        ).strip().upper()
        if item_rule != normalized_rule:
            continue
        entry_inst = str(entry.get("institute_id") or "").strip()
        entry_pat = str(entry.get("patient_id") or "").strip()
        entry_visit = str(entry.get("visit_id") or entry.get("record_id") or "").strip()
        entry_ref = str(entry.get("record_ref") or "").strip()

        # 若条目携带任意三坐标字段，必须与目标三坐标完全一致
        if target_inst and entry_inst and entry_inst != target_inst:
            continue
        if target_pat and entry_pat and entry_pat != target_pat:
            continue
        if target_visit and entry_visit and entry_visit != target_visit:
            continue
        if allowed_refs and entry_ref and entry_ref not in allowed_refs:
            continue

        if allowed_refs and entry_ref and entry_ref in allowed_refs:
            return entry
        if target_inst and target_pat and target_visit and entry_inst and entry_pat and entry_visit:
            if (entry_inst, entry_pat, entry_visit) == (target_inst, target_pat, target_visit):
                return entry
        if not entry_ref and not entry_inst and not entry_pat and target_visit and entry_visit == target_visit:
            return entry
    return None


@router.get("/workspace/remediation-copy/settings")
async def get_luxian_0609_remediation_copy_settings(
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """读取 LX0609 修改建议与一键复制全局功能开关状态。"""
    try:
        data = await run_in_threadpool(_remediation_copy_settings_view, current_user)
    except RemediationCopyControlError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    return success_response(
        data=data,
        message="获取质控结果修改建议与一键复制开关状态成功",
        trace_id=get_trace_id(request),
    )


@router.put("/workspace/remediation-copy/settings")
async def update_luxian_0609_remediation_copy_settings(
    request: Request,
    payload: Luxian0609RemediationCopySettingsUpdateRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "super_admin", "sync_admin", "qc_manager")
    ),
):
    """更新 LX0609 修改建议与一键复制全局功能开关（仅管理角色，不影响任何质控判定或任务）。"""
    can_manage = await run_in_threadpool(_can_manage_remediation_copy_settings, current_user)
    if not can_manage:
        raise HTTPException(status_code=403, detail="无权修改质控结果修改建议与一键复制开关")
    actor_id = _current_user_id(current_user) or "system-admin"
    try:
        updated = await run_in_threadpool(
            save_remediation_copy_control,
            enabled=payload.enabled,
            actor=actor_id,
            expected_revision=payload.expected_revision,
        )
    except RemediationCopyControlConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except RemediationCopyControlError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    if not updated.enabled:
        clear_remediation_copy_job_cache()
        from ..services.luxian_0609.remediation_copy_materials import (
            clear_frozen_material_cache,
        )

        clear_frozen_material_cache()
    audit_event(
        request,
        action="lx0609_remediation_copy.update",
        resource="lx0609-remediation-copy",
        outcome="success",
        details={"enabled": bool(updated.enabled), "revision": int(updated.revision)},
        current_user=current_user,
    )
    return success_response(
        data={
            "enabled": bool(updated.enabled),
            "source": "file",
            "revision": int(updated.revision),
            "updated_at": updated.updated_at,
            "updated_by": updated.updated_by,
            "can_manage": True,
        },
        message="质控结果修改建议与一键复制开关已更新",
        trace_id=get_trace_id(request),
    )


@router.post("/workspace/remediation-copy")
async def get_luxian_0609_remediation_copy(
    request: Request,
    payload: Luxian0609RemediationCopyRequest,
    current_user: Dict[str, Any] = Depends(require_roles(*_REMEDIATION_COPY_VIEW_ROLES)),
):
    """按需构建单条 LX0609 规则的只读修改建议与条件式一键复制载荷。

    严格只读：不写库、不改写质控判定、不调用 LLM；查看历史结果时仅读取绑定到原 job_id 的冻结材料快照。
    """
    rule_id = str(payload.rule_id or "").strip().upper()
    if not rule_id:
        raise HTTPException(status_code=400, detail="缺少规则编号")

    # 1. 全局开关关闭时立即短路，不读取临床材料或保存结果
    try:
        feature_enabled = await run_in_threadpool(is_remediation_copy_enabled)
    except RemediationCopyControlError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    if not feature_enabled:
        return success_response(
            data=build_disabled_remediation_copy_payload(rule_id),
            message="质控结果修改建议与一键复制功能当前已关闭",
            trace_id=get_trace_id(request),
        )

    result_view = str(payload.result_view or "latest").strip().lower()
    if result_view not in {"latest", "previous_valid", "job"}:
        raise HTTPException(status_code=422, detail="结果视图参数无效")

    institute_id = str(payload.institute_id or "").strip()
    patient_id = str(payload.patient_id or "").strip()
    visit_id = str(payload.visit_id or "").strip()
    requested_job_id = str(payload.job_id or "").strip()
    record_ref = str(payload.record_ref or "").strip()
    anchor_job_id = str(payload.anchor_job_id or "").strip()

    has_coords = bool(institute_id and patient_id and visit_id)
    workspace = _sichuan_workspace_service()
    item: Optional[Dict[str, Any]] = None
    effective_job_id = requested_job_id
    needs_proof = False

    if has_coords:
        # 2A. 传三坐标模式：先校验当前用户病例权限，再读取结果
        needs_proof = await run_in_threadpool(
            _authorize_remediation_copy_case_access,
            request=request,
            current_user=current_user,
            institute_id=institute_id,
            patient_id=patient_id,
            visit_id=visit_id,
        )
        if result_view == "job" and requested_job_id:
            bundle = await run_in_threadpool(
                _load_authorized_remediation_job_bundle,
                workspace=workspace,
                job_id=requested_job_id,
                current_user=current_user,
                not_found_detail="历史质控任务不存在或无访问权限",
            )
            job = bundle["job"]
            verified_refs = _expected_record_refs_for_coordinates(
                institute_id, patient_id, visit_id
            )
            if record_ref:
                resolved_from_ref = _match_record_coordinates_in_job(
                    workspace=workspace,
                    job=job,
                    record_ref=record_ref,
                    ref_to_coords=bundle["ref_to_coords"],
                )
                if resolved_from_ref is not None:
                    if resolved_from_ref != (institute_id, patient_id, visit_id):
                        raise HTTPException(status_code=400, detail="病历引用与三坐标不符")
                    verified_refs.add(record_ref)
                elif record_ref not in verified_refs:
                    raise HTTPException(status_code=400, detail="病历引用与三坐标不符")
            item = _extract_job_rule_item(
                job=job,
                rule_id=rule_id,
                record_ref=record_ref,
                institute_id=institute_id,
                patient_id=patient_id,
                visit_id=visit_id,
                verified_record_refs=verified_refs,
                items_by_rule=bundle["items_by_rule"],
            )
            effective_job_id = str(job.get("id") or requested_job_id)
        elif result_view == "previous_valid":
            from ..services.custom_qc_workspace_service import (
                PreviousRecordResultAnchorChanged,
                PreviousRecordResultConflict,
            )

            try:
                previous = await run_in_threadpool(
                    workspace.get_previous_valid_luxian_0609_record_result,
                    institute_id=institute_id,
                    patient_id=patient_id,
                    visit_id=visit_id,
                    anchor_job_id=anchor_job_id,
                    **({"require_donghua_proof": True} if needs_proof else {}),
                )
            except PreviousRecordResultAnchorChanged:
                raise HTTPException(
                    status_code=409, detail="最近一次质控任务已更新，请刷新后查看"
                ) from None
            except PreviousRecordResultConflict as error:
                detail = (
                    "历史质控任务的规则范围存在冲突，无法确认可查看的历史轮次"
                    if str(error) == "record_result_scope_conflict"
                    else "历史质控任务的创建时间和完成时间相同，无法确认可查看的历史轮次"
                )
                raise HTTPException(status_code=409, detail=detail) from None
            if str(previous.get("state") or "") != "ready":
                raise HTTPException(status_code=404, detail="暂无可查看的历史质控结果")
            effective_job_id = str(
                previous.get("job_id") or previous.get("root_job_id") or requested_job_id
            ).strip()
            item = next(
                (
                    cand
                    for cand in list(previous.get("items") or [])
                    if isinstance(cand, dict)
                    and str(cand.get("rule_id") or "").strip().upper() == rule_id
                ),
                None,
            )
        else:
            latest = await run_in_threadpool(
                workspace.get_latest_luxian_0609_record_result,
                institute_id=institute_id,
                patient_id=patient_id,
                visit_id=visit_id,
                **({"require_donghua_proof": True} if needs_proof else {}),
            )
            if str(latest.get("state") or "") == "not_found":
                raise HTTPException(status_code=404, detail="该病历暂无已保存质控结果或无访问权限")
            effective_job_id = str(
                latest.get("job_id") or latest.get("root_job_id") or requested_job_id
            ).strip()
            item = next(
                (
                    cand
                    for cand in list(latest.get("items") or [])
                    if isinstance(cand, dict)
                    and str(cand.get("rule_id") or "").strip().upper() == rule_id
                ),
                None,
            )
    elif requested_job_id and record_ref:
        # 2B. job_id + record_ref 模式：先校验任务访问权，再服务端反解三坐标并校验病例权限
        bundle = await run_in_threadpool(
            _load_authorized_remediation_job_bundle,
            workspace=workspace,
            job_id=requested_job_id,
            current_user=current_user,
            not_found_detail="批量任务不存在或无权限",
        )
        job = bundle["job"]
        resolved = _match_record_coordinates_in_job(
            workspace=workspace,
            job=job,
            record_ref=record_ref,
            ref_to_coords=bundle["ref_to_coords"],
        )
        if resolved is None:
            raise HTTPException(status_code=404, detail="未在指定任务中定位到对应病历")
        institute_id, patient_id, visit_id = resolved
        needs_proof = await run_in_threadpool(
            _authorize_remediation_copy_case_access,
            request=request,
            current_user=current_user,
            institute_id=institute_id,
            patient_id=patient_id,
            visit_id=visit_id,
        )
        effective_job_id = str(job.get("id") or requested_job_id)
        item = _extract_job_rule_item(
            job=job,
            rule_id=rule_id,
            record_ref=record_ref,
            institute_id=institute_id,
            patient_id=patient_id,
            visit_id=visit_id,
            verified_record_refs={record_ref},
            items_by_rule=bundle["items_by_rule"],
        )
    else:
        raise HTTPException(
            status_code=422,
            detail="请提供完整病历坐标（institute_id/patient_id/visit_id）或 job_id 与 record_ref",
        )

    if item is None:
        raise HTTPException(status_code=404, detail="该病历质控结果中没有这条质控点")

    # 3. 仅在确定不合规且属于42条规则白名单时读取绑定到原 job_id 的冻结材料快照
    frozen_material = None
    material_source = "saved_result_only"
    item_status = str(
        item.get("status") or item.get("result_status") or item.get("display_status") or ""
    ).strip().lower()
    if (
        rule_id in REMEDIATION_COPY_RULE_IDS
        and item_status in {"non_compliant", "confirmed_defect", "ai_suggested_non_compliant"}
        and effective_job_id
    ):
        frozen_material, material_source = await run_in_threadpool(
            load_job_bound_frozen_material,
            job_id=effective_job_id,
            identity=(institute_id, patient_id, visit_id),
            needs_donghua_proof=needs_proof,
        )

    data = build_remediation_copy_payload(
        item=item,
        frozen_material=frozen_material,
        material_source=material_source,
        job_id=effective_job_id,
        can_read_underlying_material=True,
    )
    return success_response(
        data=data,
        message="获取质控结果修改建议成功",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/result-feedback-demo")
async def get_demo_result_feedback(
    request: Request,
    root_job_id: str = Query(..., min_length=1, max_length=64),
    record_ref: str = Query(..., min_length=1, max_length=96),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """读取演示账号在当前病历上的反馈，不读取或返回病历身份。"""

    _require_demo_feedback_reader(current_user)
    try:
        items = get_result_feedback_demo_store().list_for_record(
            root_job_id=root_job_id,
            record_ref=record_ref,
            created_by="admin-001",
        )
    except Exception as exc:
        _raise_demo_feedback_store_error(exc)
    return success_response(
        data={
            "root_job_id": root_job_id,
            "record_ref": record_ref,
            "items": items,
        },
        message="获取质控结果反馈成功",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/result-feedback-demo/all")
async def list_demo_result_feedbacks(
    request: Request,
    limit: int = Query(default=200, ge=1, le=500),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """汇总反馈及客户可识别的病历标签，不返回三坐标或病历正文。"""

    _require_demo_feedback_reader(current_user)
    try:
        stored_items = get_result_feedback_demo_store().list_all(
            created_by="admin-001",
            limit=limit,
        )
        items = _project_demo_feedback_record_context(stored_items)
    except Exception as exc:
        _raise_demo_feedback_store_error(exc)
    return success_response(
        data={"items": items, "total": len(items)},
        message="获取质控反馈记录成功",
        trace_id=get_trace_id(request),
    )


@router.put("/workspace/result-feedback-demo/{rule_id}")
async def save_demo_result_feedback(
    request: Request,
    rule_id: str,
    body: Dict[str, Any] = Body(...),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """管理固定演示反馈集合，不改变Canonical或集合归属。"""

    _require_demo_feedback_account(current_user)
    payload = _parse_demo_feedback_payload(body)
    if payload.root_job_id and payload.root_job_id != str(payload.root_job_id).strip():
        raise HTTPException(status_code=400, detail="反馈参数不符合要求")
    try:
        result = get_result_feedback_demo_store().save(
            root_job_id=payload.root_job_id,
            record_ref=payload.record_ref,
            rule_id=rule_id,
            created_by="admin-001",
            payload=payload,
        )
    except Exception as exc:
        _raise_demo_feedback_store_error(exc)
    if "sync_admin" in _extract_user_roles(current_user):
        logger.info("超级管理员更新演示反馈集合", extra={
            "actor_id": _current_user_id(current_user), "feedback_owner": "admin-001",
        })
    return success_response(
        data=result,
        message="质控结果反馈已保存",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/records/{record_id}/latest-result/export")
async def export_latest_workspace_record_result_html(
    request: Request,
    record_id: str,
    institute_id: str = Query(..., min_length=1, description="机构标识"),
    patient_id: str = Query(..., min_length=1, description="患者标识"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """导出一份三坐标病历的最新 Canonical HTML 结果。"""

    if not _can_export_record_results(current_user):
        raise HTTPException(status_code=403, detail="当前账号无权导出质控结果")
    from ..services.saved_result_access import require_saved_result_institute
    await run_in_threadpool(
        require_saved_result_institute,
        _current_user_id(current_user),
        institute_id,
        visit_id=record_id,
        patient_id=patient_id,
    )
    workspace = _sichuan_workspace_service()
    result = workspace.get_latest_luxian_0609_record_result(
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=record_id,
    )
    result_state = str(result.get("state") or "")
    if result_state == "technical_error":
        raise HTTPException(status_code=409, detail="质控结果校验异常，请联系管理员复核")
    if result_state != "ready":
        raise HTTPException(status_code=404, detail="该病历暂无可导出的最终质控结果")
    records = workspace.collect_records(
        scope="all",
        department=None,
        doctor=None,
        date_field="admission",
        start_date=None,
        end_date=None,
        keyword=None,
        record_refs=[
            {
                "institute_id": institute_id,
                "patient_id": patient_id,
                "visit_id": record_id,
            }
        ],
    )
    record = next(
        (
            item
            for item in records
            if str(item.get("institute_id") or "").strip() == institute_id.strip()
            and str(item.get("patient_id") or "").strip() == patient_id.strip()
            and str(item.get("visit_id") or "").strip() == record_id.strip()
        ),
        {
            "institute_id": institute_id,
            "patient_id": patient_id,
            "visit_id": record_id,
        },
    )
    confirmed_only = _is_confirmed_issues_only_viewer(current_user)
    if confirmed_only:
        result = _project_saved_result_for_viewer(result, current_user, single_record=True)
    content = export_single_record_result_html(
        result=result,
        record=record,
        confirmed_only=confirmed_only,
    )
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    audit_event(
        request,
        action="qc.record_result.export_html",
        resource="/api/v1/qc/sichuan/workspace/records/{record_id}/latest-result/export",
        outcome="success",
        details={"record_count": 1, "result_rule_count": result.get("result_rule_count", 0)},
        current_user=current_user,
    )
    return Response(
        content=content,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename=qc_record_result_{timestamp}.html"
        },
    )


@router.post("/workspace/records/export")
async def export_filtered_workspace_record_results(
    request: Request,
    payload: Luxian0609RecordResultExportRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """按服务端完整筛选范围导出病历最新 Canonical 结果。"""

    if not _can_export_record_results(current_user):
        raise HTTPException(status_code=403, detail="当前账号无权导出质控结果")
    from ..services.saved_result_access import check_saved_result_institute, saved_result_institute_scope
    institute_scope = await run_in_threadpool(saved_result_institute_scope, _current_user_id(current_user))
    workspace = _sichuan_workspace_service()
    filters = {
        "scope": payload.scope,
        "department": str(payload.department or "").strip() or None,
        "doctor": str(payload.doctor or "").strip() or None,
        "date_field": payload.date_field,
        "start_date": str(payload.start_date or "").strip() or None,
        "end_date": str(payload.end_date or "").strip() or None,
        "keyword": str(payload.keyword or "").strip() or None,
    }
    requested_record_refs: tuple[CaseRef, ...] = ()
    if payload.record_refs is not None:
        try:
            requested_record_refs = case_refs_from_records(payload.record_refs)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="所选病历身份不完整，请重新勾选") from exc
        if len(requested_record_refs) != len(payload.record_refs):
            raise HTTPException(status_code=422, detail="所选病历存在重复，请重新勾选")
        if len(requested_record_refs) > 1000:
            raise HTTPException(status_code=422, detail="所选病历超过1000份，请缩小范围后导出")
        for case_ref in requested_record_refs:
            check_saved_result_institute(
                institute_scope,
                case_ref.institute_id,
                visit_id=case_ref.visit_id,
                patient_id=case_ref.patient_id,
            )

    if requested_record_refs:
        record_refs = [case_ref.as_dict() for case_ref in requested_record_refs]
        records = workspace.collect_records(
            scope=payload.scope,
            department=None,
            doctor=None,
            date_field=payload.date_field,
            start_date=None,
            end_date=None,
            keyword=None,
            record_refs=record_refs,
        )
        try:
            actual_record_refs = case_refs_from_records(records)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="所选病历无法完整读取，已停止导出") from exc
        if (
            len(actual_record_refs) != len(records)
            or set(actual_record_refs) != set(requested_record_refs)
        ):
            raise HTTPException(status_code=422, detail="所选病历范围已变化，请重新勾选后导出")
        export_filters = {**filters, "export_mode": "selected"}
    else:
        query_filters = {
            **filters,
            **({"institute_id": institute_scope} if institute_scope is not None else {}),
        }
        try:
            record_count = workspace.count_records(**query_filters)
        except TypeError:
            records = workspace.collect_records(**query_filters)
            record_count = len(records)
        else:
            if record_count > 1000:
                raise HTTPException(status_code=422, detail="当前筛选超过1000份病历，请缩小范围后导出")
            records = workspace.collect_records(**query_filters)
        if record_count > 1000 or len(records) > 1000:
            raise HTTPException(status_code=422, detail="当前筛选超过1000份病历，请缩小范围后导出")
        export_filters = query_filters

    identities: set[tuple[str, str, str]] = set()
    canonical_record_refs: List[Dict[str, str]] = []
    for record in records:
        # 批量入口同样先授权再读取结果，不能用导出绕过单份结果的机构保护。
        check_saved_result_institute(
            institute_scope,
            record.get("institute_id"),
            visit_id=record.get("visit_id"),
            patient_id=record.get("patient_id"),
        )
        identity = (
            str(record.get("institute_id") or "").strip(),
            str(record.get("patient_id") or "").strip(),
            str(record.get("visit_id") or "").strip(),
        )
        if not all(identity) or identity in identities:
            raise HTTPException(status_code=422, detail="当前筛选存在不完整或重复病历身份，已停止导出")
        identities.add(identity)
        canonical_record_refs.append(
            {
                "institute_id": identity[0],
                "patient_id": identity[1],
                "visit_id": identity[2],
            }
        )
    results = workspace.build_latest_luxian_0609_record_result_dtos(
        record_refs=canonical_record_refs,
    )
    confirmed_only = _is_confirmed_issues_only_viewer(current_user)
    if confirmed_only and isinstance(results, dict):
        results = {
            key: _project_saved_result_for_viewer(value, current_user, single_record=True)
            for key, value in results.items()
        }
    workbook = export_filtered_record_results_workbook(
        records=records,
        results=results,
        filters=export_filters,
        confirmed_only=confirmed_only,
    )
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    audit_event(
        request,
        action="qc.record_results.export_xlsx",
        resource="/api/v1/qc/sichuan/workspace/records/export",
        outcome="success",
        details={
            "record_count": len(records),
            "scope": payload.scope,
            "mode": "selected" if requested_record_refs else "filtered",
        },
        current_user=current_user,
    )
    return StreamingResponse(
        workbook,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=qc_record_results_{timestamp}.xlsx"
        },
    )


@router.get("/workspace/batch-jobs/{job_id}/record-identities")
async def get_workspace_batch_job_record_identities(
    request: Request,
    job_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """结果页病历身份回查（2026-10-23）：权限与任务详情一致，只返回住院号、科室、主治医生与入出院日期。"""
    from ..services.qc_workspace.batch_record_identity import (
        _job_case_refs,
        build_batch_job_record_identities,
    )
    from ..services.qc_workspace.canonical_result_store import keyed_ref

    workspace = _sichuan_workspace_service()
    owner_filter = _batch_job_owner_filter(current_user)
    job = await run_in_threadpool(
        workspace.get_batch_job,
        job_id=job_id,
        created_by=owner_filter,
    )
    if not job:
        job = await run_in_threadpool(
            _resolve_shared_sample_pool_latest_job,
            workspace=workspace,
            job_id=job_id,
            current_user=current_user,
        )
    if not _is_workspace_batch_job(job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")
    case_refs = await run_in_threadpool(
        workspace.list_record_result_case_refs, job_id=str(job.get("id") or job_id),
    )
    identities = await run_in_threadpool(
        build_batch_job_record_identities,
        job=job,
        collect_records=workspace.collect_records,
        case_refs=case_refs,
    )
    doctor_scope = (
        getattr(request.state, "doctor_case_scope", None)
        if request is not None
        else None
    )
    allowed_doctor_refs = (
        set(getattr(doctor_scope, "case_refs", ()) or ())
        if doctor_scope is not None
        and _is_confirmed_issues_only_viewer(current_user)
        and not _is_restricted_demo_account(current_user)
        else set()
    )
    resolved_refs = list(dict.fromkeys([*(case_refs or ()), *_job_case_refs(job)]))
    include_doctor_coords = bool(
        allowed_doctor_refs
        and resolved_refs
        and all(
            (ref.institute_id, ref.patient_id, ref.visit_id) in allowed_doctor_refs
            for ref in resolved_refs
        )
    )
    if _is_batch_job_super_admin(current_user) or include_doctor_coords:
        projection_key = customer_safe_projection_key()
        coords_by_record_ref = {
            keyed_ref("rec", ref.as_key(), hmac_key=projection_key): ref.as_dict()
            for ref in resolved_refs
        }
        identities = [
            {
                **item,
                **coords_by_record_ref.get(str(item.get("record_ref") or ""), {}),
            }
            for item in identities
        ]
    return success_response(
        data={"items": identities},
        message="获取病历标识成功",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/batch-jobs/{job_id}/records/{record_ref}/result")
async def get_workspace_batch_job_record_result(
    request: Request,
    job_id: str,
    record_ref: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """按指定历史批量任务与安全病例引用读取本轮单病历已保存结果，绝不静默回退其他轮次。"""
    from ..services.qc_workspace.batch_record_identity import (
        MAX_IDENTITY_RECORDS,
        _job_case_refs,
    )
    from ..services.qc_workspace.canonical_result_store import keyed_ref

    normalized_record_ref = str(record_ref or "").strip()
    if not normalized_record_ref:
        raise HTTPException(status_code=404, detail="该任务中不存在指定病历")

    workspace = _sichuan_workspace_service()
    owner_filter = _batch_job_owner_filter(current_user)
    job = await run_in_threadpool(
        workspace.get_batch_job,
        job_id=job_id,
        created_by=owner_filter,
    )
    if not job:
        job = await run_in_threadpool(
            _resolve_shared_sample_pool_latest_job,
            workspace=workspace,
            job_id=job_id,
            current_user=current_user,
        )
    if not _is_workspace_batch_job(job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")

    resolved_job_id = str(job.get("id") or job_id)
    case_refs = await run_in_threadpool(
        workspace.list_record_result_case_refs,
        job_id=resolved_job_id,
    )
    merged_refs = list(dict.fromkeys([*(case_refs or ()), *_job_case_refs(job)]))[
        :MAX_IDENTITY_RECORDS
    ]
    projection_key = customer_safe_projection_key()
    matched_ref = next(
        (
            ref
            for ref in merged_refs
            if keyed_ref("rec", ref.as_key(), hmac_key=projection_key) == normalized_record_ref
        ),
        None,
    )
    if matched_ref is None:
        raise HTTPException(status_code=404, detail="该任务中不存在指定病历")

    try:
        result = await run_in_threadpool(
            workspace.get_batch_job_luxian_0609_record_result,
            job=job,
            ref=matched_ref,
            projection_key=projection_key,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="批量质控单病历结果不完整，无法安全展示",
        ) from exc

    if str(result.get("state") or "") == "not_found":
        raise HTTPException(status_code=404, detail="该病历在当前任务中暂无可查看的已保存结果")

    result = _project_saved_result_for_viewer(result, current_user, single_record=True)
    return success_response(
        data=result,
        message="获取当前任务的单病历质控结果成功",
        trace_id=get_trace_id(request),
    )


@router.post("/workspace/batch-jobs/{job_id}/review")
async def review_workspace_batch_job(
    request: Request,
    job_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    if _is_restricted_demo_account(current_user):
        raise HTTPException(status_code=403, detail="演示账号无权执行批量任务结果复核")
    if not _can_review_batch_job(current_user):
        raise HTTPException(status_code=403, detail="当前账号无权复核批量任务结果")
    institute_scope = await run_in_threadpool(
        _resolve_batch_job_institute_scope_sync, current_user
    )
    workspace = _sichuan_workspace_service()
    owner_filter = _batch_job_owner_filter(current_user)
    job = workspace.get_batch_job(job_id=job_id, created_by=owner_filter)
    if not _is_workspace_batch_job(job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")
    if not _job_belongs_to_institute_scope(job, institute_scope):
        raise HTTPException(status_code=403, detail="无权复核其他机构批量任务结果")
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    if str(filters.get("rule_set_key") or "").strip() == LUXIAN_0609_RULE_SET_KEY:
        job = _hydrate_luxian_canonical_batch_job_or_409(
            workspace=workspace,
            job=job,
        )
    try:
        review_report = review_luxian_0609_batch_job(job)
    except ValueError as exc:
        if str(exc) != LX0609_CUSTOMER_RESULT_CONTRACT_ERROR:
            raise
        raise HTTPException(
            status_code=409,
            detail="历史质控结果交付合同不完整，无法安全展示",
        ) from exc
    if review_report.get("scope") != LUXIAN_0609_RULE_SET_KEY:
        raise HTTPException(status_code=422, detail="当前复核 Loop 仅支持泸县0609质控任务")
    updated_job = workspace.update_batch_job_review_report(
        job_id=job_id,
        created_by=owner_filter,
        review_report=review_report,
    )
    if not _is_workspace_batch_job(updated_job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")
    updated_filters = (
        updated_job.get("filters")
        if isinstance(updated_job.get("filters"), dict)
        else {}
    )
    if (
        str(updated_filters.get("rule_set_key") or "").strip()
        == LUXIAN_0609_RULE_SET_KEY
    ):
        updated_job = _hydrate_luxian_canonical_batch_job_or_409(
            workspace=workspace,
            job=updated_job,
        )
    return success_response(
        data={
            "job": _workspace_batch_response_item(updated_job),
            "review_report": review_report,
        },
        message="泸县0609结果复核完成",
        trace_id=get_trace_id(request),
    )


@router.post("/workspace/batch-jobs/{job_id}/cancel")
async def cancel_workspace_batch_job(
    request: Request,
    job_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    workspace = _sichuan_workspace_service()
    owner_filter = _batch_job_owner_filter(current_user)
    job = workspace.cancel_batch_job(job_id=job_id, created_by=owner_filter)
    if not _is_workspace_batch_job(job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")
    return success_response(
        data=_project_saved_result_for_viewer(_workspace_batch_response_item(job), current_user),
        message="批量任务已取消",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/batch-jobs/{job_id}/debug")
async def get_workspace_batch_job_debug(
    request: Request,
    job_id: str,
    rule_job_id: Optional[str] = Query(None),
    item_limit: int = Query(30, ge=1, le=200),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    if _is_restricted_demo_account(current_user):
        raise HTTPException(status_code=403, detail="演示账号无权查看批量任务调试快照")
    if not _can_view_result_trace(current_user):
        raise HTTPException(status_code=403, detail="当前账号无权查看批量任务调试快照")
    institute_scope = await run_in_threadpool(
        _resolve_batch_job_institute_scope_sync, current_user
    )
    workspace = _sichuan_workspace_service()
    owner_filter = _batch_job_owner_filter(current_user)
    job = workspace.get_batch_job(job_id=job_id, created_by=owner_filter)
    if not _is_workspace_batch_job(job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")
    if not _job_belongs_to_institute_scope(job, institute_scope):
        raise HTTPException(status_code=403, detail="无权查看其他机构批量任务调试快照")
    return success_response(
        data=_build_debug_snapshot(job, rule_job_id=rule_job_id, item_limit=item_limit),
        message="获取批量任务调试快照成功",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/batch-jobs/{job_id}/trace")
async def get_workspace_batch_job_result_trace(
    request: Request,
    job_id: str,
    record_id: Optional[str] = Query(None),
    visit_id: Optional[str] = Query(None),
    record_ref: Optional[str] = Query(None),
    rule_id: Optional[str] = Query(None),
    item_index: Optional[int] = Query(None, ge=0),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    if _is_restricted_demo_account(current_user):
        raise HTTPException(status_code=403, detail="演示账号无权查看诊断追踪")
    if not _can_view_result_trace(current_user):
        raise HTTPException(status_code=403, detail="当前账号无权查看诊断追踪")
    institute_scope = await run_in_threadpool(
        _resolve_batch_job_institute_scope_sync, current_user
    )
    workspace = _sichuan_workspace_service()
    owner_filter = _batch_job_owner_filter(current_user)
    job = workspace.get_batch_job(job_id=job_id, created_by=owner_filter)
    if not _is_workspace_batch_job(job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")
    if not _job_belongs_to_institute_scope(job, institute_scope):
        raise HTTPException(status_code=403, detail="无权查看其他机构批量任务诊断追踪")
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    if str(filters.get("rule_set_key") or "").strip() == LUXIAN_0609_RULE_SET_KEY:
        job = await run_in_threadpool(
            _hydrate_luxian_canonical_batch_job_or_409,
            workspace=workspace,
            job=job,
        )
    trace_item = _find_result_trace_item(
        job,
        record_id=record_id,
        visit_id=visit_id,
        record_ref=record_ref,
        rule_id=rule_id,
        item_index=item_index,
    )
    if not trace_item:
        raise HTTPException(status_code=404, detail="未找到匹配的质控结果")
    return success_response(
        data=_build_result_trace_snapshot(job, trace_item),
        message="获取质控诊断追踪成功",
        trace_id=get_trace_id(request),
    )


@router.get("/workspace/batch-jobs/{job_id}/export")
async def export_workspace_batch_job(
    request: Request,
    job_id: str,
    format: str = Query("xlsx"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    if not _can_export_record_results(current_user):
        raise HTTPException(status_code=403, detail="当前账号无权导出质控结果")
    institute_scope = await run_in_threadpool(
        _resolve_batch_job_institute_scope_sync, current_user
    )
    workspace = _sichuan_workspace_service()
    owner_filter = _batch_job_owner_filter(current_user)
    job = workspace.get_batch_job(job_id=job_id, created_by=owner_filter)
    if not _is_workspace_batch_job(job):
        raise HTTPException(status_code=404, detail="批量任务不存在或无权限")
    if not _job_belongs_to_institute_scope(job, institute_scope):
        raise HTTPException(status_code=403, detail="无权导出其他机构批量质控结果")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    normalized_format = str(format or "").lower()
    if normalized_format == "html":
        try:
            content = workspace.export_batch_job_html(job=job)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        audit_event(
            request,
            action="qc.batch_result.export",
            resource="/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/export",
            outcome="success",
            details={
                "format": "html",
                "record_count": int(job.get("total_records") or 0),
            },
            current_user=current_user,
        )
        filename = f"sichuan_rules_{job_id}_{timestamp}.html"
        return Response(
            content=content,
            media_type="text/html",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    if normalized_format == "csv":
        try:
            content = workspace.export_batch_job_csv(job=job)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        filename = f"sichuan_rules_{job_id}_{timestamp}.csv"
        return StreamingResponse(
            iter([content.getvalue().encode("utf-8-sig")]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    try:
        workbook = workspace.export_batch_job_workbook(job=job)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    filename = f"sichuan_rules_{job_id}_{timestamp}.xlsx"
    return StreamingResponse(
        workbook,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.post("/results/save")
async def save_qc_result(
    request: Request,
    req: SaveQCResultRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    _reject_restricted_demo_account(current_user, "演示账号禁止保存质控结果")
    try:
        base_dir = _saved_qc_results_directory()
        base_dir.mkdir(parents=True, exist_ok=True)
        result_id = str(uuid.uuid4())
        filename = f"{result_id}.json"
        filepath = base_dir / filename

        payload = {
            "id": result_id,
            "mode": req.mode,
            "document_type": req.document_type,
            "document_id": req.document_id,
            "rule_ids": req.rule_ids,
            "medical_text": req.medical_text,  # 保存原始病历文本
            "medical_text_length": req.medical_text_length,
            "stats": req.stats,
            "performance": req.performance,
            "results": req.results,
            "payload": req.payload,
            "metadata": req.metadata,
            "model": req.model,  # 保存使用的模型名称
            "created_by": _current_user_id(current_user),
            "created_at": datetime.now(timezone.utc).isoformat()
        }

        with filepath.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        return success_response(
            # 保持既有字段形状，但不再泄露服务器文件系统绝对路径。
            data={"id": result_id, "path": f"/api/v1/qc/sichuan/results/{result_id}"},
            message="质控结果保存成功",
            trace_id=get_trace_id(request),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("保存质控结果失败")
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail="保存质控结果失败，请稍后重试")


@router.get("/results/history")
async def get_qc_history(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    document_type: Optional[str] = Query(None),
    mode: Optional[str] = Query(None),  # 新增：质控模式筛选 (optimized_batch/sequential_batch)
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    has_issues: Optional[bool] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """获取质控结果历史列表"""
    try:
        start_bound = (
            _parse_history_date_bound(start_date, field_name="start_date")
            if start_date
            else None
        )
        end_bound = (
            _parse_history_date_bound(end_date, field_name="end_date")
            if end_date
            else None
        )
        base_dir = _saved_qc_results_directory()
        if not base_dir.exists():
            return success_response(
                data={
                    "records": [],
                    "total": 0,
                    "page": page,
                    "page_size": page_size,
                },
                message="暂无历史记录",
                trace_id=get_trace_id(request),
            )

        # 读取所有JSON文件
        all_files = sorted(
            base_dir.glob("*.json"),
            key=_saved_qc_result_sort_mtime,
            reverse=True,
        )
        records = []

        for filepath in all_files:
            try:
                data = _read_saved_qc_result_file(filepath, base_dir)
                if not isinstance(data, dict) or not _can_read_saved_qc_result(data, current_user):
                    continue

                # 提取摘要信息
                stats = data.get("stats", {})
                stats = stats if isinstance(stats, dict) else {}
                metadata = data.get("metadata", {})
                metadata = metadata if isinstance(metadata, dict) else {}
                payload = _saved_qc_result_payload(data)
                evaluation_summary = payload.get("evaluation_summary", {})
                evaluation_summary = evaluation_summary if isinstance(evaluation_summary, dict) else {}

                # 应用筛选条件
                if document_type and data.get("document_type") != document_type:
                    continue

                if mode and data.get("mode") != mode:
                    continue

                created_at = data.get("created_at") or data.get("saved_at")
                if not _history_created_at_in_range(created_at, start_bound, end_bound):
                    continue

                # 优先从 evaluation_summary 获取合规率和问题数量，否则从 stats 获取
                compliance_rate = evaluation_summary.get("compliance_rate") or stats.get("compliance_rate", 0)
                issues_count = evaluation_summary.get("issues_found") or stats.get("issues", 0)

                if has_issues is not None:
                    if has_issues and issues_count == 0:
                        continue
                    if not has_issues and issues_count > 0:
                        continue

                # 优先从 evaluation_summary 获取 total_rules
                total_rules = evaluation_summary.get("total_rules") or stats.get("total", len(data.get("rule_ids", [])))

                # 获取模型名称（优先从 evaluation_summary，其次顶层 model，最后从 llm_info 中获取）
                model = _saved_qc_result_model(data)

                record = {
                    "id": data.get("id", filepath.stem),
                    "document_id": data.get("document_id"),
                    "document_type": data.get("document_type"),
                    "mode": data.get("mode"),
                    "model": model,
                    "prompt_mode": metadata.get("prompt_mode"),
                    "compliance_rate": compliance_rate,
                    "issues_count": issues_count,
                    "total_rules": total_rules,
                    "created_at": created_at,
                    "stats": stats,
                    "performance": data.get("performance"),
                    "metadata": metadata
                }
                records.append(record)
            except Exception as e:
                logger.warning(f"读取质控结果文件失败 {filepath}: {e}")
                continue

        # 分页
        total = len(records)
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        paginated_records = records[start_idx:end_idx]

        return success_response(
            data={
                "records": paginated_records,
                "total": total,
                "page": page,
                "page_size": page_size,
            },
            message="获取质控历史成功",
            trace_id=get_trace_id(request),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail=f"获取质控历史失败: {e}")


@router.get("/results/latest")
async def get_latest_qc_result(
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """获取最新一次质控结果"""
    try:
        base_dir = _saved_qc_results_directory()
        if not base_dir.exists():
            raise HTTPException(status_code=StatusCode.NOT_FOUND, detail="暂无质控结果")

        all_files = sorted(
            base_dir.glob("*.json"),
            key=_saved_qc_result_sort_mtime,
            reverse=True,
        )
        for filepath in all_files:
            try:
                data = _read_saved_qc_result_file(filepath, base_dir)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("读取质控结果文件失败 %s: %s", filepath, exc)
                continue
            if not isinstance(data, dict) or not _can_read_saved_qc_result(data, current_user):
                continue
            return success_response(
                data=data,
                message="获取最新质控结果成功",
                trace_id=get_trace_id(request),
            )
        raise HTTPException(status_code=StatusCode.NOT_FOUND, detail="暂无质控结果")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail=f"获取最新质控结果失败: {e}")


@router.get("/results/{result_id}")
async def get_qc_result_detail(
    request: Request,
    result_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """获取指定ID的质控结果详情"""
    try:
        normalized_result_id = _normalize_saved_qc_result_id(result_id)
        data = _load_saved_qc_result_by_id(normalized_result_id)
        if not data or not _can_read_saved_qc_result(data, current_user):
            raise HTTPException(status_code=StatusCode.NOT_FOUND, detail="质控结果不存在")
        model = _saved_qc_result_model(data)
        if model and not data.get("model"):
            data["model"] = model

        return success_response(
            data=data,
            message="获取质控结果详情成功",
            trace_id=get_trace_id(request),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail=f"获取质控结果详情失败: {e}")


@router.get("/stats")
async def stats(
    request: Request,
    current_user: Dict[str, Any] = Depends(require_roles("admin", "super_admin", "sync_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    try:
        st = qc_service.stats()
        s = get_settings()
        response = {
            "service_statistics": {
                "total_calls": st.get("total_calls", 0),
                "success_calls": st.get("success_calls", 0),
                "error_calls": st.get("error_calls", 0),
                "success_rate": st.get("success_rate", 0.0),
            },
            "performance_metrics": {
                "avg_api_time": st.get("avg_api_time", 0.0),
                "total_api_time": st.get("total_api_time", 0.0),
                "total_tokens": st.get("total_tokens", 0),
            },
            "real_time_status": {
                "service_health": "healthy",
                "model": s.LLM_MODEL,
                "last_updated": datetime.now(timezone.utc).isoformat(),
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "success",
        }
        return response
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=StatusCode.INTERNAL_SERVER_ERROR, detail=f"获取四川省质控统计失败: {e}")


@router.get("/rules")
async def rules(
    request: Request,
    document_type: Optional[str] = Query(default=None, description="单个文书类型（中文）"),
    document_types: Optional[str] = Query(default=None, description="逗号分隔的文书类型（中文）"),
    grouped: Optional[bool] = Query(default=False, description="是否按文书类型分组返回"),
    rule_set_key: Optional[str] = Query(default=None, description="规则集 key"),
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "qc_staff", "super_admin")
    ),
):
    del current_user
    """
    返回四川省质控规则。
    优先从 Supabase 的 `qc_rules` 表读取；如果未配置或查询失败，则回退到内置示例规则。
    """
    wanted_docs: set[str] = set()
    if document_type:
        wanted_docs.add(document_type.strip())
    if document_types:
        for t in document_types.split(","):
            t = t.strip()
            if t:
                wanted_docs.add(t)

    normalized_rule_set_key = str(rule_set_key or "").strip()
    if normalized_rule_set_key == LUXIAN_0609_RULE_SET_KEY:
        data = filter_luxian_0609_rules_by_documents(
            load_luxian_0609_rules(),
            wanted_docs=wanted_docs,
        )
        data = [
            rule
            for rule in data
            if str(rule.get("rule_id") or rule.get("rule_code") or "").strip().upper()
            not in LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS
        ]
        data = attach_luxian_0609_customer_policy(data)

        if grouped:
            by_type: dict[str, list[dict[str, Any]]] = {}
            for rule in data:
                docs = rule.get("applicable_document_labels") or rule.get("applicable_documents") or []
                if not docs:
                    docs = ["通用文书"]
                for doc_type_item in docs:
                    by_type.setdefault(str(doc_type_item), []).append(rule)
            return success_response(
                data={
                    "rules_by_document_type": by_type,
                    "document_types": list(sorted(by_type.keys())),
                    "total_rules": sum(len(items) for items in by_type.values()),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "status": "success",
                    "source": "luxian_0609_rules_v1",
                    "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                    "rule_set_name": LUXIAN_0609_RULE_SET_NAME,
                },
                message="获取规则成功",
                trace_id=get_trace_id(request),
            )

        complexity_distribution: dict[str, int] = {}
        defect_level_distribution: dict[str, int] = {}
        for rule in data:
            complexity = str(rule.get("complexity") or "未知")
            defect_level = str(rule.get("defect_level") or "未知")
            complexity_distribution[complexity] = complexity_distribution.get(complexity, 0) + 1
            defect_level_distribution[defect_level] = defect_level_distribution.get(defect_level, 0) + 1

        return success_response(
            data={
                "rules": data,
                "total_rules": len(data),
                "document_type_filter": list(wanted_docs) if wanted_docs else None,
                "rule_categories": list(sorted({rule.get("category", "泸县0609质控点") for rule in data})),
                "complexity_distribution": complexity_distribution,
                "defect_level_distribution": defect_level_distribution,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "success",
                "source": "luxian_0609_rules_v1",
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_name": LUXIAN_0609_RULE_SET_NAME,
            },
            message="获取规则成功",
            trace_id=get_trace_id(request),
        )

    # 临时：强制使用 JSON 文件中的 146 条规则，待规则稳定后再批量导入 Supabase
    supabase = None  # get_supabase()
    records: list[dict[str, Any]] | None = None

    if supabase is not None:
        try:
            # 取启用的规则，最多1000条
            async def _exec(q):
                try:
                    exec_async = getattr(q, "execute_async", None)
                    if callable(exec_async):
                        return await exec_async()
                except Exception:
                    pass
                return q.execute()

            resp = await _exec(supabase.table("qc_rules").select("*").eq("is_active", True).limit(1000))
            records = resp.data or []
        except Exception:
            records = None

    data: list[dict[str, Any]]
    source = "fallback"
    launch_tier_map = load_sc_intrinsic_launch_tier_map()

    def enrich_launch_tier(item: dict[str, Any]) -> dict[str, Any]:
        rule_id = str(item.get("rule_id") or item.get("rule_code") or "").strip()
        tier = resolve_sc_intrinsic_launch_tier(rule_id, launch_tier_map=launch_tier_map)
        tier_label_map = {
            "A": "默认启用",
            "B": "灰度",
            "C": "观察",
            "UNKNOWN": "未分层",
        }
        enriched = dict(item)
        enriched["launch_tier"] = tier
        enriched["launch_tier_label"] = tier_label_map.get(tier, "未分层")
        return enriched

    if records is not None and len(records) > 0:
        def normalize(rec: dict[str, Any]) -> dict[str, Any]:
            # 统一字段到前端所需格式
            # 业务主键优先使用规则库中的可读规则编号，避免回传数据库内部 id 影响后续接口
            # 优先级：rule_id(如 SC-001) > rule_code(如 SC-001/3.1.1) > id(内部主键兜底)
            rule_id = rec.get("rule_id") or rec.get("rule_code") or rec.get("id") or ""
            rule_code = rec.get("rule_code") or rec.get("rule_id") or rec.get("id") or ""
            name = rec.get("name") or rec.get("rule_name") or "未命名规则"
            description = rec.get("description") or rec.get("desc") or ""
            category = rec.get("category") or rec.get("rule_category") or "基础"
            # 复杂度/缺陷级别可能为英文，保持原样，前端已做兼容
            complexity = rec.get("complexity") or rec.get("rule_complexity") or "中复杂度"
            defect_level = rec.get("defect_level") or rec.get("severity") or "一般缺陷"
            score_deduction = rec.get("score_deduction") or rec.get("deduction_score") or 0
            # 文书类型来源优先级：top-level applicable_documents -> document_types -> check_logic.applicable_documents
            docs = (
                rec.get("applicable_documents")
                or rec.get("document_types")
                or (rec.get("check_logic") or {}).get("applicable_documents")
                or []
            )
            if isinstance(docs, str):
                # 简单拆分字符串形式
                docs = [d.strip() for d in docs.split(",") if d.strip()]
            return enrich_launch_tier({
                "rule_id": rule_id,
                "rule_code": rule_code,
                "name": name,
                "description": description,
                "category": category,
                "complexity": complexity,
                "defect_level": defect_level,
                "score_deduction": score_deduction,
                "applicable_documents": docs,
                "medical_domain": rec.get("medical_domain") or rec.get("domain") or "通用",
                "requires_rag": bool(rec.get("requires_rag") or rec.get("need_rag") or False),
                "requires_cot": bool(rec.get("requires_cot") or rec.get("need_cot") or False),
            })

        data = [normalize(r) for r in records]
        source = "supabase"
    elif records is None or len(records) == 0:
        # 回退到完整的146条四川规则（从JSON文件加载）
        import json
        from pathlib import Path

        rules_file = Path(__file__).parent.parent / "data" / "sichuan_rules_146.json"
        try:
            with open(rules_file, "r", encoding="utf-8") as f:
                full_rules = json.load(f)

            # 英文→中文 文书类型映射，保持与服务侧一致
            doc_type_mapping = {
                "admission_record": "入院记录",
                "progress_note": "病程记录",
                "course_record": "病程记录",
                "operation_record": "手术记录",
                "discharge_record": "出院记录",
                "discharge_summary": "出院记录",
                "consent_form": "知情同意书",
                "examination_report": "检查报告",
                "lab_report": "检查报告",
                "medical_order": "医嘱",
                "consultation_record": "病程记录",
                "case_discussion": "病程记录",
                "anesthesia_record": "手术记录",
                "transfusion_record": "病程记录",
                "informed_consent": "知情同意书",
            }

            # 转换格式
            data = []
            for rule in full_rules:
                docs = [doc_type_mapping.get(d, d) for d in (rule.get("applicable_documents", []) or [])]
                data.append(enrich_launch_tier({
                    "rule_id": rule.get("rule_id", ""),
                    "rule_code": rule.get("rule_code", rule.get("rule_id", "")),
                    "name": rule.get("name", ""),
                    "category": rule.get("category", ""),
                    "defect_level": rule.get("defect_level", "一般缺陷"),
                    "complexity": rule.get("complexity", "中复杂度"),
                    "applicable_documents": docs,
                    "score_deduction": rule.get("score_deduction", ""),
                    "medical_domain": "通用",
                    "requires_rag": False,
                    "requires_cot": False,
                    "description": rule.get("description", "")
                }))
            source = "json_file"
            logger.info("Loaded %s Sichuan rules from JSON file", len(data))
        except Exception as e:
            logger.warning("Failed to load Sichuan rules JSON file, fallback to minimal sample: %s", e)
            data = [
                enrich_launch_tier({"rule_id": "sc-001", "name": "入院记录完整性", "category": "基础", "defect_level": "major", "complexity": "medium", "applicable_documents": ["入院记录"], "score_deduction": 2, "medical_domain": "通用", "requires_rag": False, "requires_cot": False, "description": "检查入院记录结构是否完整"}),
            ]
    else:
        # Supabase 查询成功但无数据：返回空数组，不再回退
        data = []
        source = "supabase"

    # 可选过滤/分组
    def _match_doc(rule_docs: list[str], wanted: set[str]) -> bool:
        if not wanted:
            return True
        rd = {str(x).strip() for x in (rule_docs or [])}
        # 大小写/空白宽松匹配（中文一般直接等值）
        return bool(rd.intersection(wanted))

    filtered = [d for d in data if _match_doc(d.get("applicable_documents") or [], wanted_docs)]

    if grouped:
        by_type: dict[str, list[dict[str, Any]]] = {}
        for r in filtered:
            docs = r.get("applicable_documents") or []
            if not docs:
                docs = ["通用文书"]
            for dt in docs:
                by_type.setdefault(str(dt), []).append(r)
        return success_response(
            data={
                "rules_by_document_type": by_type,
                "document_types": list(sorted(by_type.keys())),
                "total_rules": sum(len(v) for v in by_type.values()),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "success",
                "source": source,
            },
            message="获取规则成功",
            trace_id=get_trace_id(request),
        )

    return success_response(
        data={
            "rules": filtered,
            "total_rules": len(filtered),
            "document_type_filter": list(wanted_docs) if wanted_docs else None,
            "rule_categories": list(sorted({d.get("category", "基础") for d in filtered})),
            "complexity_distribution": {},
            "defect_level_distribution": {},
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "success",
            "source": source,
        },
        message="获取规则成功",
        trace_id=get_trace_id(request),
    )


# ------------------------- Persistence Helpers -------------------------

def _is_uuid_like(s: str) -> bool:
    try:
        uuid.UUID(str(s))
        return True
    except Exception:
        return False


def _persist_evaluation_to_db(document_id: str, result: Dict[str, Any]) -> None:
    """Best-effort persistence into medical_documents and document_qc_results.
    - Skips silently if Supabase not configured or document_id not UUID.
    - Updates qc_* fields and inserts rule-level rows.
    """
    if not _is_uuid_like(document_id):
        return

    sb = get_supabase()
    if sb is None:
        return

    try:
        summary = (result.get("evaluation_summary") or result.get("overall_summary") or {})
        compliance_rate = float(summary.get("compliance_rate", 0.0))
        critical = int(summary.get("critical_violations", 0)) if "critical_violations" in summary else 0
        qc_status = (
            "passed" if compliance_rate >= 90 and critical == 0 else
            ("warning" if compliance_rate >= 60 else "failed")
        )

        # Update medical_documents
        sb.table("medical_documents").update({
            "qc_status": qc_status,
            "qc_score": round(compliance_rate, 2),
            "qc_last_analyzed": datetime.now(timezone.utc).isoformat(),
            "qc_analysis_version": "sichuan-1.0",
        }).eq("id", document_id).execute()

        # Insert rule-level results (if any)
        items: List[Dict[str, Any]] = result.get("evaluation_results") or []
        payloads: List[Dict[str, Any]] = []
        for it in items[:200]:
            passed = bool(it.get("is_compliant") is True)
            payloads.append({
                "document_id": document_id,
                "rule_id": it.get("rule_id") or "unknown",
                "result_status": "passed" if passed else "failed",
                "score": 0,
                "max_score": 100,
                "confidence_score": float(it.get("confidence", 0)) if it.get("confidence") is not None else None,
                "issue_category": None,
                "issue_description": it.get("findings") or "",
                "evidence_text": it.get("evidence") or "",
                "evidence_location": None,
                "suggestions": None,
                "ai_reasoning": None,
                "ai_model_used": None,
                "analysis_time_ms": None,
            })

        if payloads:
            # Bulk insert; ignore errors per-row by inserting one-by-one to keep simple
            for row in payloads:
                try:
                    sb.table("document_qc_results").insert(row).execute()
                except Exception:
                    continue
    except Exception:
        # Best-effort: never raise from persistence
        return


# ------------------------- Single Rule Testing -------------------------

class TestRuleRequest(BaseModel):
    rule_id: str
    medical_text: str


def _load_single_test_rule(qc_service: SichuanQCService, rule_id: str) -> tuple[Optional[Dict[str, Any]], bool]:
    normalized_rule_id = str(rule_id or "").strip().upper()
    if normalized_rule_id.startswith("LX0609-"):
        rule = get_luxian_0609_rule(normalized_rule_id)
        if rule:
            # 泸县0609是客户专项包装规则，单条测试应按客户质控点口径执行。
            # 这里不复用底层 SC/LX/CL 的单文书适用性门控，避免跨文书质控点被提前判为不适用。
            rule["applicable_documents"] = []
            rule["rule_code"] = rule.get("rule_code") or rule.get("rule_id")
            rule["defect_level"] = rule.get("defect_level") or "一般缺陷"
            rule["complexity"] = rule.get("complexity") or "中复杂度"
            return rule, True
    return qc_service.get_rule_by_id(rule_id), False


@router.post("/test-rule")
async def test_rule(
    request: Request,
    req: TestRuleRequest,
    qc_service: SichuanQCService = Depends(get_qc_service),
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "super_admin")
    ),
):
    """测试单条质控规则的有效性和正确性"""
    _reject_non_business_demo_exec(current_user, "演示账号禁止执行规则试跑")
    try:
        target_rule, is_luxian_wrapper = _load_single_test_rule(qc_service, req.rule_id)
        if target_rule is None:
            raise HTTPException(
                status_code=404, detail=f"未找到规则 ID: {req.rule_id}"
            )

        if is_luxian_wrapper:
            raise HTTPException(
                status_code=422,
                detail=(
                    "LX0609 规则必须通过客户样本验证或正式单规则入口执行；"
                    "纯文本测试无法提供所需的结构化事件和关联字段。"
                ),
            )

        engine_result = await qc_service.rule_engine.evaluate(
            rule=target_rule,
            medical_record={
                "id": req.rule_id,
                "content": req.medical_text,
                "document_type": "" if is_luxian_wrapper else target_rule.get("category") or "",
            }
        )

        # 统一的响应结构，确保前端字段兼容；非调试角色脱敏 llm_raw_output
        can_view_raw = _can_view_raw_llm_output(current_user)
        raw_metadata = engine_result.get("metadata", {}) or {}
        metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
        if not can_view_raw:
            metadata.pop("llm_raw_output", None)
        response_data = {
            "rule_id": engine_result.get("rule_id"),
            "rule_name": engine_result.get("rule_name"),
            "is_compliant": engine_result.get("is_compliant", True),
            "issues": engine_result.get("issues", []),
            "findings": engine_result.get("findings", ""),
            "evidence": engine_result.get("evidence", ""),
            "suggestion": engine_result.get("suggestion", ""),
            "confidence": engine_result.get("confidence", 0.7),
            "llm_raw_output": engine_result.get("llm_raw_output") if can_view_raw else None,
            "status": engine_result.get("status"),
            "applicability": engine_result.get("applicability"),
            "not_applicable": not engine_result.get("applicability", {}).get("is_applicable", True),
            "not_applicable_reason": engine_result.get("applicability", {}).get("reason"),
            "evidence_verified": engine_result.get("evidence_verified", True),
            "evidence_span": engine_result.get("evidence_span"),
            "token_usage": {"total_tokens": metadata.get("tokens_used", 0)},
            "metadata": metadata,
        }
        return success_response(
            data=response_data,
            message="规则测试完成",
            trace_id=get_trace_id(request)
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("规则测试失败 rule_id=%s", req.rule_id)
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="规则测试失败，请稍后重试",
            trace_id=get_trace_id(request)
        )

# ==================== 提示词管理接口（仅系统管理员） ====================

class UpdatePromptRequest(BaseModel):
    custom_prompt: Optional[str] = None


class RuleVersionActionRequest(BaseModel):
    version_no: int
    reason: Optional[str] = None


class RuleRegistryBootstrapRequest(BaseModel):
    mark_published: bool = True


@router.get("/rules/source")
async def get_rule_source(
    request: Request,
    qc_service: SichuanQCService = Depends(get_qc_service),
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "super_admin")
    ),
):
    """
    获取当前四川规则来源与版本摘要（PG 治理表 / JSON 回退）。
    """
    del current_user
    try:
        overview = qc_service.get_rule_source_overview()
        return success_response(
            data=overview,
            message="获取规则来源成功",
            trace_id=get_trace_id(request),
        )
    except Exception:
        logger.exception("获取规则来源失败")
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="获取规则来源失败，请稍后重试",
            trace_id=get_trace_id(request),
        )


@router.get("/rules/consistency-check")
async def check_rule_consistency(
    request: Request,
    include_custom_rules: bool = Query(default=True),
    sample_limit: int = Query(default=100, ge=10, le=500),
    admin_user: dict = Depends(require_roles("admin", "sync_admin", "super_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    """
    发布前后规则一致性校验：
    对比治理表 active 规则与本地基线 JSON（SC + 可选 LX/LXE）。
    """
    _require_global_admin(admin_user, "仅全局管理员可校验全局规则一致性")
    try:
        result = qc_service.check_rule_registry_consistency(
            include_custom_rules=bool(include_custom_rules),
            sample_limit=sample_limit,
        )
        return success_response(
            data=result,
            message="规则一致性校验完成",
            trace_id=get_trace_id(request),
        )
    except Exception:
        logger.exception("规则一致性校验失败")
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="规则一致性校验失败，请稍后重试",
            trace_id=get_trace_id(request),
        )


@router.post("/rules/bootstrap")
async def bootstrap_rules_to_registry(
    request: Request,
    req: RuleRegistryBootstrapRequest,
    admin_user: dict = Depends(require_roles("admin", "sync_admin", "super_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    """
    将本地 JSON 规则（SC + LX/LXE）增量导入治理表（幂等）。
    """
    _reject_restricted_demo_account(admin_user, "演示账号禁止导入全局规则治理表")
    _require_global_admin(admin_user, "仅全局管理员可导入全局规则治理表")
    try:
        result = await qc_service.bootstrap_rule_registry(
            operator=_current_user_id(admin_user),
            mark_published=bool(req.mark_published),
        )
        return success_response(
            data=result,
            message="规则导入治理表完成",
            trace_id=get_trace_id(request),
        )
    except Exception:
        logger.exception("规则导入治理表失败")
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="规则导入治理表失败，请稍后重试",
            trace_id=get_trace_id(request),
        )


@router.get("/rules/{rule_id}/versions")
async def list_rule_versions(
    request: Request,
    rule_id: str,
    limit: int = Query(default=20, ge=1, le=200),
    admin_user: dict = Depends(require_roles("admin", "sync_admin", "super_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    _require_global_admin(admin_user, "仅全局管理员可查看全局规则版本")
    try:
        versions = qc_service.list_rule_versions(rule_id=rule_id, limit=limit)
        return success_response(
            data={
                "rule_id": rule_id,
                "items": versions,
                "total": len(versions),
            },
            message="获取规则版本成功",
            trace_id=get_trace_id(request),
        )
    except Exception:
        logger.exception("获取规则版本失败 rule_id=%s", rule_id)
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="获取规则版本失败，请稍后重试",
            trace_id=get_trace_id(request),
        )


@router.get("/rules/{rule_id}/publish-history")
async def list_rule_publish_history(
    request: Request,
    rule_id: str,
    limit: int = Query(default=50, ge=1, le=500),
    admin_user: dict = Depends(require_roles("admin", "sync_admin", "super_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    _require_global_admin(admin_user, "仅全局管理员可查看全局规则发布历史")
    try:
        history = qc_service.list_rule_publish_history(rule_id=rule_id, limit=limit)
        return success_response(
            data={
                "rule_id": rule_id,
                "items": history,
                "total": len(history),
            },
            message="获取发布历史成功",
            trace_id=get_trace_id(request),
        )
    except Exception:
        logger.exception("获取发布历史失败 rule_id=%s", rule_id)
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="获取发布历史失败，请稍后重试",
            trace_id=get_trace_id(request),
        )


@router.post("/rules/{rule_id}/publish")
async def publish_rule_version(
    request: Request,
    rule_id: str,
    req: RuleVersionActionRequest,
    admin_user: dict = Depends(require_roles("admin", "sync_admin", "super_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    _reject_restricted_demo_account(admin_user, "演示账号禁止发布全局规则版本")
    _require_global_admin(admin_user, "仅全局管理员可发布全局规则版本")
    try:
        ok = qc_service.publish_rule_version(
            rule_id=rule_id,
            version_no=req.version_no,
            operator=_current_user_id(admin_user),
            reason=str(req.reason or "manual publish"),
        )
        if not ok:
            raise HTTPException(status_code=404, detail=f"规则版本不存在或发布失败: {rule_id} v{req.version_no}")
        return success_response(
            data={"rule_id": rule_id, "version_no": req.version_no},
            message="发布规则版本成功",
            trace_id=get_trace_id(request),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("发布规则版本失败 rule_id=%s", rule_id)
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="发布规则版本失败，请稍后重试",
            trace_id=get_trace_id(request),
        )


@router.post("/rules/{rule_id}/rollback")
async def rollback_rule_version(
    request: Request,
    rule_id: str,
    req: RuleVersionActionRequest,
    admin_user: dict = Depends(require_roles("admin", "sync_admin", "super_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service),
):
    _reject_restricted_demo_account(admin_user, "演示账号禁止回滚全局规则版本")
    _require_global_admin(admin_user, "仅全局管理员可回滚全局规则版本")
    try:
        ok = qc_service.rollback_rule_version(
            rule_id=rule_id,
            version_no=req.version_no,
            operator=_current_user_id(admin_user),
            reason=str(req.reason or "manual rollback"),
        )
        if not ok:
            raise HTTPException(status_code=404, detail=f"规则版本不存在或回滚失败: {rule_id} v{req.version_no}")
        return success_response(
            data={"rule_id": rule_id, "version_no": req.version_no},
            message="回滚规则版本成功",
            trace_id=get_trace_id(request),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("回滚规则版本失败 rule_id=%s", rule_id)
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="回滚规则版本失败，请稍后重试",
            trace_id=get_trace_id(request),
        )


@router.get("/rules/{rule_id}/prompt")
async def get_rule_prompt(
    request: Request,
    rule_id: str,
    admin_user: dict = Depends(require_roles("admin", "sync_admin", "super_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service)
):
    """
    获取规则的提示词（仅全局系统管理员）

    Args:
        rule_id: 规则ID（如 "SC-010"）
        admin_user: 全局管理员用户

    Returns:
        规则的提示词（自定义或默认）
    """
    _require_global_admin(admin_user, "仅全局管理员可查看全局规则提示词")
    try:
        # 获取规则
        rule = qc_service.get_rule_by_id(rule_id)
        if not rule:
            raise HTTPException(
                status_code=404,
                detail=f"未找到规则 ID: {rule_id}"
            )

        # 获取自定义提示词或返回默认提示词标记
        custom_prompt = rule.get("custom_prompt")

        # 构建默认提示词（与 test_rule 中的一致）
        default_prompt = f"""你是一名经验丰富的病历质控专家，具有丰富的临床经验和质控标准知识。

请根据以下质控规则，对病历文本进行全面、深入的质控评估。

**质控规则信息：**
- 规则ID: {rule.get('rule_id')}
- 规则名称: {rule.get('name')}
- 规则描述: {rule.get('description')}
- 适用文书: {', '.join(rule.get('applicable_documents', []))}
- 缺陷级别: {rule.get('defect_level')}
- 复杂度: {rule.get('complexity')}

**病历文本：**
{{medical_text}}

**评估要求（请从以下多个维度进行全面分析）：**

1. **时间一致性**：检查主诉时间与现病史时间节点是否匹配，是否存在时间逻辑错误

2. **症状完整性**：验证主诉中的所有症状是否在现病史中得到详细描述和阐述

3. **症状矛盾性**：⚠️ 重点检查现病史中是否存在明确否定主诉症状的表述
   - 例如：主诉"胸痛"，但现病史中出现"无胸痛"、"否认胸痛"等否定表述
   - 这种明确的矛盾是严重的质控缺陷

4. **系统一致性**：分析主诉症状、现病史描述、入院诊断是否涉及同一器官系统
   - 例如：主诉为心血管症状，现病史却主要描述消化系统问题，诊断又是心血管疾病
   - 检查是否存在跨系统的逻辑错误

5. **诊断支撑性**：评估现病史是否为入院诊断提供了充分的临床证据
   - 诊断依据是否充分
   - 病史描述是否支持诊断结论

6. **逻辑闭环性**：验证"主诉 → 现病史 → 入院诊断"是否形成完整、合理的逻辑链条
   - 三者之间是否存在逻辑断裂
   - 是否存在多维度的不一致

**分析方法：**
- 逐字逐句仔细阅读病历文本
- 特别注意否定词："无"、"否认"、"未见"、"未诉"等
- 识别症状所属的器官系统（如心血管系统、消化系统、呼吸系统等）
- 评估时间线的合理性和连贯性
- 综合判断整体逻辑的一致性

**输出格式（JSON）：**
{{
  "is_compliant": true/false,
  "findings": "详细描述发现的所有问题，包括时间矛盾、症状否定矛盾、系统不一致、诊断支撑不足等各个维度的问题。如果合规则说明符合哪些要求",
  "evidence": "从病历中提取的相关文本片段，特别要引用包含否定词、时间信息、诊断信息的关键句子",
  "suggestion": "针对发现的问题提供改进建议，如果合规可以为空",
  "confidence": 0.85
}}

请直接输出 JSON，不要包含其他文字："""

        return success_response(
            data={
                "rule_id": rule_id,
                "has_custom_prompt": custom_prompt is not None,
                "prompt": custom_prompt if custom_prompt else default_prompt,
                "is_default": custom_prompt is None
            },
            message="获取提示词成功",
            trace_id=get_trace_id(request)
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("获取提示词失败 rule_id=%s", rule_id)
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="获取提示词失败，请稍后重试",
            trace_id=get_trace_id(request)
        )


@router.put("/rules/{rule_id}/prompt")
async def update_rule_prompt(
    request: Request,
    rule_id: str,
    req: UpdatePromptRequest,
    admin_user: dict = Depends(require_roles("admin", "sync_admin", "super_admin")),
    qc_service: SichuanQCService = Depends(get_qc_service)
):
    """
    更新规则的自定义提示词（仅全局系统管理员）

    Args:
        rule_id: 规则ID
        req: 包含 custom_prompt 的请求体（None 表示恢复默认）
        admin_user: 全局管理员用户

    Returns:
        更新结果
    """
    _reject_restricted_demo_account(admin_user, "演示账号禁止修改全局规则提示词")
    _require_global_admin(admin_user, "仅全局管理员可修改全局规则提示词")
    try:
        # 更新提示词
        success = qc_service.update_rule_prompt(
            rule_id,
            req.custom_prompt,
            operator=_current_user_id(admin_user),
        )

        if not success:
            raise HTTPException(
                status_code=404,
                detail=f"未找到规则 ID: {rule_id}"
            )

        action = "恢复为默认提示词" if req.custom_prompt is None else "更新自定义提示词"

        return success_response(
            data={
                "rule_id": rule_id,
                "has_custom_prompt": req.custom_prompt is not None
            },
            message=f"{action}成功",
            trace_id=get_trace_id(request)
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("更新提示词失败 rule_id=%s", rule_id)
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="更新提示词失败，请稍后重试",
            trace_id=get_trace_id(request)
        )


@router.post("/reload-config")
async def reload_llm_config(
    request: Request,
    config_name: str = Query(default="default"),
    user_id: Optional[str] = Query(default=None),
    system_config_user: dict = Depends(
        require_roles("admin", "sync_admin", "super_admin")
    ),
):
    """
    重新加载 LLM 配置（从数据库）

    当前端修改了 LLM 配置后，调用此接口让四川质控服务重新加载配置
    无需重启后端服务

    Args:
        config_name: 配置名称，默认为 "default"
        user_id: 用户 ID，如果为 None 则加载全局配置

    Returns:
        重新加载结果
    """
    _reject_restricted_demo_account(system_config_user, "演示账号禁止重载 LLM 配置")
    _require_global_admin(system_config_user, "仅全局管理员可重载全局 LLM 配置")
    try:
        qc_service = await get_qc_service()
        success = await qc_service.reload_config(config_name, user_id)

        if success:
            return success_response(
                data={
                    "config_name": config_name,
                    "user_id": user_id,
                    "current_model": qc_service.client.model,
                    "config_source": qc_service.client.config_source,
                    "execution_concurrency": {
                        "max_parallel_records": qc_service.client.max_parallel_records,
                        "family_max_concurrency": qc_service.client.family_max_concurrency,
                        "http_max_concurrency": qc_service.client.http_max_concurrency,
                    },
                    "reloaded_at": datetime.now(timezone.utc).isoformat()
                },
                message="LLM 配置重新加载成功",
                trace_id=get_trace_id(request)
            )
        else:
            return error_response(
                code=ErrorCode.INTERNAL_ERROR,
                error="LLM 配置重新加载失败",
                trace_id=get_trace_id(request)
            )
    except HTTPException:
        raise
    except Exception:
        logger.exception("重新加载配置失败")
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="重新加载配置失败，请稍后重试",
            trace_id=get_trace_id(request)
        )


@router.get("/current-config")
async def get_current_config(
    request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "sync_admin", "super_admin")
    ),
):
    """
    获取当前使用的 LLM 配置信息（仅全局管理员）

    Returns:
        当前配置信息
    """
    _require_global_admin(current_user, "仅全局管理员可查看当前 LLM 配置")
    try:
        qc_service = await get_qc_service()
        return success_response(
            data={
                "model": qc_service.client.model,
                "api_endpoint": qc_service.client.api_endpoint,
                "config_source": qc_service.client.config_source,
                "timeout_seconds": qc_service.client.timeout_seconds,
                "stats": qc_service.client.stats()
            },
            message="获取当前配置成功",
            trace_id=get_trace_id(request)
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("获取当前配置失败")
        return error_response(
            code=ErrorCode.INTERNAL_ERROR,
            error="获取当前配置失败，请稍后重试",
            trace_id=get_trace_id(request)
        )

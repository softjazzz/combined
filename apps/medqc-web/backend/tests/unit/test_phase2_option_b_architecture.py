"""AGY 方案 B 第一版独立对抗验证测试集（S01–S25，共 25 个独立必测场景）。

设计原则（严格遵守独立对抗验收口径）：
1. 全部场景均基于真实文件型 SQLite + 真实 ``CustomQCWorkspaceService`` +
   真实 ``sichuan_workspace_batch_worker`` + 真实 API 路由/投影/读回/通知服务；
2. 仅对模型推理与外部临床数据源使用确定性替身，严禁使用 ``WorkspaceStub`` 或 mock 最终结果；
3. 并发与竞态场景严格使用 ``asyncio.Event`` / ``threading.Barrier`` 确定性构造，严禁随机 sleep；
4. 明确编号 ``S01``–``S25``，覆盖单/多病例、52 条正式启用规则、串并行确定性、多轮自动/手动补跑、
   同 ID 与独立新 ID 重试、增量写入竞态、取消与迟到写入、重复消息/重复投递、不同冻结材料冲突拒绝、
   混批异常保护、通知失败保存点隔离与主事务回滚、旧结果兼容、角色隔离、跨机构拒绝、多病例补跑隔离、
   进程重启读回、跨界面核平、旧轮失败迟到不可覆盖已确认成功。
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.settings import Settings
from app.database import connection as db_connection
from app.database.models.v36_reports import DefectRectification, QCAppeal, SysUser
from app.qc_worker.batch_consumer import (
    BatchConsumer,
    ConsumerDecision,
    DeliveryDeferred,
)
from app.routers import qc_sichuan
from app.services import custom_qc_workspace_service as workspace_mod
from app.services import saved_result_access
from app.services import sichuan_workspace_batch_worker as batch_worker
from app.services.case_identity import CaseRef
from app.services.custom_qc_workspace_service import (
    LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS,
    CustomQCWorkspaceService,
    project_customer_safe_batch_job,
)
from app.services.defect_rectification_service import RectificationError
from app.services.doctor_notification_service import DoctorNotificationService, Notification
from app.services.luxian_0609.basic_timeliness_customer_projection import (
    safe_basic_timeliness_customer_display_facts,
)
from app.services.luxian_0609.clinical_material_policy import CLINICAL_MATERIAL_POLICY_VERSION
from app.services.luxian_0609.phase_scope import (
    load_luxian_0609_phase_scope,
    partition_luxian_0609_rule_scope,
)
from app.services.luxian_0609.rule_decision_settings import (
    capture_luxian_0609_task_runtime,
    capture_luxian_0609_task_settings,
    resolve_mainline_rule_decision_settings,
)
from app.services.luxian_0609_result_schema import CUSTOMER_SCHEMA_VERSION
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.qc_dispatch.contracts import BatchDispatchEnvelope
from app.services.qc_workspace import batch_record_identity
from app.services.qc_workspace.canonical_result_store import (
    RECORD_RESULT_ENVELOPE_SCHEMA,
    keyed_ref,
)
from app.services.qc_workspace.result_role_projection import (
    project_saved_result,
    project_workstation_summaries,
)
from app.services.sichuan_workspace_batch_worker import _OrderedAsyncProgressWriter


HMAC_KEY = "phase2-option-b-adversarial-hmac-key"
RULE_SET_KEY = qc_sichuan.LUXIAN_0609_RULE_SET_KEY
RULE_SET_VERSION = "2026-06-09"

SCENARIO_IDS: tuple[str, ...] = tuple(f"S{i:02d}" for i in range(1, 26))


# ---------------------------------------------------------------------------
# 公共隔离夹具与确定性替身（严禁使用 WorkspaceStub 或 mock 最终结果）
# ---------------------------------------------------------------------------


def _make_task_settings() -> Settings:
    return Settings(
        _env_file=None,
        JWT_SECRET="phase2-option-b-test-secret",
        LUXIAN_0609_CUSTOMER_AGGREGATION_ENABLED=True,
        LUXIAN_0609_MAINLINE_RULE_DECISION_ENABLED=True,
        LUXIAN_0609_UNIFIED_ENGINE_ENABLED=True,
        LUXIAN_0609_NATIVE_BASIC_TIMELINESS_ENABLED=True,
        LUXIAN_0609_TRIGGER_GATE_ENABLED=False,
    )


def _fake_request(trace_id: str = "trace-phase2") -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(trace_id=trace_id))


def _user_dict(user_id: str, role: str, institute_id: str, department: str = "内科") -> Dict[str, Any]:
    return {
        "id": user_id,
        "user_id": user_id,
        "username": user_id,
        "display_name": user_id,
        "role": role,
        "roles": [role],
        "institute_id": institute_id,
        "department": department,
    }


def _load_52_formal_enabled_rules() -> List[str]:
    customer_rules = (
        set(qc_sichuan.get_luxian_0609_customer_delivery_rule_ids())
        - set(qc_sichuan.get_luxian_0609_acceptance_only_rule_ids())
        - set(LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS)
    )
    ordered_catalog = [
        entry.rule_id
        for entry in load_luxian_0609_phase_scope()
        if entry.catalog_registered and entry.rule_id in customer_rules
    ]
    enabled_tuple, _paused_tuple = partition_luxian_0609_rule_scope(ordered_catalog)
    enabled_rules = list(enabled_tuple)
    assert len(enabled_rules) == 52, f"期望 52 条正式启用规则，实际 {len(enabled_rules)}"
    return enabled_rules


def _parse_csv_detail_rows(csv_text: str) -> List[Dict[str, str]]:
    """解析 export_batch_job_csv 输出中的「全部明细」表行（跳过顶部管理摘要区）。"""

    rows = list(csv.reader(io.StringIO(csv_text)))
    header_idx = next(
        (idx for idx, row in enumerate(rows) if row and row[0].strip() == "病历引用"),
        None,
    )
    assert header_idx is not None, f"CSV 导出缺少明细表头: {rows[:8]}"
    headers = [h.strip() for h in rows[header_idx]]
    detail_rows: List[Dict[str, str]] = []
    for row in rows[header_idx + 1 :]:
        if not any(cell.strip() for cell in row):
            continue
        detail_rows.append(dict(zip(headers, row)))
    return detail_rows


def _build_legal_customer_item(
    rule_id: str,
    ref: CaseRef,
    *,
    status: str = "compliant",
    reason_code: Optional[str] = None,
    conclusion: Optional[str] = None,
    suggestion: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造满足 LX0609 客户交付与 Canonical 契约的规则结果项。"""

    if reason_code is None:
        reason_code = {
            "compliant": "requirement_satisfied",
            "non_compliant": "requirement_violated",
            "data_gap": "authoritative_time_missing",
            "not_applicable": "eligibility_not_met",
        }.get(status, "requirement_satisfied")

    if conclusion is None:
        conclusion = {
            "compliant": f"{rule_id} 核对通过。",
            "non_compliant": f"{rule_id} 发现明确质控问题。",
            "data_gap": f"{rule_id} 缺少必需病历资料。",
            "not_applicable": f"{rule_id} 当前病例不适用。",
        }.get(status, f"{rule_id} 已核对。")

    if suggestion is None:
        suggestion = "请按规范补充整改。" if status == "non_compliant" else "无需整改。"

    facts: Optional[Dict[str, Any]] = None
    if rule_id == "LX0609-01-01-01" and status in {"compliant", "non_compliant"}:
        if status == "non_compliant" and reason_code == "requirement_violated":
            reason_code = "threshold_exceeded"
        facts = safe_basic_timeliness_customer_display_facts(
            rule_id=rule_id,
            raw={
                "failure_kind": (
                    "timeliness_requirement_satisfied"
                    if status == "compliant"
                    else "timeliness_requirement_not_met"
                ),
                "target_document": "admission_record",
                "source_label": "入院记录",
                "timeliness_state": "within" if status == "compliant" else "late",
                "threshold_hours": 24,
                "elapsed_hours": 2.0 if status == "compliant" else 30.0,
                "overdue_hours": 0.0 if status == "compliant" else 6.0,
                "anchor_time": "2026-06-01 08:00:00",
                "observed_time": "2026-06-01 10:00:00" if status == "compliant" else "2026-06-02 14:00:00",
            },
        )
    elif rule_id in {"LX0609-06-03-05", "LX0609-06-03-06"} and status in {
        "compliant",
        "non_compliant",
        "not_applicable",
    }:
        from app.services.luxian_0609.routine_lab_presence import safe_routine_lab_facts

        facts = safe_routine_lab_facts(
            rule_id,
            {
                "rule_id": rule_id,
                "target_exam_name": "血常规" if rule_id == "LX0609-06-03-05" else "尿常规",
                "presence_state": "present" if status == "compliant" else "missing",
                "matched_report_count": 1 if status == "compliant" else 0,
                "matched_order_count": 1 if status == "compliant" else 0,
            },
        )
        if facts is None:
            status = "data_gap"
            reason_code = "authoritative_time_missing"

    is_comp = True if status == "compliant" else False if status == "non_compliant" else None
    criterion_status = "failed" if status == "non_compliant" else "passed" if status == "compliant" else status
    item: Dict[str, Any] = {
        "schema_version": CUSTOMER_SCHEMA_VERSION,
        "rule_id": rule_id,
        "rule_code": rule_id,
        "rule_name": f"规则-{rule_id}",
        "status": status,
        "result_status": status,
        "display_status": status,
        "is_compliant": is_comp,
        "is_confirmed_issue": status == "non_compliant",
        "reason_code": reason_code,
        "conclusion": conclusion,
        "customer_conclusion": conclusion,
        "findings": conclusion,
        "suggestion": suggestion,
        "customer_suggestion": suggestion,
        "criterion_results": [
            {
                "criterion_id": "course_evolution",
                "kind": "completeness",
                "status": criterion_status,
                "reason_code": reason_code,
            }
        ],
        "evidence": [
            {
                "source_type": "admission_record",
                "source_ref": f"src_{ref.visit_id}_{rule_id}",
                "quote": f"{ref.visit_id} 病历摘录",
            }
        ],
        "customer_evidence": [
            {
                "source_type": "admission_record",
                "source_ref": f"src_{ref.visit_id}_{rule_id}",
                "quote": f"{ref.visit_id} 病历摘录",
            }
        ],
        "metadata": {"executor_type": "program", "executor_key": "basic_timeliness"},
        **ref.as_dict(),
        "record_id": ref.visit_id,
    }
    if facts is not None:
        item["customer_display_facts"] = facts
    if status == "data_gap":
        item.setdefault("customer_message", "当前病例缺少可核对的病历资料")
        item.setdefault(
            "data_gap_details",
            [{"source_type": "admission_record", "reason": "缺少入院记录正文"}],
        )
        item.setdefault("missing_sources", ["admission_record"])
        item.setdefault("missing_fields", ["admission_record.record_time"])
        item.setdefault("required_document_types", ["入院记录"])
    if extra:
        item.update(extra)
    return item


def _build_technical_error_item(
    rule_id: str,
    *,
    reason_code: str = "model_transport_error",
) -> Dict[str, Any]:
    return {
        "rule_id": rule_id,
        "status": "technical_error",
        "result_status": "technical_error",
        "display_status": "technical_error",
        "is_compliant": None,
        "reason_code": reason_code,
        "metadata": {"executor_type": "program", "technical_error_internal": True},
    }


@dataclass
class SqliteWorkspaceEnv:
    db_path: Path
    engine: sa.Engine
    SessionLocal: sessionmaker
    service: CustomQCWorkspaceService
    notifications: DoctorNotificationService
    monkeypatch: pytest.MonkeyPatch


def _bind_service_to_sqlite(db_path: Path) -> tuple[sa.Engine, sessionmaker, CustomQCWorkspaceService]:
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        execution_options={"schema_translate_map": {"qc": None}},
    )
    metadata = sa.MetaData()
    service = CustomQCWorkspaceService(readonly=True)
    service._batch_job_table = service._batch_job_table.to_metadata(metadata, schema=None)
    service._record_result_envelope_table = service._record_result_envelope_table.to_metadata(
        metadata, schema=None
    )
    for tbl in (
        service._batch_job_table,
        service._record_result_envelope_table,
        SysUser.__table__,
        Notification.__table__,
        DefectRectification.__table__,
        QCAppeal.__table__,
    ):
        tbl.create(engine, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine)
    return engine, SessionLocal, service


@contextmanager
def _isolated_sqlite_env(
    tmp_path: Path,
    *,
    db_name: str = "phase2_option_b.db",
    use_real_institute_auth: bool = False,
):
    """创建隔离的文件型 SQLite + 真实服务实例环境。"""

    db_path = tmp_path / db_name
    engine, SessionLocal, service = _bind_service_to_sqlite(db_path)

    with SessionLocal.begin() as session:
        for uid, role, inst, dept in (
            ("owner", "qc_manager", "HOSP-1", "质控科"),
            ("other_mgr", "qc_manager", "HOSP-1", "质控科"),
            ("admin1", "admin", "HOSP-1", "信息科"),
            ("doc1", "doctor", "HOSP-1", "内科"),
            ("hosp2_mgr", "qc_manager", "HOSP-2", "质控科"),
            ("hosp2_admin", "admin", "HOSP-2", "信息科"),
        ):
            session.merge(
                SysUser(
                    id=uid,
                    username=uid,
                    display_name=uid,
                    role=role,
                    roles_json=json.dumps([role]),
                    institute_id=inst,
                    department=dept,
                    is_active=True,
                )
            )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(workspace_mod, "engine", engine)
        mp.setattr(workspace_mod, "_draft_schema", lambda: None)
        mp.setattr(workspace_mod, "_session", SessionLocal)
        mp.setattr(workspace_mod, "customer_safe_projection_key", lambda: HMAC_KEY)
        mp.setattr(qc_sichuan, "customer_safe_projection_key", lambda: HMAC_KEY)
        mp.setattr(batch_record_identity, "customer_safe_projection_key", lambda: HMAC_KEY)
        mp.setattr(qc_sichuan, "_sichuan_workspace_service", lambda readonly=False: service)
        mp.setattr(qc_sichuan, "_resolve_shared_sample_pool_latest_job", lambda **_kwargs: None)
        mp.setattr(db_connection, "SessionLocal", SessionLocal)
        if not use_real_institute_auth:
            mp.setattr(saved_result_access, "saved_result_institute_scope", lambda _uid: "HOSP-1")
            mp.setattr(saved_result_access, "require_retry_record_institutes", lambda _uid, _refs: None)

        class _AllowActivation:
            def enforce(self) -> None:
                return None

        mp.setattr(batch_worker, "get_product_activation_service", lambda: _AllowActivation())
        yield SqliteWorkspaceEnv(
            db_path=db_path,
            engine=engine,
            SessionLocal=SessionLocal,
            service=service,
            notifications=DoctorNotificationService(SessionLocal),
            monkeypatch=mp,
        )
    engine.dispose()


def _configure_worker_doubles(
    env: SqliteWorkspaceEnv,
    *,
    records: List[Dict[str, Any]],
    eval_fn: Callable[..., Any],
    rule_ids: Sequence[str],
    max_parallel_records: int = 4,
) -> tuple[Settings, Any, Callable[[], Any]]:
    """配置模型与外部临床源替身，保留真实 worker 与真实 workspace 持久化。"""

    task_settings = _make_task_settings()
    rules_by_id: Dict[str, Dict[str, Any]] = {}
    for rid in rule_ids:
        info = get_luxian_0609_rule(rid)
        if info is None:
            info = {"rule_id": rid, "rule_code": rid, "rule_name": f"规则-{rid}"}
        rules_by_id[rid] = info

    client_obj = SimpleNamespace(
        provider_code="openai",
        model="stub-phase2-model",
        api_endpoint="https://stub.invalid/v1",
        max_parallel_records=max_parallel_records,
        temperature=0.0,
        top_p=1.0,
        max_tokens=1024,
        enable_thinking=False,
        thinking_budget=None,
        reasoning_effort="",
        allow_mock_when_unconfigured=True,
        dispatch_mode="direct",
    )
    qc_stub = SimpleNamespace(
        client=client_obj,
        adjudicator_client=client_obj,
        get_rule_by_id=lambda rid: rules_by_id.get(rid),
        evaluate_running_final_bundle_input=eval_fn,
    )
    env.monkeypatch.setattr(batch_worker, "get_settings", lambda: task_settings)
    env.monkeypatch.setattr(batch_worker, "load_luxian_0609_rules", lambda: list(rules_by_id.values()))
    env.monkeypatch.setattr(batch_worker, "get_luxian_0609_rule", lambda rid: rules_by_id.get(rid))
    env.monkeypatch.setattr(
        env.service,
        "collect_records",
        lambda **kwargs: [
            dict(r)
            for r in records
            if not kwargs.get("record_refs")
            or any(
                rr["visit_id"] == r["visit_id"]
                and rr["patient_id"] == r["patient_id"]
                and rr["institute_id"] == r["institute_id"]
                for rr in kwargs["record_refs"]
            )
        ],
    )
    env.monkeypatch.setattr(env.service, "hydrate_records_with_medical_text", lambda recs: recs)

    orig_sleep = asyncio.sleep

    async def _yield_no_delay(_delay: float) -> None:
        await orig_sleep(0)

    env.monkeypatch.setattr(batch_worker.asyncio, "sleep", _yield_no_delay)

    async def _provider():
        return qc_stub

    return task_settings, qc_stub, _provider


def _seed_formal_job(
    env: SqliteWorkspaceEnv,
    *,
    job_id: str,
    record_refs: Sequence[CaseRef],
    rule_ids: Sequence[str],
    run_mode: str = "serial",
    sample_pool_id: Optional[str] = None,
    qc_service_stub: Any = None,
    task_settings: Optional[Settings] = None,
    created_by: str = "owner",
    extra_filters: Optional[Dict[str, Any]] = None,
    scene: str = "running",
    rule_set_key: str = RULE_SET_KEY,
    rule_set_version: str = RULE_SET_VERSION,
    status: str = "queued",
    created_at: Optional[datetime] = None,
) -> str:
    settings_obj = task_settings or _make_task_settings()
    client_default = SimpleNamespace(
        provider_code="openai",
        model="stub-phase2-model",
        api_endpoint="https://stub.invalid/v1",
        temperature=0.0,
        top_p=1.0,
        max_tokens=1024,
        enable_thinking=False,
        thinking_budget=None,
        reasoning_effort="",
        allow_mock_when_unconfigured=True,
        dispatch_mode="direct",
    )
    qc_default = qc_service_stub or SimpleNamespace(client=client_default, adjudicator_client=client_default)
    ref_dicts = [r.as_dict() for r in record_refs]
    filters: Dict[str, Any] = {
        "rule_set_key": rule_set_key,
        "rule_set_version": rule_set_version,
        "rule_ids": list(rule_ids),
        "selected_rule_ids": list(rule_ids),
        "scoped_customer_rule_ids": list(rule_ids),
        "record_refs": ref_dicts,
        "validation_mode": "programmatic",
        "run_mode": run_mode,
        "query_scope": scene,
        "record_evaluation_snapshot": [
            {
                **r.as_dict(),
                "record_key": r.as_key(),
                "record_id": r.visit_id,
                "clinical_material_policy": CLINICAL_MATERIAL_POLICY_VERSION,
                "record_scene": scene,
                "evaluation_basis": "task_frozen_date",
                "evaluation_horizon": "2026-06-10",
                "resolution_status": "resolved",
            }
            for r in record_refs
        ],
        "lx0609_task_settings": capture_luxian_0609_task_settings(
            resolve_mainline_rule_decision_settings(settings_obj)
        ),
        "lx0609_task_runtime": capture_luxian_0609_task_runtime(qc_default),
    }
    if sample_pool_id:
        filters["sample_pool_id"] = sample_pool_id
    if extra_filters:
        filters.update(extra_filters)
    now = created_at or datetime.now(timezone.utc)
    with env.SessionLocal.begin() as session:
        session.execute(
            env.service._batch_job_table.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                created_by=created_by,
                scene=scene,
                status=status,
                rule_code="LX0609" if rule_set_key == RULE_SET_KEY else "SC",
                rule_name=f"对抗场景-{job_id}",
                scope=scene,
                job_kind="leaf",
                total_records=len(record_refs),
                record_ids_json=json.dumps([r.visit_id for r in record_refs]),
                filters_json=json.dumps(filters, ensure_ascii=False),
                created_at=now,
                updated_at=now,
            )
        )
    return job_id


def _make_records(refs: Sequence[CaseRef], *, scope: str = "running") -> List[Dict[str, Any]]:
    return [
        {
            **r.as_dict(),
            "record_id": r.visit_id,
            "scope": scope,
            "medical_text": f"病历正文 {r.visit_id}",
        }
        for r in refs
    ]


def _count_envelopes(env: SqliteWorkspaceEnv) -> int:
    with env.SessionLocal() as session:
        return int(
            session.scalar(
                sa.select(sa.func.count()).select_from(env.service._record_result_envelope_table)
            )
            or 0
        )


def _list_envelopes(env: SqliteWorkspaceEnv) -> List[Dict[str, Any]]:
    with env.SessionLocal() as session:
        rows = (
            session.execute(
                sa.select(env.service._record_result_envelope_table).order_by(
                    env.service._record_result_envelope_table.c.created_at,
                    env.service._record_result_envelope_table.c.visit_id,
                )
            )
            .mappings()
            .all()
        )
        return [
            {
                "job_id": r["job_id"],
                "root_job_id": r["root_job_id"],
                "visit_id": r["visit_id"],
                "result_count": r["result_count"],
                "rule_set_version": r["rule_set_version"],
                "items": json.loads(r["envelope_json"]).get("items", []),
            }
            for r in rows
        ]


def _list_jobs(env: SqliteWorkspaceEnv) -> List[Dict[str, Any]]:
    with env.SessionLocal() as session:
        rows = (
            session.execute(
                sa.select(env.service._batch_job_table).order_by(
                    env.service._batch_job_table.c.created_at,
                    env.service._batch_job_table.c.id,
                )
            )
            .mappings()
            .all()
        )
        return [dict(r) for r in rows]


def _extract_response_data(resp: Any) -> Dict[str, Any]:
    if isinstance(resp, dict):
        return resp.get("data", resp)
    body = json.loads(resp.body.decode("utf-8"))
    return body.get("data", body)


# ---------------------------------------------------------------------------
# S01: 单例单规则
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s01_single_case_single_rule(tmp_path: Path) -> None:
    """S01: 单例单规则端到端执行、落盘 Canonical Envelope、API 详情/单病历/最新结果/CSV 导出一致。"""

    with _isolated_sqlite_env(tmp_path, db_name="s01.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_id = "LX0609-01-01-01"

        async def _eval(**_kwargs):
            return {
                "evaluation_results": [
                    _build_legal_customer_item(rule_id, ref, status="compliant", conclusion="S01 单例核对通过。")
                ],
                "token_usage": {"total_tokens": 12, "prompt_tokens": 8, "completion_tokens": 4},
            }

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=[rule_id]
        )
        _seed_formal_job(
            env,
            job_id="s01-job",
            record_refs=[ref],
            rule_ids=[rule_id],
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s01-job", workspace=env.service, qc_service_provider=provider
        )

        raw_job = env.service.get_batch_job(job_id="s01-job")
        assert raw_job is not None
        assert raw_job["status"] == "completed"
        assert _count_envelopes(env) == 1

        owner_user = _user_dict("owner", "qc_manager", "HOSP-1")
        detail_resp = await qc_sichuan.get_workspace_batch_job(
            _fake_request("s01-detail"), "s01-job", current_user=owner_user
        )
        detail = _extract_response_data(detail_resp)
        assert detail["status"] == "completed"
        assert len(detail["items"]) == 1
        assert detail["items"][0]["rule_id"] == rule_id
        assert detail["items"][0]["status"] == "compliant"
        assert detail["items"][0]["conclusion"] == "S01 单例核对通过。"

        rref = keyed_ref("rec", ref.as_key(), hmac_key=HMAC_KEY)
        rec_resp = await qc_sichuan.get_workspace_batch_job_record_result(
            _fake_request("s01-rec"), "s01-job", rref, current_user=owner_user
        )
        rec_data = _extract_response_data(rec_resp)
        assert rec_data["state"] == "ready"
        assert rec_data["is_complete"] is True
        assert len(rec_data["items"]) == 1
        assert rec_data["items"][0]["rule_id"] == rule_id

        latest = env.service.build_latest_single_record_result_dto(
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            expected_rule_ids=[rule_id],
        )
        assert latest["state"] == "ready"
        assert latest["is_complete"] is True
        assert latest["job_id"] == "s01-job"

        csv_rows = _parse_csv_detail_rows(env.service.export_batch_job_csv(job=raw_job).getvalue())
        assert len(csv_rows) == 1
        assert csv_rows[0]["质控点编码"] == rule_id


# ---------------------------------------------------------------------------
# S02: 单例 52 条正式启用规则
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s02_single_case_52_enabled_rules(tmp_path: Path) -> None:
    """S02: 单例执行全部 52 条正式启用规则，验证完整落盘、Canonical 信封与双端读回零遗漏。"""

    enabled_rules = _load_52_formal_enabled_rules()
    with _isolated_sqlite_env(tmp_path, db_name="s02.db") as env:
        ref = CaseRef("HOSP-1", "P52", "V52")

        async def _eval(**kwargs):
            rids = list(kwargs["rule_ids"])
            results = []
            for idx, rid in enumerate(rids):
                if idx == 0:
                    results.append(
                        _build_legal_customer_item(
                            rid,
                            ref,
                            status="non_compliant",
                            reason_code="threshold_exceeded" if rid == "LX0609-01-01-01" else "requirement_violated",
                            conclusion=f"{rid} 超时违规。",
                        )
                    )
                elif idx == 1:
                    results.append(_build_legal_customer_item(rid, ref, status="not_applicable"))
                elif idx == 2:
                    results.append(_build_legal_customer_item(rid, ref, status="data_gap"))
                else:
                    results.append(_build_legal_customer_item(rid, ref, status="compliant"))
            return {"evaluation_results": results, "token_usage": {"total_tokens": 520}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=enabled_rules
        )
        _seed_formal_job(
            env,
            job_id="s02-52rules",
            record_refs=[ref],
            rule_ids=enabled_rules,
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s02-52rules", workspace=env.service, qc_service_provider=provider
        )

        raw_job = env.service.get_batch_job(job_id="s02-52rules")
        assert raw_job["status"] == "completed"
        envelopes = _list_envelopes(env)
        assert len(envelopes) == 1
        assert envelopes[0]["result_count"] == 52
        assert {item["rule_id"] for item in envelopes[0]["items"]} == set(enabled_rules)

        owner_user = _user_dict("owner", "qc_manager", "HOSP-1")
        detail = _extract_response_data(
            await qc_sichuan.get_workspace_batch_job(
                _fake_request("s02-detail"), "s02-52rules", current_user=owner_user
            )
        )
        assert len(detail["items"]) == 52
        assert sum(detail["summary"]["status_counts"].values()) == 52

        rref = keyed_ref("rec", ref.as_key(), hmac_key=HMAC_KEY)
        rec_data = _extract_response_data(
            await qc_sichuan.get_workspace_batch_job_record_result(
                _fake_request("s02-rec"), "s02-52rules", rref, current_user=owner_user
            )
        )
        assert rec_data["is_complete"] is True
        assert len(rec_data["items"]) == 52
        assert {item["rule_id"] for item in rec_data["items"]} == set(enabled_rules)


# ---------------------------------------------------------------------------
# S03: 多例串行 & S04: 多例并行（含确定性顺序）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s03_multi_case_serial_execution(tmp_path: Path) -> None:
    """S03: 多例串行按冻结 record_refs × rule_ids 顺序执行、保存与投影。"""

    with _isolated_sqlite_env(tmp_path, db_name="s03.db") as env:
        refs = [
            CaseRef("HOSP-1", "P1", "V1"),
            CaseRef("HOSP-1", "P2", "V2"),
            CaseRef("HOSP-1", "P3", "V3"),
        ]
        rule_ids = ["LX0609-01-01-01", "LX0609-08-01-05"]
        eval_order: List[str] = []

        async def _eval(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            eval_order.append(vid)
            ref = next(r for r in refs if r.visit_id == vid)
            items = [
                _build_legal_customer_item(
                    "LX0609-01-01-01",
                    ref,
                    status="non_compliant" if vid in {"V1", "V3"} else "compliant",
                    conclusion=f"{vid}-R1 结论",
                ),
                _build_legal_customer_item(
                    "LX0609-08-01-05",
                    ref,
                    status="compliant" if vid != "V2" else "non_compliant",
                    conclusion=f"{vid}-R2 结论",
                ),
            ]
            return {"evaluation_results": items, "token_usage": {"total_tokens": 20}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records(refs), eval_fn=_eval, rule_ids=rule_ids
        )
        _seed_formal_job(
            env,
            job_id="s03-serial",
            record_refs=refs,
            rule_ids=rule_ids,
            run_mode="serial",
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s03-serial", workspace=env.service, qc_service_provider=provider
        )

        assert eval_order == ["V1", "V2", "V3"]
        job = env.service.get_batch_job(job_id="s03-serial")
        assert job["status"] == "completed"
        assert _count_envelopes(env) == 3
        expected_pairs = [(r.visit_id, rid) for r in refs for rid in rule_ids]
        actual_pairs = [(it["visit_id"], it["rule_id"]) for it in job["items"]]
        assert actual_pairs == expected_pairs
        safe_job = project_customer_safe_batch_job(job, hmac_key=HMAC_KEY)
        assert safe_job["summary"]["status_counts"]["non_compliant"] == 3
        assert safe_job["summary"]["status_counts"]["compliant"] == 3


@pytest.mark.asyncio
async def test_s04_multi_case_parallel_deterministic_order(tmp_path: Path) -> None:
    """S04: 多例并行在确定性乱序完成（V3 -> V2 -> V1）下，与串行结果及排序完全一致。"""

    with _isolated_sqlite_env(tmp_path, db_name="s04.db") as env:
        refs = [
            CaseRef("HOSP-1", "P1", "V1"),
            CaseRef("HOSP-1", "P2", "V2"),
            CaseRef("HOSP-1", "P3", "V3"),
        ]
        rule_ids = ["LX0609-01-01-01", "LX0609-08-01-05"]

        v3_done = asyncio.Event()
        v2_done = asyncio.Event()
        parallel_completion_order: List[str] = []
        mode_state = {"mode": "serial"}

        async def _eval(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            ref = next(r for r in refs if r.visit_id == vid)
            if mode_state["mode"] == "parallel":
                if vid == "V1":
                    await v2_done.wait()
                elif vid == "V2":
                    await v3_done.wait()
            items = [
                _build_legal_customer_item(
                    "LX0609-01-01-01",
                    ref,
                    status="non_compliant",
                    conclusion=f"{vid}-01 违规",
                ),
                _build_legal_customer_item(
                    "LX0609-08-01-05",
                    ref,
                    status="non_compliant",
                    conclusion=f"{vid}-05 违规",
                ),
            ]
            if mode_state["mode"] == "parallel":
                parallel_completion_order.append(vid)
                if vid == "V3":
                    v3_done.set()
                elif vid == "V2":
                    v2_done.set()
            return {"evaluation_results": items, "token_usage": {"total_tokens": 10}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records(refs), eval_fn=_eval, rule_ids=rule_ids, max_parallel_records=3
        )
        _seed_formal_job(
            env,
            job_id="s04-serial",
            record_refs=refs,
            rule_ids=rule_ids,
            run_mode="serial",
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        _seed_formal_job(
            env,
            job_id="s04-parallel",
            record_refs=refs,
            rule_ids=rule_ids,
            run_mode="parallel",
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )

        mode_state["mode"] = "serial"
        await batch_worker.run_sichuan_workspace_batch_job(
            "s04-serial", workspace=env.service, qc_service_provider=provider
        )
        mode_state["mode"] = "parallel"
        await batch_worker.run_sichuan_workspace_batch_job(
            "s04-parallel", workspace=env.service, qc_service_provider=provider
        )

        assert parallel_completion_order == ["V3", "V2", "V1"]

        j_ser_raw = env.service.get_batch_job(job_id="s04-serial")
        j_par_raw = env.service.get_batch_job(job_id="s04-parallel")
        j_ser = project_customer_safe_batch_job(j_ser_raw, hmac_key=HMAC_KEY)
        j_par = project_customer_safe_batch_job(j_par_raw, hmac_key=HMAC_KEY)

        expected_pairs = [(r.visit_id, rid) for r in refs for rid in rule_ids]
        assert [(x["visit_id"], x["rule_id"]) for x in j_ser_raw["items"]] == expected_pairs
        assert [(x["visit_id"], x["rule_id"]) for x in j_par_raw["items"]] == expected_pairs
        assert [(x["record_ref"], x["rule_id"]) for x in j_ser["items"]] == [
            (x["record_ref"], x["rule_id"]) for x in j_par["items"]
        ]
        assert j_ser["summary"]["status_counts"] == j_par["summary"]["status_counts"]
        assert j_ser["summary"]["issue_records"] == j_par["summary"]["issue_records"]
        assert j_ser["summary"]["complete_record_count"] == j_par["summary"]["complete_record_count"]
        assert j_ser["summary"].get("history_issue_summaries") == j_par["summary"].get(
            "history_issue_summaries"
        )


# ---------------------------------------------------------------------------
# S05: 混批部分失败
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s05_mixed_batch_partial_failure(tmp_path: Path) -> None:
    """S05: 混批中 V1/V2 完整成功、V3 规则级技术错误，仅完整病例落 Canonical 信封，V3 显式部分失败。"""

    with _isolated_sqlite_env(tmp_path, db_name="s05.db") as env:
        refs = [
            CaseRef("HOSP-1", "P1", "V1"),
            CaseRef("HOSP-1", "P2", "V2"),
            CaseRef("HOSP-1", "P3", "V3"),
        ]
        rule_id = "LX0609-01-01-01"

        async def _eval(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            if vid == "V1":
                return {"evaluation_results": [_build_legal_customer_item(rule_id, refs[0], status="compliant")], "token_usage": {"total_tokens": 5}}
            if vid == "V2":
                return {"evaluation_results": [_build_legal_customer_item(rule_id, refs[1], status="non_compliant")], "token_usage": {"total_tokens": 5}}
            return {
                "evaluation_results": [_build_technical_error_item(rule_id, reason_code="execution_program_error")],
                "token_usage": {"total_tokens": 5},
            }

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records(refs), eval_fn=_eval, rule_ids=[rule_id]
        )
        _seed_formal_job(
            env,
            job_id="s05-mixed",
            record_refs=refs,
            rule_ids=[rule_id],
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s05-mixed", workspace=env.service, qc_service_provider=provider
        )

        job = env.service.get_batch_job(job_id="s05-mixed")
        assert job["status"] == "failed"
        assert job["summary"]["execution_status"] == "partial_failed"

        envelopes = _list_envelopes(env)
        assert {e["visit_id"] for e in envelopes} == {"V1", "V2"}

        owner_user = _user_dict("owner", "qc_manager", "HOSP-1")
        for ref in (refs[0], refs[1]):
            rref = keyed_ref("rec", ref.as_key(), hmac_key=HMAC_KEY)
            rec = _extract_response_data(
                await qc_sichuan.get_workspace_batch_job_record_result(
                    _fake_request("s05-ok"), "s05-mixed", rref, current_user=owner_user
                )
            )
            assert rec["state"] == "ready"
            assert rec["is_complete"] is True

        v3_rref = keyed_ref("rec", refs[2].as_key(), hmac_key=HMAC_KEY)
        v3_rec = _extract_response_data(
            await qc_sichuan.get_workspace_batch_job_record_result(
                _fake_request("s05-v3"), "s05-mixed", v3_rref, current_user=owner_user
            )
        )
        assert v3_rec["is_complete"] is False
        assert v3_rec["data_origin"] == "saved_partial_task"
        assert rule_id in (v3_rec.get("failed_rule_ids") or [])


# ---------------------------------------------------------------------------
# S06: 多轮自动恢复（J0 1/3 -> J1 2/3 -> J2 3/3 逐轮核验）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s06_multi_round_auto_recovery_round_by_round(tmp_path: Path) -> None:
    """S06: 多轮自动恢复逐轮核验 J0(1/3) -> J1(2/3) -> J2(3/3) 有效结果收敛、历史保留与零断链。"""

    with _isolated_sqlite_env(tmp_path, db_name="s06.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_ids = ["LX0609-01-01-01", "LX0609-06-01-04", "LX0609-06-01-05"]
        attempt_calls: List[tuple[str, ...]] = []
        round_snapshots: List[Dict[str, Any]] = []

        orig_complete = env.service.complete_batch_job

        def _spy_complete(*args, **kwargs):
            ok = orig_complete(*args, **kwargs)
            job_id = kwargs.get("job_id") or (args[0] if args else "")
            latest = env.service.build_latest_single_record_result_dto(
                institute_id=ref.institute_id,
                patient_id=ref.patient_id,
                visit_id=ref.visit_id,
                expected_rule_ids=rule_ids,
            )
            round_snapshots.append(
                {
                    "job_id": job_id,
                    "latest_item_rules": sorted(x["rule_id"] for x in latest.get("items", [])),
                    "latest_is_complete": latest.get("is_complete"),
                    "latest_failed_rules": sorted(latest.get("failed_rule_ids") or []),
                }
            )
            return ok

        env.monkeypatch.setattr(env.service, "complete_batch_job", _spy_complete)

        async def _eval(**kwargs):
            rids = tuple(kwargs["rule_ids"])
            attempt_calls.append(rids)
            call_idx = len(attempt_calls)
            out = []
            if "LX0609-01-01-01" in rids:
                out.append(
                    _build_legal_customer_item(
                        "LX0609-01-01-01",
                        ref,
                        status="non_compliant",
                        conclusion="J0-R1 确定超时",
                    )
                )
            if "LX0609-06-01-04" in rids:
                if call_idx == 1:
                    out.append(_build_technical_error_item("LX0609-06-01-04"))
                else:
                    out.append(
                        _build_legal_customer_item(
                            "LX0609-06-01-04",
                            ref,
                            status="data_gap",
                            conclusion="J1-R2 资料待核实",
                        )
                    )
            if "LX0609-06-01-05" in rids:
                if call_idx <= 2:
                    out.append(_build_technical_error_item("LX0609-06-01-05"))
                else:
                    out.append(_build_legal_customer_item("LX0609-06-01-05", ref, conclusion="J2-R3 恢复"))
            return {"evaluation_results": out, "token_usage": {"total_tokens": 10}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=rule_ids
        )
        _seed_formal_job(
            env,
            job_id="s06-root",
            record_refs=[ref],
            rule_ids=rule_ids,
            sample_pool_id="pool-s06",
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s06-root", workspace=env.service, qc_service_provider=provider
        )

        # 逐轮仅执行待补跑子集，绝不重跑已成功规则
        assert attempt_calls == [
            ("LX0609-01-01-01", "LX0609-06-01-04", "LX0609-06-01-05"),
            ("LX0609-06-01-04", "LX0609-06-01-05"),
            ("LX0609-06-01-05",),
        ]

        # 逐轮核验：J0 后 1/3 -> J1 后 2/3 -> J2 后 3/3
        assert len(round_snapshots) == 3
        assert round_snapshots[0]["latest_item_rules"] == ["LX0609-01-01-01"]
        assert round_snapshots[0]["latest_is_complete"] is False
        assert round_snapshots[1]["latest_item_rules"] == ["LX0609-01-01-01", "LX0609-06-01-04"]
        assert round_snapshots[1]["latest_is_complete"] is False
        assert round_snapshots[2]["latest_item_rules"] == sorted(rule_ids)
        assert round_snapshots[2]["latest_is_complete"] is True

        jobs = _list_jobs(env)
        assert len(jobs) == 3
        j0_row, j1_row, j2_row = jobs
        # 历史尝试原态保留
        assert j0_row["id"] == "s06-root" and j0_row["status"] == "failed"
        assert j1_row["status"] == "failed"
        assert j2_row["status"] == "completed"

        # 最终收敛 Canonical Envelope 落在 J2 且完整包含 3 条规则
        envelopes = _list_envelopes(env)
        j2_envs = [e for e in envelopes if e["job_id"] == j2_row["id"]]
        assert len(j2_envs) == 1
        assert j2_envs[0]["result_count"] == 3
        assert {it["rule_id"] for it in j2_envs[0]["items"]} == set(rule_ids)

        # 最新单病历读回、J2 详情与 CSV 导出全部拿到 3/3 完整有效结果
        latest_final = env.service.build_latest_single_record_result_dto(
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            expected_rule_ids=rule_ids,
        )
        assert latest_final["state"] == "ready"
        assert latest_final["is_complete"] is True
        assert {x["rule_id"] for x in latest_final["items"]} == set(rule_ids)

        j2_job = env.service.get_batch_job(job_id=j2_row["id"])
        assert j2_job["summary"]["execution_status"] == "completed"
        assert j2_job["summary"]["rule_count"] == 3
        assert j2_job["summary"]["customer_rule_count"] == 3
        assert j2_job["summary"]["execution_rule_count"] == 3
        assert j2_job["summary"]["executable_result_count"] == 3
        assert j2_job["summary"]["confirmed_issue_count"] == 1
        assert j2_job["summary"]["issue_records"] == 1
        assert j2_job["summary"]["data_quality_gap_count"] == 1
        assert j2_job["summary"]["status_counts"] == {
            "non_compliant": 1,
            "data_gap": 1,
            "compliant": 1,
        }
        assert j2_job["summary"]["result_status_counts"] == {
            "non_compliant": 1,
            "data_gap": 1,
            "compliant": 1,
        }
        j2_safe = project_customer_safe_batch_job(j2_job, hmac_key=HMAC_KEY)
        assert {x["rule_id"] for x in j2_safe["items"]} == set(rule_ids)
        assert j2_safe["summary"]["confirmed_issue_count"] == 1
        assert j2_safe["summary"]["customer_rule_count"] == 3
        assert j2_safe["summary"]["status_counts"] == {
            "non_compliant": 1,
            "data_gap": 1,
            "compliant": 1,
        }

        csv_rows = _parse_csv_detail_rows(env.service.export_batch_job_csv(job=j2_job).getvalue())
        assert len(csv_rows) == 3
        assert {r["质控点编码"] for r in csv_rows} == set(rule_ids)


# ---------------------------------------------------------------------------
# S07: 自动补跑耗尽
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s07_auto_retry_exhausted(tmp_path: Path) -> None:
    """S07: 自动补跑达到上限后终止，不死循环、不伪造完整信封、保留已成功有效项。"""

    with _isolated_sqlite_env(tmp_path, db_name="s07.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_ids = ["LX0609-01-01-01", "LX0609-06-01-05"]
        eval_calls: List[tuple[str, ...]] = []

        async def _eval(**kwargs):
            rids = tuple(kwargs["rule_ids"])
            eval_calls.append(rids)
            out = []
            if "LX0609-01-01-01" in rids:
                out.append(_build_legal_customer_item("LX0609-01-01-01", ref, conclusion="R1 成功"))
            if "LX0609-06-01-05" in rids:
                out.append(_build_technical_error_item("LX0609-06-01-05", reason_code="model_transport_error"))
            return {"evaluation_results": out, "token_usage": {"total_tokens": 5}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=rule_ids
        )
        _seed_formal_job(
            env,
            job_id="s07-exhaust",
            record_refs=[ref],
            rule_ids=rule_ids,
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s07-exhaust", workspace=env.service, qc_service_provider=provider
        )

        # 自动补跑必须有界停止（初始 1 轮 + 有限次自动补跑）
        assert 2 <= len(eval_calls) <= 5
        assert all("LX0609-01-01-01" not in call for call in eval_calls[1:])

        jobs = _list_jobs(env)
        assert all(j["status"] == "failed" for j in jobs)
        # 未补全病例绝不写入完整 Canonical Envelope
        assert _count_envelopes(env) == 0

        j0 = env.service.get_batch_job(job_id="s07-exhaust")
        auto_retry = (j0.get("summary") or {}).get("automatic_failed_rule_retry") or {}
        assert auto_retry.get("status") not in {"completed", "queued", "running"}

        latest = env.service.build_latest_single_record_result_dto(
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            expected_rule_ids=rule_ids,
        )
        assert latest["is_complete"] is False
        assert {x["rule_id"] for x in latest["items"]} == {"LX0609-01-01-01"}
        assert "LX0609-06-01-05" in (latest.get("failed_rule_ids") or [])


# ---------------------------------------------------------------------------
# S08: 手动补跑
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s08_manual_retry_recovers_to_complete(tmp_path: Path) -> None:
    """S08: 非自动重试错误在人工点击手动补跑后，新任务仅跑失败规则并收敛为完整 2/2 结果。"""

    with _isolated_sqlite_env(tmp_path, db_name="s08.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_ids = ["LX0609-01-01-01", "LX0609-06-01-05"]
        phase = {"round": 1}
        executed_rules: List[tuple[str, ...]] = []

        async def _eval(**kwargs):
            rids = tuple(kwargs["rule_ids"])
            executed_rules.append(rids)
            out = []
            if "LX0609-01-01-01" in rids:
                out.append(_build_legal_customer_item("LX0609-01-01-01", ref, conclusion="R1 首次通过"))
            if "LX0609-06-01-05" in rids:
                if phase["round"] == 1:
                    out.append(_build_technical_error_item("LX0609-06-01-05", reason_code="execution_program_error"))
                else:
                    out.append(_build_legal_customer_item("LX0609-06-01-05", ref, conclusion="R2 手动补跑通过"))
            return {"evaluation_results": out, "token_usage": {"total_tokens": 5}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=rule_ids
        )
        _seed_formal_job(
            env,
            job_id="s08-root",
            record_refs=[ref],
            rule_ids=rule_ids,
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s08-root", workspace=env.service, qc_service_provider=provider
        )
        assert len(executed_rules) == 1
        assert _count_envelopes(env) == 0

        phase["round"] = 2
        retry_job = env.service.retry_batch_job(job_id="s08-root", created_by="owner")
        assert retry_job["id"] != "s08-root"
        assert retry_job["filters"]["rule_ids"] == ["LX0609-06-01-05"]

        await batch_worker.run_sichuan_workspace_batch_job(
            retry_job["id"], workspace=env.service, qc_service_provider=provider
        )
        assert executed_rules == [
            ("LX0609-01-01-01", "LX0609-06-01-05"),
            ("LX0609-06-01-05",),
        ]

        j0 = env.service.get_batch_job(job_id="s08-root")
        j1 = env.service.get_batch_job(job_id=retry_job["id"])
        assert j0["status"] == "failed"
        assert j1["status"] == "completed"

        latest = env.service.build_latest_single_record_result_dto(
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            expected_rule_ids=rule_ids,
        )
        assert latest["is_complete"] is True
        assert {x["rule_id"] for x in latest["items"]} == set(rule_ids)


# ---------------------------------------------------------------------------
# S09: 旧同 ID 重试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s09_legacy_same_id_retry(tmp_path: Path) -> None:
    """S09: 非 LX0609 旧任务沿用同 ID 原地重试，且完成后合并保留原成功项。"""

    with _isolated_sqlite_env(tmp_path, db_name="s09.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        now = datetime.now(timezone.utc)
        legacy_filters = {
            "rule_set_key": "sample_programmatic_v1",
            "rule_set_version": "1.0",
            "rule_ids": ["LX0609-01-01-01", "LX0609-06-01-05"],
            "record_refs": [ref.as_dict()],
            "validation_mode": "programmatic",
        }
        with env.SessionLocal.begin() as session:
            session.execute(
                env.service._batch_job_table.insert().values(
                    id="s09-legacy",
                    draft_id="sichuan-rule-library",
                    created_by="owner",
                    scene="running",
                    status="failed",
                    rule_code="SC",
                    rule_name="旧同ID重试",
                    scope="running",
                    job_kind="leaf",
                    total_records=1,
                    record_ids_json=json.dumps(["V1"]),
                    filters_json=json.dumps(legacy_filters),
                    summary_json=json.dumps({"execution_status": "partial_failed"}),
                    items_json=json.dumps(
                        [
                            {
                                "rule_id": "LX0609-01-01-01",
                                "visit_id": "V1",
                                "record_id": "V1",
                                **ref.as_dict(),
                                "status": "compliant",
                                "conclusion": "旧首轮成功项",
                            }
                        ],
                        ensure_ascii=False,
                    ),
                    failed_records_json=json.dumps(
                        [
                            {
                                **ref.as_dict(),
                                "record_id": "V1",
                                "record_key": ref.as_key(),
                                "rule_id": "LX0609-06-01-05",
                                "error_phase": "result_status",
                                "reason_code": "model_transport_error",
                            }
                        ]
                    ),
                    created_at=now,
                    updated_at=now,
                )
            )

        retried = env.service.retry_batch_job(job_id="s09-legacy", created_by="owner")
        assert retried["id"] == "s09-legacy"
        assert retried["status"] == "queued"
        assert "failed_rule_retry" in retried["filters"]
        assert not (retried["filters"].get("retry_lineage") or {}).get("source_job_id")

        attempt = env.service.mark_batch_job_running(job_id="s09-legacy")
        assert attempt
        ok = env.service.complete_batch_job(
            job_id="s09-legacy",
            attempt_filters_json=attempt if isinstance(attempt, str) else None,
            summary={"execution_status": "completed", "total_records": 1, "success_count": 1},
            items=[
                _build_legal_customer_item("LX0609-01-01-01", ref, status="compliant", conclusion="旧首轮成功项"),
                _build_legal_customer_item("LX0609-06-01-05", ref, status="compliant", conclusion="补跑恢复项"),
            ],
            failed_records=[],
        )
        assert ok is not False
        finished = env.service.get_batch_job(job_id="s09-legacy")
        assert finished["status"] == "completed"
        assert {it["rule_id"] for it in finished["items"]} == {"LX0609-01-01-01", "LX0609-06-01-05"}


# ---------------------------------------------------------------------------
# S10: 独立新 ID 补跑
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s10_independent_new_id_retry_and_idempotency(tmp_path: Path) -> None:
    """S10: 正式 LX0609 补跑生成独立新任务 ID，持久化根范围血缘，且重复触发幂等复用。"""

    with _isolated_sqlite_env(tmp_path, db_name="s10.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_ids = ["LX0609-01-01-01", "LX0609-06-01-05"]
        now = datetime.now(timezone.utc)
        filters = {
            "rule_set_key": RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
            "rule_ids": list(rule_ids),
            "scoped_customer_rule_ids": list(rule_ids),
            "record_refs": [ref.as_dict()],
            "validation_mode": "programmatic",
            "record_evaluation_snapshot": [
                {
                    **ref.as_dict(),
                    "record_key": ref.as_key(),
                    "record_id": "V1",
                    "clinical_material_policy": CLINICAL_MATERIAL_POLICY_VERSION,
                    "record_scene": "running",
                    "evaluation_basis": "task_frozen_date",
                    "evaluation_horizon": "2026-06-10",
                    "resolution_status": "resolved",
                }
            ],
        }
        with env.SessionLocal.begin() as session:
            session.execute(
                env.service._batch_job_table.insert().values(
                    id="s10-root",
                    draft_id="sichuan-rule-library",
                    created_by="owner",
                    scene="running",
                    status="failed",
                    rule_code="LX0609",
                    rule_name="独立新ID补跑",
                    scope="running",
                    job_kind="leaf",
                    total_records=1,
                    record_ids_json=json.dumps(["V1"]),
                    filters_json=json.dumps(filters),
                    summary_json=json.dumps({"execution_status": "partial_failed"}),
                    items_json=json.dumps([_build_legal_customer_item("LX0609-01-01-01", ref)]),
                    failed_records_json=json.dumps(
                        [
                            {
                                **ref.as_dict(),
                                "record_id": "V1",
                                "record_key": ref.as_key(),
                                "rule_id": "LX0609-06-01-05",
                                "error_phase": "result_status",
                                "reason_code": "model_transport_error",
                            }
                        ]
                    ),
                    created_at=now,
                    updated_at=now,
                )
            )

        retry1 = env.service.retry_batch_job(job_id="s10-root", created_by="owner")
        retry2 = env.service.retry_batch_job(job_id="s10-root", created_by="owner")

        assert retry1["id"] != "s10-root"
        assert retry1["filters"]["rule_ids"] == ["LX0609-06-01-05"]
        lineage = retry1["filters"].get("retry_lineage") or {}
        assert lineage.get("root_job_id") == "s10-root"
        assert lineage.get("source_job_id") == "s10-root"
        assert lineage.get("original_rule_ids") == rule_ids
        assert lineage.get("original_record_refs") == [ref.as_dict()]

        assert retry2["id"] == retry1["id"]
        assert retry2.get("idempotency_reused") is True

        j0_after = env.service.get_batch_job(job_id="s10-root")
        assert j0_after["status"] == "failed"
        assert len(j0_after["items"]) == 1


# ---------------------------------------------------------------------------
# S11: 增量进度写入竞态（确定性 Barrier/Event，>=10 轮）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s11_incremental_progress_write_race_deterministic_10plus_rounds(tmp_path: Path) -> None:
    """S11: 用 asyncio.Event + threading.Barrier 确定性构造并发进度写竞态，重复 12 轮零丢失、异常不静默。"""

    rounds = 12
    assert rounds >= 10

    # 子测试 A：12 轮确定性竞态 —— flush_now(不可合并) 与 write_sync_serialized 抢占绝不丢弃 flush_now
    for round_idx in range(rounds):
        written_steps: List[int] = []
        sync_started = threading.Event()
        barrier = threading.Barrier(2, timeout=5.0)
        call_counter = {"n": 0}
        lock = threading.Lock()

        def _record_write(**kwargs):
            step = int(kwargs["processed_records"])
            with lock:
                written_steps.append(step)
            return {"status": "running", "processed_records": step}

        writer = _OrderedAsyncProgressWriter(
            job_id=f"s11-race-{round_idx}",
            write_fn=_record_write,
            offload_to_thread=True,
        )
        # 先塞入可合并预览，再立即入队不可丢失的 flush_now，同时线程侧竞争调用 write_sync_serialized
        writer.submit({"processed_records": 1}, coalesce=True)
        flush_task = asyncio.create_task(writer.flush_now({"processed_records": 100 + round_idx}))

        def _sync_racer():
            barrier.wait()
            sync_started.set()
            return writer.write_sync_serialized({"processed_records": 900 + round_idx})

        racer_thread = threading.Thread(target=_sync_racer, daemon=True)
        racer_thread.start()
        barrier.wait()
        flush_res = await flush_task
        racer_thread.join(timeout=5.0)
        assert not racer_thread.is_alive()
        assert sync_started.is_set()
        await writer.close_and_drain(drop_pending=False)

        assert flush_res is not None, f"第 {round_idx + 1} 轮 flush_now 被错误吞掉返回 None"
        assert (100 + round_idx) in written_steps, f"第 {round_idx + 1} 轮 flush_now 写入丢失: {written_steps}"
        assert (900 + round_idx) in written_steps, f"第 {round_idx + 1} 轮 sync 写入丢失: {written_steps}"
        call_counter["n"] += 1

    # 子测试 A2（P1-QA-1 回归）：事件循环线程中已有待执行 flush_now(10) 时，write_sync_serialized(99) 不得插队反序覆盖，
    # 且队尾被合并项的 on_complete 回调与字段必须完整串联保留。
    fifo_steps: List[int] = []
    callback_events: List[str] = []
    fifo_writer = _OrderedAsyncProgressWriter(
        job_id="s11-fifo-order",
        write_fn=lambda **kw: (fifo_steps.append(int(kw["processed_records"])), {"status": "running"})[1],
        offload_to_thread=True,
    )
    fifo_flush = asyncio.create_task(fifo_writer.flush_now({"processed_records": 10}))
    while fifo_writer._seq < 1:
        await asyncio.sleep(0)
    fifo_writer.submit(
        {"processed_records": 50},
        coalesce=True,
        on_complete=lambda _res: callback_events.append("cb1"),
    )
    fifo_writer.write_sync_serialized(
        {"processed_records": 99},
        on_complete=lambda _res: callback_events.append("cb2"),
    )
    fifo_res = await fifo_flush
    await fifo_writer.close_and_drain(drop_pending=False)
    assert fifo_res == {"status": "running"}
    assert fifo_steps == [10, 99], f"write_sync_serialized 插队导致旧 flush_now 反序覆盖: {fifo_steps}"
    assert callback_events == ["cb1", "cb2"], f"被合并队尾项的 on_complete 回调丢失或乱序: {callback_events}"

    # 子测试 B：异步写入异常必须回传到 flush_now 等待方，绝不静默吞掉
    def _failing_write(**_kwargs):
        raise RuntimeError("simulated_progress_write_error")

    fail_writer = _OrderedAsyncProgressWriter(
        job_id="s11-fail-prop",
        write_fn=_failing_write,
        offload_to_thread=True,
    )
    with pytest.raises(RuntimeError, match="simulated_progress_write_error"):
        await fail_writer.flush_now({"processed_records": 1})
    await fail_writer.close_and_drain(drop_pending=True)

    # 子测试 C：真实 SQLite + 4 病例并行用 asyncio.Event 同时完成写回
    with _isolated_sqlite_env(tmp_path, db_name="s11.db") as env:
        refs = [CaseRef("HOSP-1", f"P{i}", f"V{i}") for i in range(1, 5)]
        rule_id = "LX0609-01-01-01"
        arrived = 0
        all_ready = asyncio.Event()

        async def _eval(**kwargs):
            nonlocal arrived
            vid = kwargs["bundle"]["visit_id"]
            ref = next(r for r in refs if r.visit_id == vid)
            arrived += 1
            if arrived == len(refs):
                all_ready.set()
            await all_ready.wait()
            return {"evaluation_results": [_build_legal_customer_item(rule_id, ref)], "token_usage": {"total_tokens": 4}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records(refs), eval_fn=_eval, rule_ids=[rule_id], max_parallel_records=4
        )
        _seed_formal_job(
            env,
            job_id="s11-concurrent",
            record_refs=refs,
            rule_ids=[rule_id],
            run_mode="parallel",
            sample_pool_id="pool-s11",
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s11-concurrent", workspace=env.service, qc_service_provider=provider
        )
        job = env.service.get_batch_job(job_id="s11-concurrent")
        assert job["status"] == "completed"
        assert job["summary"]["progress"]["processed_records"] == 4
        assert len(job["items"]) == 4
        assert _count_envelopes(env) == 4


# ---------------------------------------------------------------------------
# S12: 执行中取消 & S13: 取消后迟到结果
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s12_cancel_during_execution(tmp_path: Path) -> None:
    """S12: 执行中取消任务后，后续病例不再评估，终态为 canceled，零信封零通知。"""

    with _isolated_sqlite_env(tmp_path, db_name="s12.db") as env:
        refs = [CaseRef("HOSP-1", "P1", "V1"), CaseRef("HOSP-1", "P2", "V2")]
        rule_id = "LX0609-01-01-01"
        evaluated: List[str] = []

        async def _eval(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            evaluated.append(vid)
            if vid == "V1":
                canceled = env.service.cancel_batch_job(job_id="s12-cancel", created_by="owner")
                assert canceled is not None
                return {"evaluation_results": [_build_legal_customer_item(rule_id, refs[0])], "token_usage": {"total_tokens": 0}}
            return {"evaluation_results": [_build_legal_customer_item(rule_id, refs[1])], "token_usage": {"total_tokens": 0}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records(refs), eval_fn=_eval, rule_ids=[rule_id]
        )
        _seed_formal_job(
            env,
            job_id="s12-cancel",
            record_refs=refs,
            rule_ids=[rule_id],
            run_mode="serial",
            sample_pool_id="pool-s12",
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s12-cancel", workspace=env.service, qc_service_provider=provider
        )

        assert evaluated == ["V1"]
        job = env.service.get_batch_job(job_id="s12-cancel")
        assert job["status"] == "canceled"
        assert _count_envelopes(env) == 0
        assert env.notifications.list("owner")["total"] == 0


@pytest.mark.asyncio
async def test_s13_late_writes_after_cancel_rejected(tmp_path: Path) -> None:
    """S13: 取消后持旧 attempt_filters_json 的迟到进度/完成/失败写入均被拒绝，不污染终态与信封。"""

    with _isolated_sqlite_env(tmp_path, db_name="s13.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_id = "LX0609-01-01-01"
        _seed_formal_job(env, job_id="s13-late", record_refs=[ref], rule_ids=[rule_id])

        attempt = env.service.mark_batch_job_running(job_id="s13-late")
        assert isinstance(attempt, str)
        env.service.cancel_batch_job(job_id="s13-late", created_by="owner")

        late_progress = env.service.update_batch_job_progress(
            job_id="s13-late",
            attempt_filters_json=attempt,
            step_key="run",
            rule_index=1,
            rule_count=1,
            processed_records=1,
            total_records=1,
        )
        late_complete = env.service.complete_batch_job(
            job_id="s13-late",
            attempt_filters_json=attempt,
            summary={"execution_status": "completed", "total_records": 1, "success_count": 1},
            items=[_build_legal_customer_item(rule_id, ref)],
            failed_records=[],
        )
        late_fail = env.service.fail_batch_job(
            job_id="s13-late",
            attempt_filters_json=attempt,
            error_message="late error",
        )

        assert late_progress is None or (
            isinstance(late_progress, dict) and late_progress.get("status") == "canceled"
        )
        assert late_complete is False
        assert late_fail in (None, False)
        job = env.service.get_batch_job(job_id="s13-late")
        assert job["status"] == "canceled"
        assert (job.get("summary") or {}).get("progress", {}).get("processed_records", 0) == 0
        assert _count_envelopes(env) == 0
        assert env.notifications.list("owner")["total"] == 0


# ---------------------------------------------------------------------------
# S14: 重复消息/重复投递
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s14_duplicate_message_and_redelivery_idempotency(tmp_path: Path) -> None:
    """S14: 真实 SQLite + BatchConsumer + Worker 下重复消息与 ACK 断连重投仅有效执行一次，无重复信封/通知。"""

    with _isolated_sqlite_env(tmp_path, db_name="s14.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_id = "LX0609-01-01-01"
        eval_count = 0
        eval_started = asyncio.Event()
        release_eval = asyncio.Event()

        async def _eval(**_kwargs):
            nonlocal eval_count
            eval_count += 1
            eval_started.set()
            await release_eval.wait()
            return {"evaluation_results": [_build_legal_customer_item(rule_id, ref)], "token_usage": {"total_tokens": 5}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=[rule_id]
        )
        dup_job_id = str(uuid.uuid4())
        _seed_formal_job(
            env,
            job_id=dup_job_id,
            record_refs=[ref],
            rule_ids=[rule_id],
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )

        class _SqliteDispatchRepo:
            def __init__(self) -> None:
                self.dispatch = SimpleNamespace(
                    generation=1,
                    mode="rabbitmq",
                    recovery_kind=None,
                    failure_count=0,
                    failure_budget=2,
                    last_failure_code=None,
                )

            def get_dispatch(self, _job_id: str):
                return self.dispatch

            def get_job_status(self, job_id: str) -> Optional[str]:
                j = env.service.get_batch_job(job_id=job_id)
                return str(j["status"]) if j else None

            def record_terminal_failure(self, _job_id: str, _generation: int, *, error_code: str) -> bool:
                return False

        class _Delivery:
            def __init__(self, body: bytes, *, ack_error: Optional[Exception] = None) -> None:
                self.body = body
                self.acked = False
                self.rejected = False
                self._ack_error = ack_error

            async def ack(self) -> None:
                if self._ack_error is not None:
                    raise self._ack_error
                self.acked = True

            async def reject(self, *, requeue: bool = False) -> None:
                self.rejected = True

        repo = _SqliteDispatchRepo()
        msg = BatchDispatchEnvelope(
            schema_version=1,
            message_id=str(uuid.uuid4()),
            job_id=dup_job_id,
            generation=1,
        )

        async def _exec(envelope: BatchDispatchEnvelope) -> None:
            await batch_worker.run_sichuan_workspace_batch_job(
                envelope.job_id, workspace=env.service, qc_service_provider=provider
            )

        consumer1 = BatchConsumer(repository=repo, execute_job=_exec)
        consumer2 = BatchConsumer(repository=repo, execute_job=_exec)

        d1 = _Delivery(msg.to_bytes(), ack_error=ConnectionError("channel dropped before ack"))
        d2 = _Delivery(msg.to_bytes())

        t1 = asyncio.create_task(consumer1.handle_delivery(d1))
        await eval_started.wait()
        # 此时任务已在 SQLite 中进入 running，重复投递必须延迟不重跑
        with pytest.raises(DeliveryDeferred):
            await consumer2.handle_delivery(d2)
        assert d2.acked is False

        release_eval.set()
        with pytest.raises(ConnectionError):
            await t1

        # ACK 断连后的重投：任务已 completed，安全 ACK 绝不重复执行
        d3 = _Delivery(msg.to_bytes())
        decision = await consumer2.handle_delivery(d3)
        assert decision == ConsumerDecision.ACK_TERMINAL
        assert d3.acked is True

        # 直接重复调用 worker 也不重跑
        await batch_worker.run_sichuan_workspace_batch_job(
            dup_job_id, workspace=env.service, qc_service_provider=provider
        )
        assert eval_count == 1
        assert _count_envelopes(env) == 1
        assert env.notifications.list("owner")["total"] == 1


# ---------------------------------------------------------------------------
# S15: 同病例不同任务
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s15_same_case_distinct_jobs_isolated(tmp_path: Path) -> None:
    """S15: 同病例先后执行任务 A 与任务 B，按任务读回严格隔离，最新读回指向任务 B。"""

    with _isolated_sqlite_env(tmp_path, db_name="s15.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_id = "LX0609-01-01-01"
        current_label = {"text": "任务A结论", "status": "non_compliant"}

        async def _eval(**_kwargs):
            return {
                "evaluation_results": [
                    _build_legal_customer_item(
                        rule_id,
                        ref,
                        status=current_label["status"],
                        conclusion=current_label["text"],
                    )
                ],
                "token_usage": {"total_tokens": 5},
            }

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=[rule_id]
        )
        _seed_formal_job(
            env,
            job_id="s15-job-a",
            record_refs=[ref],
            rule_ids=[rule_id],
            qc_service_stub=qc_stub,
            task_settings=task_settings,
            created_at=datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc),
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s15-job-a", workspace=env.service, qc_service_provider=provider
        )

        current_label.update({"text": "任务B结论", "status": "compliant"})
        _seed_formal_job(
            env,
            job_id="s15-job-b",
            record_refs=[ref],
            rule_ids=[rule_id],
            qc_service_stub=qc_stub,
            task_settings=task_settings,
            created_at=datetime(2026, 6, 2, 9, 0, tzinfo=timezone.utc),
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s15-job-b", workspace=env.service, qc_service_provider=provider
        )

        assert _count_envelopes(env) == 2
        owner_user = _user_dict("owner", "qc_manager", "HOSP-1")
        rref = keyed_ref("rec", ref.as_key(), hmac_key=HMAC_KEY)

        res_a = _extract_response_data(
            await qc_sichuan.get_workspace_batch_job_record_result(
                _fake_request("s15-a"), "s15-job-a", rref, current_user=owner_user
            )
        )
        res_b = _extract_response_data(
            await qc_sichuan.get_workspace_batch_job_record_result(
                _fake_request("s15-b"), "s15-job-b", rref, current_user=owner_user
            )
        )
        assert res_a["items"][0]["conclusion"] == "任务A结论"
        assert res_a["items"][0]["status"] == "non_compliant"
        assert res_b["items"][0]["conclusion"] == "任务B结论"
        assert res_b["items"][0]["status"] == "compliant"

        latest = env.service.build_latest_single_record_result_dto(
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            expected_rule_ids=[rule_id],
        )
        assert latest["job_id"] == "s15-job-b"
        assert latest["items"][0]["conclusion"] == "任务B结论"


# ---------------------------------------------------------------------------
# S16: 不同冻结材料不可混合（冲突显式拒绝）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s16_mismatched_frozen_materials_explicitly_rejected(tmp_path: Path) -> None:
    """S16: 同血缘补跑若冻结材料/快照哈希/版本/场景/归属或规则范围冲突，必须显式拒绝合并，严禁静默混拼。"""

    with _isolated_sqlite_env(tmp_path, db_name="s16.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_ids = ["LX0609-01-01-01", "LX0609-06-01-05"]

        # 构造根任务 J0（冻结 horizon=2026-06-10），已成功 01-01-01、失败 06-01-05
        _seed_formal_job(
            env,
            job_id="s16-root",
            record_refs=[ref],
            rule_ids=rule_ids,
            extra_filters={
                "material_job_id": "mat-frozen-A",
                "record_evaluation_snapshot": [
                    {
                        **ref.as_dict(),
                        "record_key": ref.as_key(),
                        "record_id": "V1",
                        "clinical_material_policy": CLINICAL_MATERIAL_POLICY_VERSION,
                        "record_scene": "running",
                        "evaluation_basis": "task_frozen_date",
                        "evaluation_horizon": "2026-06-10",
                        "resolution_status": "resolved",
                    }
                ],
            },
        )
        a0 = env.service.mark_batch_job_running(job_id="s16-root")
        env.service.complete_batch_job(
            job_id="s16-root",
            attempt_filters_json=a0,
            summary={
                "execution_status": "partial_failed",
                "total_records": 1,
                "success_count": 0,
                "failed_count": 1,
                "completed_rule_count": 1,
                "failed_rule_count": 1,
            },
            items=[_build_legal_customer_item("LX0609-01-01-01", ref)],
            failed_records=[
                {
                    **ref.as_dict(),
                    "record_id": "V1",
                    "record_key": ref.as_key(),
                    "rule_id": "LX0609-06-01-05",
                    "error_phase": "result_status",
                    "reason_code": "model_transport_error",
                }
            ],
        )

        # 构造篡改/冲突冻结材料的子补跑任务 J1（不同 material_job_id + 不同 evaluation_horizon）
        _seed_formal_job(
            env,
            job_id="s16-conflict-child",
            record_refs=[ref],
            rule_ids=["LX0609-06-01-05"],
            extra_filters={
                "material_job_id": "mat-frozen-B-CONFLICT",
                "record_evaluation_snapshot": [
                    {
                        **ref.as_dict(),
                        "record_key": ref.as_key(),
                        "record_id": "V1",
                        "clinical_material_policy": CLINICAL_MATERIAL_POLICY_VERSION,
                        "record_scene": "running",
                        "evaluation_basis": "task_frozen_date",
                        "evaluation_horizon": "2026-07-01",
                        "resolution_status": "resolved",
                    }
                ],
                "retry_lineage": {
                    "root_job_id": "s16-root",
                    "source_job_id": "s16-root",
                    "attempt_number": 2,
                    "original_rule_ids": list(rule_ids),
                    "original_record_refs": [ref.as_dict()],
                    "original_rule_set_version": RULE_SET_VERSION,
                    "original_scene": "running",
                },
            },
        )

        # 验证唯一权威账本模块存在且显式拒绝不同冻结材料合并
        from app.services.qc_workspace import effective_result_ledger

        a1 = env.service.mark_batch_job_running(job_id="s16-conflict-child")
        with pytest.raises(ValueError):
            env.service.complete_batch_job(
                job_id="s16-conflict-child",
                attempt_filters_json=a1,
                summary={"execution_status": "completed", "total_records": 1, "success_count": 1},
                items=[_build_legal_customer_item("LX0609-06-01-05", ref)],
                failed_records=[],
            )
        # 冲突被拒绝后，绝不产生伪造的 2/2 混合 Canonical Envelope
        assert _count_envelopes(env) == 0
        assert effective_result_ledger is not None


# ---------------------------------------------------------------------------
# S17: 异常后完整病例读回（A 正常读回、B 明确失败）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s17_exception_preserves_complete_case_readback(tmp_path: Path) -> None:
    """S17: 病例 A 正常完成、病例 B 抛 evaluate_document 异常时，A 正常读回且 B 明确失败不无限补跑。"""

    with _isolated_sqlite_env(tmp_path, db_name="s17.db") as env:
        ref_a = CaseRef("HOSP-1", "PA", "VA")
        ref_b = CaseRef("HOSP-1", "PB", "VB")
        rule_id = "LX0609-01-01-01"
        eval_visits: List[str] = []

        async def _eval(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            eval_visits.append(vid)
            if vid == "VA":
                return {
                    "evaluation_results": [_build_legal_customer_item(rule_id, ref_a, conclusion="病例A正常完成")],
                    "token_usage": {"total_tokens": 5},
                }
            raise RuntimeError("simulated evaluate_document crash on VB")

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref_a, ref_b]), eval_fn=_eval, rule_ids=[rule_id]
        )
        _seed_formal_job(
            env,
            job_id="s17-exc",
            record_refs=[ref_a, ref_b],
            rule_ids=[rule_id],
            run_mode="serial",
            sample_pool_id="pool-s17",
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s17-exc", workspace=env.service, qc_service_provider=provider
        )

        # evaluate_document 保持不可自动重试，不陷入补跑死循环
        assert eval_visits == ["VA", "VB"]

        job = env.service.get_batch_job(job_id="s17-exc")
        assert job["status"] == "failed"
        assert job["summary"]["execution_status"] == "partial_failed"
        assert isinstance(job["summary"].get("rule_results"), list)

        # 仅完整病例 A 写入 Canonical Envelope，B 绝不冒充完整信封
        envelopes = _list_envelopes(env)
        assert [e["visit_id"] for e in envelopes] == ["VA"]

        owner_user = _user_dict("owner", "qc_manager", "HOSP-1")
        rref_a = keyed_ref("rec", ref_a.as_key(), hmac_key=HMAC_KEY)
        rref_b = keyed_ref("rec", ref_b.as_key(), hmac_key=HMAC_KEY)

        read_a = _extract_response_data(
            await qc_sichuan.get_workspace_batch_job_record_result(
                _fake_request("s17-a"), "s17-exc", rref_a, current_user=owner_user
            )
        )
        assert read_a["state"] == "ready"
        assert read_a["is_complete"] is True
        assert read_a["items"][0]["conclusion"] == "病例A正常完成"

        latest_a = env.service.build_latest_single_record_result_dto(
            institute_id=ref_a.institute_id,
            patient_id=ref_a.patient_id,
            visit_id=ref_a.visit_id,
            expected_rule_ids=[rule_id],
        )
        assert latest_a["state"] == "ready"
        assert latest_a["is_complete"] is True

        read_b = _extract_response_data(
            await qc_sichuan.get_workspace_batch_job_record_result(
                _fake_request("s17-b"), "s17-exc", rref_b, current_user=owner_user
            )
        )
        assert read_b["is_complete"] is False
        failed_b = [f for f in (job.get("failed_records") or []) if f.get("visit_id") == "VB"]
        assert len(failed_b) == 1
        assert failed_b[0].get("error_phase") == "evaluate_document"


# ---------------------------------------------------------------------------
# S18: 通知写入失败（主结果保留+可追踪+幂等恢复，以及主事务提交失败整事务回滚）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s18_notification_failure_isolated_and_main_tx_rollback(tmp_path: Path) -> None:
    """S18: 通知插入失败仅回滚保存点、主结果保留且可幂等恢复；主事务提交失败则整事务原子回滚。"""

    with _isolated_sqlite_env(tmp_path, db_name="s18.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_id = "LX0609-01-01-01"

        async def _eval(**_kwargs):
            return {"evaluation_results": [_build_legal_customer_item(rule_id, ref)], "token_usage": {"total_tokens": 5}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=[rule_id]
        )

        # Part A: 通知写入失败 -> 保存点回滚，主结果与 Canonical 信封保留提交，可追踪且可幂等恢复
        _seed_formal_job(
            env,
            job_id="s18-notif-fail",
            record_refs=[ref],
            rule_ids=[rule_id],
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )

        def _fail_notif(*_args):
            raise RuntimeError("simulated_notification_insert_failure")

        sa.event.listen(Notification, "before_insert", _fail_notif)
        try:
            await batch_worker.run_sichuan_workspace_batch_job(
                "s18-notif-fail", workspace=env.service, qc_service_provider=provider
            )
        finally:
            sa.event.remove(Notification, "before_insert", _fail_notif)

        job_a = env.service.get_batch_job(job_id="s18-notif-fail")
        assert job_a["status"] == "completed"
        assert _count_envelopes(env) == 1
        assert env.notifications.list("owner")["total"] == 0

        delivery = (job_a.get("summary") or {}).get("notification_delivery") or {}
        assert delivery.get("status") == "failed"
        assert delivery.get("reason_code") == "notification_write_failed"
        assert delivery.get("retryable") is True

        # 幂等恢复通知
        recovered1 = env.service.retry_pending_result_ready_notification(job_id="s18-notif-fail")
        assert recovered1 is True
        assert env.notifications.list("owner")["total"] == 1
        job_after_recover = env.service.get_batch_job(job_id="s18-notif-fail")
        assert (job_after_recover["summary"].get("notification_delivery") or {}).get("status") == "delivered"

        # 再次调用幂等，不产生重复通知
        env.service.retry_pending_result_ready_notification(job_id="s18-notif-fail")
        assert env.notifications.list("owner")["total"] == 1

        # Part B: 主事务提交失败 -> 任务状态、Canonical 信封、通知整事务全部回滚
        _seed_formal_job(
            env,
            job_id="s18-main-rollback",
            record_refs=[ref],
            rule_ids=[rule_id],
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        attempt_b = env.service.mark_batch_job_running(job_id="s18-main-rollback")
        assert isinstance(attempt_b, str)

        orig_session_cls = env.SessionLocal

        class _FailingCommitSession:
            def __init__(self) -> None:
                self._inner = orig_session_cls()

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self._inner.rollback()
                self._inner.close()
                return False

            def commit(self):
                raise RuntimeError("simulated_main_commit_failure")

            def __getattr__(self, name):
                return getattr(self._inner, name)

        env.monkeypatch.setattr(workspace_mod, "_session", lambda: _FailingCommitSession())
        try:
            with pytest.raises(RuntimeError, match="simulated_main_commit_failure"):
                env.service.complete_batch_job(
                    job_id="s18-main-rollback",
                    attempt_filters_json=attempt_b,
                    summary={"execution_status": "completed", "total_records": 1, "success_count": 1},
                    items=[_build_legal_customer_item(rule_id, ref)],
                    failed_records=[],
                )
        finally:
            env.monkeypatch.setattr(workspace_mod, "_session", orig_session_cls)

        job_b = env.service.get_batch_job(job_id="s18-main-rollback")
        assert job_b["status"] == "running"
        assert [e for e in _list_envelopes(env) if e["job_id"] == "s18-main-rollback"] == []
        assert env.notifications.list("owner")["total"] == 1  # 仅保留 Part A 的 1 条


# ---------------------------------------------------------------------------
# S19: 旧结果读取（旧版信封与历史尝试保留原态）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s19_legacy_envelope_and_historical_attempt_preserved(tmp_path: Path) -> None:
    """S19: 旧版信封（2025-old）与历史尝试 J0 保留原态，旧通知保持原 record_id 且仅在被替代交付后退出未读。"""

    with _isolated_sqlite_env(tmp_path, db_name="s19.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_id = "LX0609-01-01-01"

        # 写入旧版 2025-old 任务与信封（走真实保存路径落库，确保信封结构完整合法）
        old_ts = datetime(2025, 1, 1, 8, 0, tzinfo=timezone.utc)
        _seed_formal_job(
            env,
            job_id="s19-old-2025",
            record_refs=[ref],
            rule_ids=[rule_id],
            rule_set_version="2025-old",
            created_at=old_ts,
        )
        old_attempt = env.service.mark_batch_job_running(job_id="s19-old-2025")
        assert isinstance(old_attempt, str)
        assert (
            env.service.complete_batch_job(
                job_id="s19-old-2025",
                attempt_filters_json=old_attempt,
                summary={"execution_status": "completed", "total_records": 1, "success_count": 1},
                items=[_build_legal_customer_item(rule_id, ref, conclusion="2025旧版结论")],
                failed_records=[],
            )
            is True
        )
        # 清理旧版历史任务生成的通知，便于后文精确验证当前 2026 轮次与补跑通知状态
        with env.SessionLocal.begin() as session:
            session.execute(sa.delete(Notification))

        # 新版本 2026-06-09：J0（V1 成功、V2 失败 -> partial_failed，发 J0 通知）-> J1（V2 恢复 -> completed，旧通知退出未读但保留原 record_id）
        ref2 = CaseRef("HOSP-1", "P2", "V2")
        phase = {"round": 1}

        async def _eval(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            if vid == "V1":
                return {"evaluation_results": [_build_legal_customer_item(rule_id, ref, conclusion="2026新版首例核对通过。")], "token_usage": {"total_tokens": 5}}
            if phase["round"] == 1:
                return {"evaluation_results": [_build_technical_error_item(rule_id, reason_code="execution_program_error")], "token_usage": {"total_tokens": 5}}
            return {"evaluation_results": [_build_legal_customer_item(rule_id, ref2, conclusion="2026新版次例补跑恢复。")], "token_usage": {"total_tokens": 5}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref, ref2]), eval_fn=_eval, rule_ids=[rule_id]
        )
        _seed_formal_job(
            env,
            job_id="s19-curr-j0",
            record_refs=[ref, ref2],
            rule_ids=[rule_id],
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s19-curr-j0", workspace=env.service, qc_service_provider=provider
        )
        # J0 存在完整病例 V1 信封，应发出 J0 通知且未读
        notifs_after_j0 = env.notifications.list("owner")
        assert notifs_after_j0["total"] == 1
        assert notifs_after_j0["unread_count"] == 1

        # 手动补跑 J1 并完成
        phase["round"] = 2
        j1_meta = env.service.retry_batch_job(job_id="s19-curr-j0", created_by="owner")
        # 派生补跑尚未完成时，旧通知绝不提前退出未读
        assert env.notifications.list("owner")["unread_count"] == 1

        await batch_worker.run_sichuan_workspace_batch_job(
            j1_meta["id"], workspace=env.service, qc_service_provider=provider
        )

        # 旧版 2025-old 仍可按自身 job_id 读回原态，且不被当前 2026-06-09 最新读回混入
        old_job = env.service.get_batch_job(job_id="s19-old-2025")
        old_read = env.service.get_batch_job_luxian_0609_record_result(job=old_job, ref=ref, projection_key=HMAC_KEY)
        assert old_read["items"][0]["conclusion"] == "2025旧版结论"

        curr_latest = env.service.build_latest_single_record_result_dto(
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            rule_set_version=RULE_SET_VERSION,
            expected_rule_ids=[rule_id],
        )
        assert curr_latest["job_id"] != "s19-old-2025"
        assert curr_latest["items"][0]["conclusion"] == "2026新版首例核对通过。"

        # 历史尝试 J0 保留原态 failed
        j0_after = env.service.get_batch_job(job_id="s19-curr-j0")
        assert j0_after["status"] == "failed"

        # 通知校验：旧通知保持原始 record_id="s19-curr-j0" 且已退出未读，新通知归属 J1 且未读
        with env.SessionLocal() as session:
            notif_rows = session.execute(sa.select(Notification).order_by(Notification.created_at)).scalars().all()
        by_record = {row.record_id: row for row in notif_rows}
        assert "s19-curr-j0" in by_record
        assert j1_meta["id"] in by_record
        assert by_record["s19-curr-j0"].is_read is True
        assert by_record[j1_meta["id"]].is_read is False


# ---------------------------------------------------------------------------
# S20: 角色隔离（医生零缺口/零 data_quality_gap_records，管理员具名缺口）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s20_role_isolation_doctor_zero_gaps_admin_named_gaps(tmp_path: Path) -> None:
    """S20: 医生端零缺口/零 data_quality_gap_records/零结果就绪通知；管理员批详情与单病历均具名保留缺口。"""

    with _isolated_sqlite_env(tmp_path, db_name="s20.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_ids = ["LX0609-01-01-01", "LX0609-08-01-05"]

        async def _eval(**_kwargs):
            return {
                "evaluation_results": [
                    _build_legal_customer_item(
                        "LX0609-01-01-01",
                        ref,
                        status="data_gap",
                        conclusion="入院记录缺少主治医师签字与记录时间。",
                        extra={
                            "customer_conclusion": "",
                            "findings": "入院记录缺少主治医师签字与记录时间。",
                            "customer_message": "当前病例缺少可核对的病历资料",
                            "data_gap_details": [{"source_type": "admission_record", "reason": "缺少入院记录时间"}],
                            "missing_sources": ["admission_record"],
                            "missing_fields": ["admission_record.record_time"],
                            "required_document_types": ["入院记录"],
                        },
                    ),
                    _build_legal_customer_item(
                        "LX0609-08-01-05",
                        ref,
                        status="non_compliant",
                        conclusion="出院记录诊疗经过缺失明确违规。",
                    ),
                ],
                "token_usage": {"total_tokens": 10},
            }

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=rule_ids
        )
        _seed_formal_job(
            env,
            job_id="s20-roles",
            record_refs=[ref],
            rule_ids=rule_ids,
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s20-roles", workspace=env.service, qc_service_provider=provider
        )

        raw_job = env.service.get_batch_job(job_id="s20-roles")
        safe_job = project_customer_safe_batch_job(raw_job, hmac_key=HMAC_KEY)
        batch_admin = project_saved_result(safe_job, restricted=False)
        batch_doctor = project_saved_result(safe_job, restricted=True)

        single_raw = env.service.get_batch_job_luxian_0609_record_result(
            job=raw_job, ref=ref, projection_key=HMAC_KEY
        )
        single_admin = project_saved_result(single_raw, restricted=False, single_record=True)
        single_doctor = project_saved_result(single_raw, restricted=True, single_record=True)

        # 管理员端（批详情 + 单病历）具名保留缺口详情与具体 findings，不退化为泛化 customer_message
        admin_batch_gap = next(x for x in batch_admin["items"] if x["rule_id"] == "LX0609-01-01-01")
        admin_single_gap = next(x for x in single_admin["items"] if x["rule_id"] == "LX0609-01-01-01")
        for view in (admin_batch_gap, admin_single_gap):
            assert view["status"] == "data_gap"
            assert "入院记录缺少主治医师签字" in (view.get("conclusion") or view.get("findings") or "")
            assert view.get("data_gap_details")
            assert view.get("missing_sources") == ["admission_record"]
            assert view.get("missing_fields") == ["admission_record.record_time"]
            assert view.get("required_document_types") == ["入院记录"]

        # 医生端（批详情 + 单病历）：零 data_gap、零缺口计数、零缺口诊断字段
        assert [x["rule_id"] for x in batch_doctor["items"]] == ["LX0609-08-01-05"]
        assert [x["rule_id"] for x in single_doctor["items"]] == ["LX0609-08-01-05"]
        assert batch_doctor["summary"].get("data_quality_gap_count", 0) == 0
        assert batch_doctor["summary"].get("data_quality_gap_records", 0) == 0
        assert set((batch_doctor["summary"].get("status_counts") or {}).keys()) <= {"non_compliant"}
        for item in (*batch_doctor["items"], *single_doctor["items"]):
            for forbidden_key in ("data_gap_details", "missing_sources", "missing_fields", "required_document_types"):
                assert forbidden_key not in item

        # 工作站摘要医生端投影：data_quality_gap_records 必须清零
        ws_proj = project_workstation_summaries(
            {
                "qc_summary": {
                    "data_quality_gap_count": 3,
                    "data_quality_gap_records": 2,
                    "status_counts": {"data_gap": 3, "non_compliant": 1},
                },
                "records": [
                    {
                        "record_id": "V1",
                        "latest_qc_summary": {
                            "data_quality_gap_count": 1,
                            "data_quality_gap_records": 1,
                            "status_counts": {"data_gap": 1, "non_compliant": 1},
                        },
                    }
                ],
            }
        )
        assert ws_proj["qc_summary"]["data_quality_gap_records"] == 0
        assert ws_proj["qc_summary"]["data_quality_gap_count"] == 0
        assert "data_gap" not in ws_proj["qc_summary"]["status_counts"]
        assert ws_proj["records"][0]["latest_qc_summary"]["data_quality_gap_records"] == 0

        # 通知隔离：管理员收到 1 条，医生永远 0 条
        assert env.notifications.list("owner")["total"] == 1
        assert env.notifications.list("doc1")["total"] == 0


# ---------------------------------------------------------------------------
# S21: 跨机构查询拒绝
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s21_cross_institute_query_rejected(tmp_path: Path) -> None:
    """S21: HOSP-2 账号越权访问 HOSP-1 任务的详情、单病历、最新结果、导出与通知均被显式拒绝。"""

    with _isolated_sqlite_env(tmp_path, db_name="s21.db", use_real_institute_auth=True) as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_id = "LX0609-01-01-01"

        async def _eval(**_kwargs):
            return {"evaluation_results": [_build_legal_customer_item(rule_id, ref)], "token_usage": {"total_tokens": 5}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=[rule_id]
        )
        _seed_formal_job(
            env,
            job_id="s21-hosp1-job",
            record_refs=[ref],
            rule_ids=[rule_id],
            created_by="owner",
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s21-hosp1-job", workspace=env.service, qc_service_provider=provider
        )

        hosp2_mgr = _user_dict("hosp2_mgr", "qc_manager", "HOSP-2")
        hosp2_admin = _user_dict("hosp2_admin", "admin", "HOSP-2")
        rref = keyed_ref("rec", ref.as_key(), hmac_key=HMAC_KEY)

        # 1. 最新单病历结果接口 -> 403 跨机构拒绝
        with pytest.raises(HTTPException) as exc_latest:
            await qc_sichuan.get_latest_workspace_record_result(
                _fake_request("s21-latest"),
                "V1",
                institute_id="HOSP-1",
                patient_id="P1",
                current_user=hosp2_admin,
            )
        assert exc_latest.value.status_code == 403

        # 2. 批任务详情 -> 404（非本账号/非共享）
        with pytest.raises(HTTPException) as exc_detail:
            await qc_sichuan.get_workspace_batch_job(
                _fake_request("s21-detail"), "s21-hosp1-job", current_user=hosp2_mgr
            )
        assert exc_detail.value.status_code in {403, 404}

        # 3. 批任务单病历接口 -> 404
        with pytest.raises(HTTPException) as exc_rec:
            await qc_sichuan.get_workspace_batch_job_record_result(
                _fake_request("s21-rec"), "s21-hosp1-job", rref, current_user=hosp2_mgr
            )
        assert exc_rec.value.status_code in {403, 404}

        # 4. 导出接口 -> 403/404 拒绝（即使使用 HOSP-2 admin 也不得越权导出 HOSP-1）
        with pytest.raises(HTTPException) as exc_export:
            await qc_sichuan.export_workspace_batch_job(
                _fake_request("s21-export"), "s21-hosp1-job", format="csv", current_user=hosp2_admin
            )
        assert exc_export.value.status_code in {403, 404}

        # 5. 通知读取接口 -> 越权账号读取他人通知抛出 RectificationError
        owner_notif = env.notifications.list("owner")["items"][0]
        with pytest.raises(RectificationError):
            env.notifications.result_ready("hosp2_mgr", owner_notif["id"], lambda *_: pytest.fail("越权回调"))


# ---------------------------------------------------------------------------
# S22: 多病例补跑隔离（病例 1 成功不重跑，病例 2 单独恢复）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s22_multi_case_retry_isolation(tmp_path: Path) -> None:
    """S22: V1 首轮 2/2 完整成功、V2 首轮 1/2 失败；补跑仅执行 (V2, 失败规则)，绝不重跑 V1。"""

    with _isolated_sqlite_env(tmp_path, db_name="s22.db") as env:
        ref1 = CaseRef("HOSP-1", "P1", "V1")
        ref2 = CaseRef("HOSP-1", "P2", "V2")
        rule_ids = ["LX0609-01-01-01", "LX0609-06-01-05"]
        eval_log: List[tuple[str, tuple[str, ...]]] = []
        phase = {"round": 1}

        async def _eval(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            rids = tuple(kwargs["rule_ids"])
            eval_log.append((vid, rids))
            ref = ref1 if vid == "V1" else ref2
            out = []
            if "LX0609-01-01-01" in rids:
                out.append(_build_legal_customer_item("LX0609-01-01-01", ref, conclusion=f"{vid}-R1 原结论"))
            if "LX0609-06-01-05" in rids:
                if vid == "V2" and phase["round"] == 1:
                    out.append(_build_technical_error_item("LX0609-06-01-05", reason_code="execution_program_error"))
                else:
                    out.append(_build_legal_customer_item("LX0609-06-01-05", ref, conclusion=f"{vid}-R2 结论"))
            return {"evaluation_results": out, "token_usage": {"total_tokens": 5}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref1, ref2]), eval_fn=_eval, rule_ids=rule_ids
        )
        _seed_formal_job(
            env,
            job_id="s22-root",
            record_refs=[ref1, ref2],
            rule_ids=rule_ids,
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s22-root", workspace=env.service, qc_service_provider=provider
        )
        assert [e["visit_id"] for e in _list_envelopes(env)] == ["V1"]

        phase["round"] = 2
        retry_job = env.service.retry_batch_job(job_id="s22-root", created_by="owner")
        assert [r["visit_id"] for r in retry_job["filters"]["record_refs"]] == ["V2"]
        await batch_worker.run_sichuan_workspace_batch_job(
            retry_job["id"], workspace=env.service, qc_service_provider=provider
        )

        # V1 在整个生命周期只评估过 1 次，补跑轮次仅执行 (V2, 06-01-05)
        assert [entry for entry in eval_log if entry[0] == "V1"] == [
            ("V1", ("LX0609-01-01-01", "LX0609-06-01-05"))
        ]
        assert eval_log[-1] == ("V2", ("LX0609-06-01-05",))

        v1_latest = env.service.build_latest_single_record_result_dto(
            institute_id="HOSP-1", patient_id="P1", visit_id="V1", expected_rule_ids=rule_ids
        )
        v2_latest = env.service.build_latest_single_record_result_dto(
            institute_id="HOSP-1", patient_id="P2", visit_id="V2", expected_rule_ids=rule_ids
        )
        assert v1_latest["is_complete"] is True
        assert v1_latest["job_id"] == "s22-root"
        assert {x["rule_id"] for x in v1_latest["items"]} == set(rule_ids)
        assert v2_latest["is_complete"] is True
        assert v2_latest["job_id"] == retry_job["id"]
        assert {x["rule_id"] for x in v2_latest["items"]} == set(rule_ids)

    # 子测试 B（P0-QA-3 回归）：多病例混批补跑中一例在 partial_failed 补跑轮 J1 已达 3/3 收敛、另一例仍失败，
    # 已收敛病例的最新单病历 DTO 必须直接命中 J1 的完整 3/3 Canonical Envelope，不得回退 J0。
    with _isolated_sqlite_env(tmp_path, db_name="s22_partial_conv.db") as env2:
        v1 = CaseRef("HOSP-1", "PA1", "VA1")
        v2 = CaseRef("HOSP-1", "PA2", "VA2")
        three_rules = ["LX0609-01-01-01", "LX0609-06-01-04", "LX0609-06-01-05"]
        rd = {"n": 0}

        async def _eval_mixed(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            rids = tuple(kwargs["rule_ids"])
            ref = v1 if vid == "VA1" else v2
            out = []
            for rid in rids:
                if rd["n"] == 0:
                    if vid == "VA1" and rid == "LX0609-01-01-01":
                        out.append(_build_legal_customer_item(rid, ref))
                    elif vid == "VA2" and rid in ("LX0609-01-01-01", "LX0609-06-01-04"):
                        out.append(_build_legal_customer_item(rid, ref))
                    else:
                        out.append(_build_technical_error_item(rid, reason_code="execution_program_error"))
                else:
                    if vid == "VA1" and rid == "LX0609-06-01-05":
                        out.append(_build_technical_error_item(rid, reason_code="execution_program_error"))
                    else:
                        out.append(_build_legal_customer_item(rid, ref))
            return {"evaluation_results": out, "token_usage": {"total_tokens": 5}}

        ts2, qs2, prov2 = _configure_worker_doubles(
            env2, records=_make_records([v1, v2]), eval_fn=_eval_mixed, rule_ids=three_rules
        )
        _seed_formal_job(
            env2,
            job_id="s22b-j0",
            record_refs=[v1, v2],
            rule_ids=three_rules,
            qc_service_stub=qs2,
            task_settings=ts2,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s22b-j0", workspace=env2.service, qc_service_provider=prov2
        )
        rd["n"] = 1
        j1_part = env2.service.retry_batch_job(job_id="s22b-j0", created_by="owner")
        await batch_worker.run_sichuan_workspace_batch_job(
            j1_part["id"], workspace=env2.service, qc_service_provider=prov2
        )
        j1_row = env2.service.get_batch_job(job_id=j1_part["id"])
        assert j1_row["status"] == "failed"
        # 1. 直查 J1 单病历读回
        va2_direct = env2.service.get_batch_job_luxian_0609_record_result(
            job=j1_row, ref=v2, projection_key=HMAC_KEY
        )
        assert va2_direct["data_origin"] == "canonical_result_envelope"
        assert va2_direct["is_complete"] is True
        assert {x["rule_id"] for x in va2_direct["items"]} == set(three_rules)
        # 2. 最新单病历 DTO 读回
        va2_latest = env2.service.build_latest_single_record_result_dto(
            institute_id="HOSP-1", patient_id="PA2", visit_id="VA2", expected_rule_ids=three_rules
        )
        assert va2_latest["job_id"] == j1_part["id"]
        assert va2_latest["data_origin"] == "canonical_result_envelope"
        assert va2_latest["is_complete"] is True
        assert {x["rule_id"] for x in va2_latest["items"]} == set(three_rules)
        va1_latest = env2.service.build_latest_single_record_result_dto(
            institute_id="HOSP-1", patient_id="PA1", visit_id="VA1", expected_rule_ids=three_rules
        )
        assert va1_latest["job_id"] == j1_part["id"]
        assert va1_latest["is_complete"] is False
        assert {x["rule_id"] for x in va1_latest["items"]} == {"LX0609-01-01-01", "LX0609-06-01-04"}
        # 3. 病历池/工作台摘要读回与前两端三端一致
        ws_summaries = env2.service.build_luxian_0609_completed_record_result_summaries(
            record_refs=[v1.as_dict(), v2.as_dict()],
            include_latest_partial=True,
            include_rule_set_context=True,
        )
        va2_ws = ws_summaries.get(("HOSP-1", "PA2", "VA2"))
        va1_ws = ws_summaries.get(("HOSP-1", "PA1", "VA1"))
        assert va2_ws is not None
        assert va2_ws.get("status") == "ready"
        assert va2_ws.get("total_rule_count") == 3
        assert va2_ws.get("executable_result_count") == 3
        assert va2_ws.get("status_counts") == {"compliant": 3}
        assert va1_ws is not None
        assert va1_ws.get("job_id") == j1_part["id"]
        assert va1_ws.get("data_origin") == "saved_partial_task"
        assert va1_ws.get("execution_status") == "partial_failed"
        assert va1_ws.get("failed_rule_ids") == ["LX0609-06-01-05"]
        assert va1_ws.get("executable_result_count") == 2
        assert va1_ws.get("status_counts") == {"compliant": 2}


# ---------------------------------------------------------------------------
# S23: 保存后重建新连接/新服务实例模拟进程重启再读回
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s23_simulated_process_restart_fresh_connection_readback(tmp_path: Path) -> None:
    """S23: 多轮补跑落盘后销毁原引擎与服务实例，重建全新 SQLite 连接与服务实例读回全部一致。"""

    db_file = tmp_path / "s23_restart.db"
    ref = CaseRef("HOSP-1", "P1", "V1")
    rule_ids = ["LX0609-01-01-01", "LX0609-06-01-05"]

    with _isolated_sqlite_env(tmp_path, db_name=db_file.name) as env:
        calls = {"n": 0}

        async def _eval(**kwargs):
            calls["n"] += 1
            rids = tuple(kwargs["rule_ids"])
            out = []
            if "LX0609-01-01-01" in rids:
                out.append(_build_legal_customer_item("LX0609-01-01-01", ref, conclusion="重启前R1结论"))
            if "LX0609-06-01-05" in rids:
                if calls["n"] == 1:
                    out.append(_build_technical_error_item("LX0609-06-01-05"))
                else:
                    out.append(_build_legal_customer_item("LX0609-06-01-05", ref, conclusion="重启前R2恢复结论"))
            return {"evaluation_results": out, "token_usage": {"total_tokens": 10}}

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records([ref]), eval_fn=_eval, rule_ids=rule_ids
        )
        _seed_formal_job(
            env,
            job_id="s23-root",
            record_refs=[ref],
            rule_ids=rule_ids,
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s23-root", workspace=env.service, qc_service_provider=provider
        )
        final_job_id = _list_jobs(env)[-1]["id"]

    # 离开 with 块后旧 engine 已 dispose，现在完全冷启动新引擎与新服务实例
    fresh_engine, FreshSession, fresh_service = _bind_service_to_sqlite(db_file)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(workspace_mod, "engine", fresh_engine)
            mp.setattr(workspace_mod, "_draft_schema", lambda: None)
            mp.setattr(workspace_mod, "_session", FreshSession)
            mp.setattr(workspace_mod, "customer_safe_projection_key", lambda: HMAC_KEY)
            mp.setattr(qc_sichuan, "customer_safe_projection_key", lambda: HMAC_KEY)
            mp.setattr(batch_record_identity, "customer_safe_projection_key", lambda: HMAC_KEY)

            fresh_job = fresh_service.get_batch_job(job_id=final_job_id)
            assert fresh_job is not None
            assert fresh_job["status"] == "completed"

            fresh_rec = fresh_service.get_batch_job_luxian_0609_record_result(
                job=fresh_job, ref=ref, projection_key=HMAC_KEY
            )
            assert fresh_rec["is_complete"] is True
            assert {x["rule_id"] for x in fresh_rec["items"]} == set(rule_ids)

            fresh_latest = fresh_service.build_latest_single_record_result_dto(
                institute_id=ref.institute_id,
                patient_id=ref.patient_id,
                visit_id=ref.visit_id,
                expected_rule_ids=rule_ids,
            )
            assert fresh_latest["is_complete"] is True
            assert fresh_latest["job_id"] == final_job_id
            conclusions = {x["rule_id"]: x["conclusion"] for x in fresh_latest["items"]}
            assert conclusions == {
                "LX0609-01-01-01": "重启前R1结论",
                "LX0609-06-01-05": "重启前R2恢复结论",
            }

            fresh_csv = _parse_csv_detail_rows(
                fresh_service.export_batch_job_csv(job=fresh_job).getvalue()
            )
            assert len(fresh_csv) == 2
            assert {r["质控点编码"] for r in fresh_csv} == set(rule_ids)
            assert DoctorNotificationService(FreshSession).list("owner")["total"] >= 1
    finally:
        fresh_engine.dispose()


# ---------------------------------------------------------------------------
# S24: 结果数量与任务统计/列表/单病历/导出核平
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s24_cross_surface_count_reconciliation(tmp_path: Path) -> None:
    """S24: 任务详情、任务列表、任务单病历、最新单病历、CSV 导出五处统计口径完全核平（0 差异）。"""

    with _isolated_sqlite_env(tmp_path, db_name="s24.db") as env:
        refs = [CaseRef("HOSP-1", "P1", "V1"), CaseRef("HOSP-1", "P2", "V2")]
        rule_ids = ["LX0609-01-01-01", "LX0609-08-01-05", "LX0609-06-01-05"]

        status_matrix = {
            ("V1", "LX0609-01-01-01"): "non_compliant",
            ("V1", "LX0609-08-01-05"): "compliant",
            ("V1", "LX0609-06-01-05"): "data_gap",
            ("V2", "LX0609-01-01-01"): "compliant",
            ("V2", "LX0609-08-01-05"): "non_compliant",
            ("V2", "LX0609-06-01-05"): "not_applicable",
        }

        async def _eval(**kwargs):
            vid = kwargs["bundle"]["visit_id"]
            ref = next(r for r in refs if r.visit_id == vid)
            return {
                "evaluation_results": [
                    _build_legal_customer_item(rid, ref, status=status_matrix[(vid, rid)])
                    for rid in kwargs["rule_ids"]
                ],
                "token_usage": {"total_tokens": 15},
            }

        task_settings, qc_stub, provider = _configure_worker_doubles(
            env, records=_make_records(refs), eval_fn=_eval, rule_ids=rule_ids
        )
        _seed_formal_job(
            env,
            job_id="s24-reconcile",
            record_refs=refs,
            rule_ids=rule_ids,
            qc_service_stub=qc_stub,
            task_settings=task_settings,
        )
        await batch_worker.run_sichuan_workspace_batch_job(
            "s24-reconcile", workspace=env.service, qc_service_provider=provider
        )

        owner_user = _user_dict("owner", "qc_manager", "HOSP-1")
        # 1. 任务详情 API
        detail = _extract_response_data(
            await qc_sichuan.get_workspace_batch_job(
                _fake_request("s24-detail"), "s24-reconcile", current_user=owner_user
            )
        )
        # 2. 任务列表 API
        listing = _extract_response_data(
            await qc_sichuan.list_workspace_batch_jobs(
                _fake_request("s24-list"),
                status=None,
                scope=None,
                q=None,
                executor_type=None,
                cache_hit=None,
                created_start_date=None,
                created_end_date=None,
                record_id=None,
                view=None,
                exclude_validation=False,
                page=1,
                page_size=20,
                current_user=owner_user,
            )
        )
        list_row = next(x for x in listing["items"] if x["id"] == "s24-reconcile")

        # 3. 按任务单病历 API（聚合 V1 + V2）
        per_case_items: List[Dict[str, Any]] = []
        for ref in refs:
            rref = keyed_ref("rec", ref.as_key(), hmac_key=HMAC_KEY)
            rec = _extract_response_data(
                await qc_sichuan.get_workspace_batch_job_record_result(
                    _fake_request(f"s24-{ref.visit_id}"), "s24-reconcile", rref, current_user=owner_user
                )
            )
            assert rec["is_complete"] is True
            per_case_items.extend(rec["items"])

        # 4. 最新单病历读回（聚合 V1 + V2）
        latest_items: List[Dict[str, Any]] = []
        for ref in refs:
            latest = env.service.build_latest_single_record_result_dto(
                institute_id=ref.institute_id,
                patient_id=ref.patient_id,
                visit_id=ref.visit_id,
                expected_rule_ids=rule_ids,
            )
            assert latest["is_complete"] is True
            latest_items.extend(latest["items"])

        # 5. CSV 导出
        raw_job = env.service.get_batch_job(job_id="s24-reconcile")
        csv_rows = _parse_csv_detail_rows(env.service.export_batch_job_csv(job=raw_job).getvalue())

        expected_counts = {
            "non_compliant": 2,
            "compliant": 2,
            "data_gap": 1,
            "not_applicable": 1,
        }

        def _count_by_status(items: List[Dict[str, Any]]) -> Dict[str, int]:
            counts: Dict[str, int] = {}
            for it in items:
                st = str(it.get("status") or "")
                counts[st] = counts.get(st, 0) + 1
            return counts

        assert len(detail["items"]) == 6
        assert len(per_case_items) == 6
        assert len(latest_items) == 6
        assert len(csv_rows) == 6

        assert _count_by_status(detail["items"]) == expected_counts
        assert _count_by_status(per_case_items) == expected_counts
        assert _count_by_status(latest_items) == expected_counts
        assert detail["summary"]["status_counts"] == expected_counts
        assert list_row["summary"]["status_counts"] == expected_counts
        assert detail["summary"]["issue_records"] == list_row["summary"]["issue_records"] == 2
        assert detail["summary"]["complete_record_count"] == list_row["summary"]["complete_record_count"] == 2


# ---------------------------------------------------------------------------
# S25: 旧轮失败迟到写入不得覆盖已确认成功结果
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s25_stale_failed_late_write_cannot_overwrite_confirmed_success(tmp_path: Path) -> None:
    """S25: 旧轮失败迟到写入（含旧 attempt 回放与后续失败记录）绝不得覆盖已确认成功的有效规则结果。"""

    with _isolated_sqlite_env(tmp_path, db_name="s25.db") as env:
        ref = CaseRef("HOSP-1", "P1", "V1")
        rule_ids = ["LX0609-01-01-01", "LX0609-06-01-05"]

        # J0 确认 01-01-01 成功（compliant），06-01-05 失败
        _seed_formal_job(env, job_id="s25-j0", record_refs=[ref], rule_ids=rule_ids)
        a0 = env.service.mark_batch_job_running(job_id="s25-j0")
        assert isinstance(a0, str)
        assert (
            env.service.complete_batch_job(
                job_id="s25-j0",
                attempt_filters_json=a0,
                summary={
                    "execution_status": "partial_failed",
                    "total_records": 1,
                    "success_count": 0,
                    "failed_count": 1,
                    "completed_rule_count": 1,
                    "failed_rule_count": 1,
                },
                items=[_build_legal_customer_item("LX0609-01-01-01", ref, status="compliant", conclusion="J0已确认成功")],
                failed_records=[
                    {
                        **ref.as_dict(),
                        "record_id": "V1",
                        "record_key": ref.as_key(),
                        "rule_id": "LX0609-06-01-05",
                        "error_phase": "result_status",
                        "reason_code": "model_transport_error",
                    }
                ],
            )
            is True
        )

        # J1 补跑 06-01-05 成功，收敛形成 2/2 完整有效结果
        j1 = env.service.retry_batch_job(job_id="s25-j0", created_by="owner")
        a1 = env.service.mark_batch_job_running(job_id=j1["id"])
        assert isinstance(a1, str)
        assert (
            env.service.complete_batch_job(
                job_id=j1["id"],
                attempt_filters_json=a1,
                summary={"execution_status": "completed", "total_records": 1, "success_count": 1},
                items=[_build_legal_customer_item("LX0609-06-01-05", ref, status="compliant", conclusion="J1恢复成功")],
                failed_records=[],
            )
            is True
        )

        # 回放 J0 的旧 attempt 迟到失败/迟到完成写入 -> 必须被拒
        assert (
            env.service.fail_batch_job(
                job_id="s25-j0",
                attempt_filters_json=a0,
                error_message="stale round failure",
            )
            in (None, False)
        )
        assert (
            env.service.complete_batch_job(
                job_id="s25-j0",
                attempt_filters_json=a0,
                summary={
                    "execution_status": "failed",
                    "total_records": 1,
                    "success_count": 0,
                    "failed_count": 1,
                    "completed_rule_count": 0,
                    "failed_rule_count": 1,
                },
                items=[],
                failed_records=[
                    {
                        **ref.as_dict(),
                        "record_id": "V1",
                        "record_key": ref.as_key(),
                        "rule_id": "LX0609-01-01-01",
                        "error_phase": "result_status",
                        "reason_code": "late_stale_round_failure",
                    }
                ],
            )
            is False
        )

        # 额外构造一条同血缘迟到失败尝试（针对已确认成功的 01-01-01 报错）-> 不得覆盖已确认成功结果
        _seed_formal_job(
            env,
            job_id="s25-late-fail-child",
            record_refs=[ref],
            rule_ids=["LX0609-01-01-01"],
            extra_filters={
                "retry_lineage": {
                    **(j1["filters"].get("retry_lineage") or {}),
                    "source_job_id": j1["id"],
                    "attempt": 2,
                },
            },
        )
        a_late = env.service.mark_batch_job_running(job_id="s25-late-fail-child")
        assert isinstance(a_late, str)
        env.service.complete_batch_job(
            job_id="s25-late-fail-child",
            attempt_filters_json=a_late,
            summary={
                "execution_status": "failed",
                "total_records": 1,
                "success_count": 0,
                "failed_count": 1,
                "completed_rule_count": 0,
                "failed_rule_count": 1,
            },
            items=[],
            failed_records=[
                {
                    **ref.as_dict(),
                    "record_id": "V1",
                    "record_key": ref.as_key(),
                    "rule_id": "LX0609-01-01-01",
                    "error_phase": "result_status",
                    "reason_code": "late_stale_round_failure",
                }
            ],
        )

        # 验证最终有效结果仍完整保留 J0 已确认成功的 01-01-01 与 J1 恢复成功的 06-01-05
        latest = env.service.build_latest_single_record_result_dto(
            institute_id=ref.institute_id,
            patient_id=ref.patient_id,
            visit_id=ref.visit_id,
            expected_rule_ids=rule_ids,
        )
        assert latest["is_complete"] is True
        by_rule = {x["rule_id"]: x for x in latest["items"]}
        assert set(by_rule.keys()) == set(rule_ids)
        assert by_rule["LX0609-01-01-01"]["status"] == "compliant"
        assert by_rule["LX0609-01-01-01"]["conclusion"] == "J0已确认成功"
        assert by_rule["LX0609-06-01-05"]["status"] == "compliant"
        assert by_rule["LX0609-06-01-05"]["conclusion"] == "J1恢复成功"


def test_scenario_catalog_completeness() -> None:
    """元校验：确认本文件完整注册 S01–S25 全部 25 个独立场景。"""

    module_tests = [name for name in globals() if re.fullmatch(r"test_s\d{2}_.+", name)]
    found_ids = sorted(name.split("_")[1].upper() for name in module_tests)
    assert found_ids == list(SCENARIO_IDS)
    assert len(found_ids) == 25

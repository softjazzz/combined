"""P1-TRACE 永久回归：交付合同失败诊断从真实写入、067 落库、新会话重查到多角色 HTTP API 与导出的全链路验证。

覆盖：
1. LX0609-01-02-01 原判 non_compliant/threshold_exceeded 且展示事实损坏 -> 真实定稿、失败记录构造、067 SQLite 落库、关闭原 session、全新 session 经真实 FastAPI API 读回；
2. 正常混批（部分规则合规交付 + 01-02-01 展示事实损坏技术失败）与统计不污染（qc_evaluation_items 仅计 technical_error_items，不计入 evaluated/defect）；
3. 管理员/受限演示账号/纯医生/跨用户权限隔离 + 导出（CSV）与通知不泄露；
4. 损坏诊断、旧记录缺诊断、敏感字段注入（原文、患者标识、原始文档 ID、自由文本标签、布尔计数、超长列表）均安全兼容、不崩溃、不捏造、不泄露。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.core import security as security_mod
from app.core.security import create_access_token
from app.main import create_app
from app.routers import qc_sichuan
from app.services import (
    automatic_material_scope as auto_scope,
    case_material_snapshot as snapshot_ctx,
    clinical_sources,
    custom_qc_sample_pool_service as pool_mod,
    custom_qc_workspace_service as ws_mod,
    doctor_case_scope,
    luxian_0609_result_aggregator as aggregator,
    saved_result_access,
)
from app.services.case_identity import CaseRef
from app.services.luxian_0609.canonical_result_finalizer import (
    CUSTOMER_RESULT_CONTRACT_VIOLATION,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609_result_schema import (
    CANONICAL_RESULT_DELIVERY_MODE,
    RULE_SET_VERSION,
)
from app.services.luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY
from app.services.material_review import material_review
from app.services.qc_workspace.canonical_result_store import keyed_ref
from app.services.qc_workspace.evaluation_items_store import (
    create_qc_evaluation_items_table,
    query_department_defect_summary,
    sync_job_evaluation_items_if_ready,
)
from app.services.qc_workspace.execution_failure import (
    _build_luxian_execution_failure_record,
    _is_luxian_execution_failure,
    sanitize_delivery_contract_diagnostics,
)
from app.services.qc_workspace.result_role_projection import project_saved_result

_HMAC_KEY = "p1-trace-test-hmac-key-2026"
_REF = CaseRef("INST-P1-TEST", "PAT-P1-SECRET-01", "VIS-P1-TEST-01")
_RULE_FAIL = "LX0609-01-02-01"
_RULE_OK = "LX0609-01-01-01"


def _produce_corrupted_010201_published() -> dict[str, Any]:
    """经真实绑定归约与唯一发布边界构造 01-02-01 展示事实损坏结果。"""
    scopes = {
        key: {
            "protocol": auto_scope.PROTOCOL,
            "status": "available",
            "coverage": "unknown",
            "can_judge_clinical_absence": False,
            "row_count": 1,
            "publication": "receipt_unverified",
        }
        for key in ("admission_record", "first_course_record")
    }
    rows_map = {
        "admission_record": (
            {
                "document_id": "ADM-SECRET-DOC-01",
                "admission_datetime": "2026-11-01 08:00:00",
                "record_time": "2026-11-01 09:00:00",
            },
        ),
        "first_course_record": (
            {
                "document_id": "FC-SECRET-DOC-01",
                "submit_datetime": "2026-11-01 18:30:00",
                "record_time": "2026-11-01 18:30:00",
                "case_characteristic": "患者张三隐私主诉原文不得泄漏。",
            },
        ),
    }

    def _read_rows(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        rows = tuple(dict(r) for r in rows_map.get(key, ()))
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=scopes.get(key),
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(_RULE_FAIL,),
        institute_id=_REF.institute_id,
        patient_id=_REF.patient_id,
        visit_id=_REF.visit_id,
        source_schema="cdm",
        created_at="2026-11-10T12:00:00+08:00",
        evaluation_as_of_date="2026-11-10",
        evaluation_horizon_policy="frozen_task_date",
        row_reader=_read_rows,
    )
    doc_refs = tuple(
        dref
        for key in ("admission_record", "first_course_record")
        for dref, _ in session.materials.document_rows(key, snapshot=session.snapshot)
    )
    raw_decision = RuleDecision(
        rule_id=_RULE_FAIL,
        snapshot_hash=session.snapshot.snapshot_hash,
        applicability=ApplicabilityState.APPLICABLE,
        evidence_state=EvidenceState.SUFFICIENT,
        qc_direction=QcDirection.DEFECT,
        reason_code="threshold_exceeded",
        fact_refs=doc_refs,
        positive_document_refs=doc_refs,
        evaluator_version="basic-timeliness-native-v1",
        confidence=1.0,
    )
    corrupted_facts = {
        "verification_kind": "corrupted_unknown",
        "raw_private_excerpt": "RAW-PRIVATE-EXCERPT-NEVER-LEAK",
    }
    with (
        snapshot_ctx.activate({"automatic_material": {"protocol": auto_scope.PROTOCOL, "sources": scopes}}),
        material_review(),
    ):
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(raw_decision,),
            expected_rule_ids=(_RULE_FAIL,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        return aggregator.aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": _RULE_FAIL, "name": "入院8小时首次病程"}],
            execution_results=[],
            reduced_decisions=reduced,
            customer_display_facts=((_RULE_FAIL, corrupted_facts),),
            audit_context={
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]


def _make_compliant_item(ref: CaseRef, rule_id: str) -> dict[str, Any]:
    """经真实绑定归约与唯一发布边界生成 01-01-01 合法合规交付结果。"""
    scopes = {
        "admission_record": {
            "protocol": auto_scope.PROTOCOL,
            "status": "available",
            "coverage": "unknown",
            "can_judge_clinical_absence": False,
            "row_count": 1,
            "publication": "receipt_unverified",
        }
    }
    rows_map = {
        "admission_record": (
            {
                "document_id": "ADM-OK-DOC-01",
                "admission_datetime": "2026-11-01 08:00:00",
                "submit_datetime": "2026-11-01 12:00:00",
                "record_time": "2026-11-01 12:00:00",
            },
        ),
    }

    def _read_rows(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        rows = tuple(dict(r) for r in rows_map.get(key, ()))
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=scopes.get(key),
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(rule_id,),
        institute_id=ref.institute_id,
        patient_id=ref.patient_id,
        visit_id=ref.visit_id,
        source_schema="cdm",
        created_at="2026-11-10T12:00:00+08:00",
        evaluation_as_of_date="2026-11-10",
        evaluation_horizon_policy="frozen_task_date",
        row_reader=_read_rows,
    )
    doc_refs = tuple(
        dref for dref, _ in session.materials.document_rows("admission_record", snapshot=session.snapshot)
    )
    raw_decision = RuleDecision(
        rule_id=rule_id,
        snapshot_hash=session.snapshot.snapshot_hash,
        applicability=ApplicabilityState.APPLICABLE,
        evidence_state=EvidenceState.SUFFICIENT,
        qc_direction=QcDirection.SATISFIED,
        reason_code="requirement_within_threshold",
        fact_refs=doc_refs,
        positive_document_refs=doc_refs,
        evaluator_version="basic-timeliness-native-v1",
        confidence=1.0,
    )
    with (
        snapshot_ctx.activate({"automatic_material": {"protocol": auto_scope.PROTOCOL, "sources": scopes}}),
        material_review(),
    ):
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(raw_decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        published = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": rule_id, "name": "入院记录24小时完成"}],
            execution_results=[],
            reduced_decisions=reduced,
            customer_display_facts=(),
            audit_context={
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert published["result_status"] == "compliant"
    return {
        **ref.as_dict(),
        "record_id": ref.visit_id,
        "record_key": ref.as_key(),
        "department": "心内科",
        **published,
    }


def _setup_isolated_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "p1_trace_067.db"
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    SessionLocal = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
    )
    ws = ws_mod.CustomQCWorkspaceService()
    ws._batch_job_table.metadata.create_all(engine)
    ws._record_result_envelope_table.metadata.create_all(engine)
    pool_mod.CustomQCSamplePoolService()._pool_table.metadata.create_all(engine)
    create_qc_evaluation_items_table(engine)
    monkeypatch.setattr(ws_mod, "_session", SessionLocal)
    monkeypatch.setattr(pool_mod, "_session", SessionLocal)
    monkeypatch.setattr(ws_mod, "customer_safe_projection_key", lambda: _HMAC_KEY)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: _HMAC_KEY)
    monkeypatch.setattr(clinical_sources, "prepare_request", lambda _req: None)
    return engine, SessionLocal, ws


@pytest.mark.unit
def test_p1_sanitizer_rejects_corrupted_and_strips_injected_sensitive_fields() -> None:
    """白名单校验器严格拒收损坏/自由文本/非法类型，并剥离任何注入的私密字段。"""
    injected = {
        "failure_kind": "display_facts_contract_violation",
        "original_status": "non_compliant",
        "original_reason_code": "threshold_exceeded",
        "original_evidence_count": 2,
        "original_fact_ref_count": 2,
        "patient_id": "PAT-SECRET",
        "raw_text": "病历原文不得透传",
        "metadata": {"full": "forbidden"},
        "original_evidence": [
            {
                "source_type": "admission_record",
                "record_time": "2026-11-01 09:00:00",
                "decision_reference_positions": [0],
                "source_document_id": "ADM-RAW-ID-999",
                "patient_name": "张三",
                "excerpt": "自由正文摘录",
            },
            {
                "source_type": "first_course_record",
                "source_document_id": "FC-RAW-ID-999",
            },
        ],
    }
    clean = sanitize_delivery_contract_diagnostics(injected)
    assert clean is not None
    assert set(clean) == {
        "failure_kind",
        "original_status",
        "original_reason_code",
        "original_evidence_count",
        "original_evidence",
        "original_fact_ref_count",
    }
    serialized = json.dumps(clean, ensure_ascii=False)
    for secret in ("PAT-SECRET", "病历原文", "ADM-RAW-ID-999", "FC-RAW-ID-999", "张三", "自由正文摘录", "forbidden"):
        assert secret not in serialized

    # 非法/损坏输入一律安全返回 None，绝不崩溃或捏造
    bad_cases = [
        None,
        "not-a-dict",
        {},
        {**clean, "failure_kind": "invented_kind"},
        {**clean, "original_status": "hacked_status"},
        {**clean, "original_reason_code": "含中文自由文本"},
        {**clean, "original_evidence_count": True},
        {**clean, "original_evidence_count": -1},
        {**clean, "original_evidence_count": 1},  # 小于实际证据条数 2
        {**clean, "original_fact_ref_count": 10001},
        {**clean, "original_evidence": [{"source_type": "入院记录 自由标签"}]},
        {**clean, "original_evidence": [{"source_type": "admission_record", "record_time": "昨天下午三点"}]},
        {**clean, "original_evidence": [{"source_type": "admission_record", "decision_reference_positions": [True]}]},
        {**clean, "original_evidence": [{"source_type": "admission_record"}] * 33},
    ]
    for bad in bad_cases:
        assert sanitize_delivery_contract_diagnostics(bad) is None, bad


@pytest.mark.unit
def test_p1_real_db_persistence_fresh_session_and_dual_role_http_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实落库（067 SQLite）+ 关闭写会话 + 新会话经真实 HTTP API 读回：混批、双角色隔离、跨用户鉴权、导出与统计不污染。"""
    engine, SessionLocal, ws = _setup_isolated_workspace(tmp_path, monkeypatch)
    try:
        published_fail = _produce_corrupted_010201_published()
        assert (published_fail.get("metadata") or {}).get("delivery_contract_diagnostics")
        assert _is_luxian_execution_failure(
            raw_status=published_fail["status"],
            eval_item=published_fail,
            metadata=dict(published_fail.get("metadata") or {}),
        )

        # 1. 通过真实 worker 失败记录构造器生成落库结构，并验证混批（01-01-01 合规 + 01-02-01 技术失败）
        failure_record = _build_luxian_execution_failure_record(
            rule_job_id="rule-job-fail-1",
            rule_id=_RULE_FAIL,
            rule_code=_RULE_FAIL,
            rule_name=published_fail["rule_name"],
            record_id=_REF.visit_id,
            record_key=_REF.as_key(),
            institute_id=_REF.institute_id,
            patient_id=_REF.patient_id,
            visit_id=_REF.visit_id,
            raw_status=published_fail["status"],
            eval_item=published_fail,
            metadata={
                **dict(published_fail.get("metadata") or {}),
                "extra_internal_secret": "INTERNAL-META-MUST-NOT-BE-STORED",
            },
        )
        assert "delivery_contract_diagnostics" in failure_record
        assert "INTERNAL-META-MUST-NOT-BE-STORED" not in json.dumps(failure_record, ensure_ascii=False)
        assert "ADM-SECRET-DOC-01" not in json.dumps(failure_record, ensure_ascii=False)
        assert "RAW-PRIVATE-EXCERPT-NEVER-LEAK" not in json.dumps(failure_record, ensure_ascii=False)

        ok_item = _make_compliant_item(_REF, _RULE_OK)
        job_id = "job-p1-mixed-01"
        now = datetime.now(timezone.utc)
        filters = {
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
            "selected_rule_ids": [_RULE_OK, _RULE_FAIL],
            "rule_ids": [_RULE_OK, _RULE_FAIL],
            "record_refs": [_REF.as_dict()],
            "record_rule_map": {_REF.as_key(): [_RULE_OK, _RULE_FAIL]},
            "customer_rule_count": 2,
        }
        summary = {
            "execution_status": "partial_failed",
            "total_records": 1,
            "success_count": 0,
            "failed_count": 1,
            "completed_rule_count": 1,
            "failed_rule_count": 1,
            "failed_rule_ids": [_RULE_FAIL],
            "rule_results": [
                {"rule_id": _RULE_OK, "items": [ok_item], "failed_records": []},
                {"rule_id": _RULE_FAIL, "items": [], "failed_records": [failure_record]},
            ],
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
        }

        # 2. 真实 067 数据库提交并关闭写会话
        with SessionLocal() as write_db:
            write_db.execute(
                sa.insert(ws._batch_job_table).values(
                    id=job_id,
                    draft_id="sichuan-rule-library",
                    job_kind="sichuan_batch",
                    rule_code=LUXIAN_0609_RULE_SET_KEY,
                    rule_name="LX0609",
                    scene="final",
                    scope="selected_records",
                    status="failed",
                    total_records=1,
                    success_count=0,
                    failed_count=1,
                    created_by="admin-owner",
                    created_at=now,
                    updated_at=now,
                    finished_at=now,
                    filters_json=json.dumps(filters, ensure_ascii=False),
                    record_ids_json=json.dumps([_REF.visit_id]),
                    summary_json=json.dumps(summary, ensure_ascii=False),
                    items_json=json.dumps([ok_item], ensure_ascii=False),
                    failed_records_json=json.dumps([failure_record], ensure_ascii=False),
                )
            )
            sync_job_evaluation_items_if_ready(
                write_db,
                job_id=job_id,
                root_job_id=job_id,
                scene="final",
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=RULE_SET_VERSION,
                fallback_rule_code=_RULE_OK,
                items=[ok_item],
                failed_records=[failure_record],
                evaluated_at=now,
            )
            write_db.commit()

        # 3. 全新会话核对原始 DB 落盘与统计（technical_error 不污染 evaluated/non_compliant）
        with SessionLocal() as verify_db:
            raw_failed_json = verify_db.execute(
                sa.select(ws._batch_job_table.c.failed_records_json).where(
                    ws._batch_job_table.c.id == job_id
                )
            ).scalar_one()
            stored = json.loads(raw_failed_json)
            assert len(stored) == 1
            assert stored[0]["delivery_contract_diagnostics"]["original_status"] == "non_compliant"
            assert stored[0]["delivery_contract_diagnostics"]["original_reason_code"] == "threshold_exceeded"
            dept_stats = query_department_defect_summary(verify_db, institute_id=_REF.institute_id)
            assert len(dept_stats) == 1
            assert dept_stats[0]["total_items"] == 2
            assert dept_stats[0]["evaluated_items"] == 1
            assert dept_stats[0]["defect_items"] == 0
            assert dept_stats[0]["technical_error_items"] == 1

        # 4. 通过真实 FastAPI HTTP API（含真实 JWT 鉴权与 RBAC）按多角色验证读回与权限隔离
        users_by_sub: dict[str, dict[str, Any]] = {
            "admin-owner": {
                "id": "admin-owner",
                "username": "admin_owner",
                "account": "admin_owner",
                "role": "admin",
                "roles": ["admin"],
                "institute_id": _REF.institute_id,
                "is_active": True,
                "is_demo_account": False,
                "token_version": 1,
            },
            "admin-demo": {
                "id": "admin-owner",
                "username": "demo",
                "account": "demo",
                "role": "admin",
                "roles": ["admin"],
                "institute_id": _REF.institute_id,
                "is_active": True,
                "is_demo_account": True,
                "token_version": 1,
            },
            "other-admin": {
                "id": "other-admin",
                "username": "other_admin",
                "account": "other_admin",
                "role": "admin",
                "roles": ["admin"],
                "institute_id": "INST-OTHER-99",
                "is_active": True,
                "is_demo_account": False,
                "token_version": 1,
            },
            "doctor-1": {
                "id": "doctor-1",
                "username": "doctor_1",
                "account": "doctor_1",
                "role": "doctor",
                "roles": ["doctor"],
                "institute_id": _REF.institute_id,
                "is_active": True,
                "is_demo_account": False,
                "token_version": 1,
            },
        }
        monkeypatch.setattr(security_mod, "resolve_user_by_subject", lambda sub: users_by_sub.get(str(sub)))
        users_by_id = {u["id"]: u for u in users_by_sub.values() if not u.get("is_demo_account")}
        monkeypatch.setattr(
            saved_result_access,
            "saved_result_institute_scope",
            lambda actor_id: (users_by_id.get(str(actor_id)) or {}).get("institute_id"),
        )
        monkeypatch.setattr(
            security_mod,
            "_load_persistent_user_scope",
            lambda actor_id: (
                security_mod._PersistentUserScope(
                    id=u["id"],
                    role=u["role"],
                    roles_json=u["roles"],
                    institute_id=u["institute_id"],
                    is_active=True,
                )
                if (u := users_by_id.get(str(actor_id)))
                else None
            ),
        )

        def _auth_headers(sub: str) -> dict[str, str]:
            return {"Authorization": f"Bearer {create_access_token({'sub': sub, 'tv': 1})}"}

        app = create_app()
        record_ref = keyed_ref("rec", _REF.as_key(), hmac_key=_HMAC_KEY)

        with TestClient(app) as client:
            # 4a. 有权限管理员：批详情、单病例批结果、单病例最新结果均可追溯首因与证据摘要
            r_batch = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}",
                headers=_auth_headers("admin-owner"),
            )
            assert r_batch.status_code == 200, r_batch.text
            batch_data = r_batch.json()["data"]
            assert len(batch_data["items"]) == 1 and batch_data["items"][0]["rule_id"] == _RULE_OK
            assert len(batch_data["failed_records"]) == 1
            bf = batch_data["failed_records"][0]
            assert bf["reason_code"] == CUSTOMER_RESULT_CONTRACT_VIOLATION
            diag = bf["delivery_contract_diagnostics"]
            assert diag["failure_kind"] == "display_facts_contract_violation"
            assert diag["original_status"] == "non_compliant"
            assert diag["original_reason_code"] == "threshold_exceeded"
            assert diag["original_evidence_count"] == 2
            assert diag["original_fact_ref_count"] == 2
            assert {e["source_type"] for e in diag["original_evidence"]} == {
                "admission_record",
                "first_course_record",
            }
            for forbidden in (
                "RAW-PRIVATE-EXCERPT-NEVER-LEAK",
                "ADM-SECRET-DOC-01",
                "FC-SECRET-DOC-01",
                "PAT-P1-SECRET-01",
                "张三",
            ):
                assert forbidden not in json.dumps(diag, ensure_ascii=False)

            r_rec = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{record_ref}/result",
                headers=_auth_headers("admin-owner"),
            )
            assert r_rec.status_code == 200, r_rec.text
            rec_data = r_rec.json()["data"]
            assert len(rec_data["failed_rules"]) == 1
            rf = rec_data["failed_rules"][0]
            assert rf["rule_id"] == _RULE_FAIL
            assert rf["reason_code"] == CUSTOMER_RESULT_CONTRACT_VIOLATION
            assert rf["delivery_contract_diagnostics"]["original_status"] == "non_compliant"
            assert rf["delivery_contract_diagnostics"]["original_reason_code"] == "threshold_exceeded"
            assert rf["delivery_contract_diagnostics"]["original_evidence_count"] == 2

            r_latest = client.get(
                f"/api/v1/qc/sichuan/workspace/records/{_REF.visit_id}/latest-result",
                params={"institute_id": _REF.institute_id, "patient_id": _REF.patient_id},
                headers=_auth_headers("admin-owner"),
            )
            assert r_latest.status_code == 200, r_latest.text
            latest_data = r_latest.json()["data"]
            assert len(latest_data["failed_rules"]) == 1
            lf = latest_data["failed_rules"][0]
            assert lf["rule_id"] == _RULE_FAIL
            assert lf["delivery_contract_diagnostics"]["original_reason_code"] == "threshold_exceeded"

            # 4b. CSV 导出与任务概览/通知摘要：绝不泄露 delivery_contract_diagnostics 或原判 threshold_exceeded
            r_export = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/export",
                params={"format": "csv"},
                headers=_auth_headers("admin-owner"),
            )
            assert r_export.status_code == 200, r_export.text
            assert _RULE_OK in r_export.text
            for forbidden in (
                "delivery_contract_diagnostics",
                "display_facts_contract_violation",
                "threshold_exceeded",
                "RAW-PRIVATE-EXCERPT-NEVER-LEAK",
                "ADM-SECRET-DOC-01",
            ):
                assert forbidden not in r_export.text
            overview_text = json.dumps(ws_mod.project_batch_job_overview(batch_data), ensure_ascii=False)
            assert "delivery_contract_diagnostics" not in overview_text
            assert "threshold_exceeded" not in overview_text

            # 4c. 受限演示账号（同 owner，is_demo_account=True）：绝不泄露 failed_records/failed_rules/诊断
            r_demo_batch = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}",
                headers=_auth_headers("admin-demo"),
            )
            assert r_demo_batch.status_code == 200, r_demo_batch.text
            demo_batch_text = json.dumps(r_demo_batch.json(), ensure_ascii=False)
            assert r_demo_batch.json()["data"]["failed_records"] == []
            assert "delivery_contract_diagnostics" not in demo_batch_text
            assert "threshold_exceeded" not in demo_batch_text

            r_demo_rec = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{record_ref}/result",
                headers=_auth_headers("admin-demo"),
            )
            assert r_demo_rec.status_code == 200, r_demo_rec.text
            assert r_demo_rec.json()["data"]["failed_rules"] == []
            assert "delivery_contract_diagnostics" not in json.dumps(r_demo_rec.json(), ensure_ascii=False)

            # 4d. 另一位无权管理员（非创建者、异院区且非全局超管）：按用户权限返回 404，不越权读他人的任务
            r_other = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}",
                headers=_auth_headers("other-admin"),
            )
            assert r_other.status_code == 404

            # 4e. 纯医生角色：跨用户批详情 404；即使获准读取本人病例 latest-result，也绝不返回 failed_rules 或诊断
            async def _allow_doctor_case(_req: Any, _user: Any) -> None:
                return None

            monkeypatch.setattr(doctor_case_scope, "enforce_doctor_case_access", _allow_doctor_case)
            r_doc_batch = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}",
                headers=_auth_headers("doctor-1"),
            )
            assert r_doc_batch.status_code in (403, 404)
            assert "delivery_contract_diagnostics" not in r_doc_batch.text
            r_doc_rec = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{record_ref}/result",
                headers=_auth_headers("doctor-1"),
            )
            assert r_doc_rec.status_code in (403, 404)
            assert "delivery_contract_diagnostics" not in r_doc_rec.text

            r_demo_latest = client.get(
                f"/api/v1/qc/sichuan/workspace/records/{_REF.visit_id}/latest-result",
                params={"institute_id": _REF.institute_id, "patient_id": _REF.patient_id},
                headers=_auth_headers("admin-demo"),
            )
            assert r_demo_latest.status_code == 200, r_demo_latest.text
            assert r_demo_latest.json()["data"].get("failed_rules", []) == []
            assert "delivery_contract_diagnostics" not in r_demo_latest.text
            assert "threshold_exceeded" not in r_demo_latest.text

            r_doc_latest = client.get(
                f"/api/v1/qc/sichuan/workspace/records/{_REF.visit_id}/latest-result",
                params={"institute_id": _REF.institute_id, "patient_id": _REF.patient_id},
                headers=_auth_headers("doctor-1"),
            )
            assert r_doc_latest.status_code == 403, r_doc_latest.text
            assert "delivery_contract_diagnostics" not in r_doc_latest.text
            assert "threshold_exceeded" not in r_doc_latest.text

            for payload_to_project in (batch_data, rec_data, latest_data):
                doc_proj = project_saved_result(payload_to_project, restricted=True)
                assert doc_proj.get("failed_records", []) == []
                assert doc_proj.get("failed_rules", []) == []
                assert "delivery_contract_diagnostics" not in json.dumps(doc_proj, ensure_ascii=False)
    finally:
        engine.dispose()


@pytest.mark.unit
def test_p1_legacy_missing_and_corrupted_db_diagnostics_degrade_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧记录缺诊断或 DB 中诊断字段损坏/遭注入时安全兼容：正常返回失败项且不捏造、不泄露。"""
    engine, SessionLocal, ws = _setup_isolated_workspace(tmp_path, monkeypatch)
    try:
        now = datetime.now(timezone.utc)
        job_id = "job-p1-legacy-corrupt"
        filters = {
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
            "selected_rule_ids": [_RULE_OK, _RULE_FAIL],
            "rule_ids": [_RULE_OK, _RULE_FAIL],
            "record_refs": [_REF.as_dict()],
            "record_rule_map": {_REF.as_key(): [_RULE_OK, _RULE_FAIL]},
            "customer_rule_count": 2,
        }
        legacy_no_diag = {
            **_REF.as_dict(),
            "rule_id": _RULE_OK,
            "rule_code": _RULE_OK,
            "record_id": _REF.visit_id,
            "record_key": _REF.as_key(),
            "failure_status": "technical_error",
            "reason_code": "model_invalid_output",
        }
        corrupted_db_diag = {
            **_REF.as_dict(),
            "rule_id": _RULE_FAIL,
            "rule_code": _RULE_FAIL,
            "record_id": _REF.visit_id,
            "record_key": _REF.as_key(),
            "failure_status": "technical_error",
            "reason_code": CUSTOMER_RESULT_CONTRACT_VIOLATION,
            "delivery_contract_diagnostics": {
                "failure_kind": "display_facts_contract_violation",
                "original_status": "non_compliant",
                "original_reason_code": "非法中文自由文本",
                "original_evidence_count": 1,
                "original_evidence": [{"source_type": "患者张三隐私标签"}],
                "original_fact_ref_count": 1,
            },
        }
        summary = {
            "execution_status": "failed",
            "total_records": 1,
            "success_count": 0,
            "failed_count": 1,
            "completed_rule_count": 0,
            "failed_rule_count": 2,
            "failed_rule_ids": [_RULE_OK, _RULE_FAIL],
            "rule_results": [
                {"rule_id": _RULE_OK, "items": [], "failed_records": [legacy_no_diag]},
                {"rule_id": _RULE_FAIL, "items": [], "failed_records": [corrupted_db_diag]},
            ],
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
        }
        with SessionLocal() as write_db:
            write_db.execute(
                sa.insert(ws._batch_job_table).values(
                    id=job_id,
                    draft_id="draft-p1-legacy",
                    job_kind="sichuan_batch",
                    rule_code=LUXIAN_0609_RULE_SET_KEY,
                    rule_name="LX0609",
                    scene="final",
                    scope="selected_records",
                    status="failed",
                    total_records=1,
                    success_count=0,
                    failed_count=1,
                    created_by="admin-owner",
                    created_at=now,
                    updated_at=now,
                    finished_at=now,
                    filters_json=json.dumps(filters, ensure_ascii=False),
                    record_ids_json=json.dumps([_REF.visit_id]),
                    summary_json=json.dumps(summary, ensure_ascii=False),
                    items_json="[]",
                    failed_records_json=json.dumps([legacy_no_diag, corrupted_db_diag], ensure_ascii=False),
                )
            )
            write_db.commit()

        loaded = ws.get_batch_job(job_id=job_id)
        projected = ws_mod.project_customer_safe_batch_job(loaded, hmac_key=_HMAC_KEY)
        assert len(projected["failed_records"]) == 2
        for row in projected["failed_records"]:
            assert "delivery_contract_diagnostics" not in row
        serialized = json.dumps(projected, ensure_ascii=False)
        assert "患者张三隐私标签" not in serialized
        assert "非法中文自由文本" not in serialized

        single = ws.get_batch_job_luxian_0609_record_result(
            job=loaded, ref=_REF, projection_key=_HMAC_KEY, session_factory=SessionLocal,
        )
        assert len(single["failed_rules"]) == 2
        for row in single["failed_rules"]:
            assert "delivery_contract_diagnostics" not in row
    finally:
        engine.dispose()

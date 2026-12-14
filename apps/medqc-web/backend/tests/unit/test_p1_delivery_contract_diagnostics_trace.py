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


@pytest.mark.unit
def test_p1_rejects_regex_valid_pseudo_identifiers_on_write_and_legacy_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合法格式伪标识（patient_synthetic_123 / patient.synthetic.123）在写入与旧记录读回均必须被拒绝。"""
    pseudo_cases = [
        {
            "failure_kind": "display_facts_contract_violation",
            "original_status": "non_compliant",
            "original_reason_code": "patient_synthetic_123",
            "original_evidence_count": 1,
            "original_fact_ref_count": 1,
            "original_evidence": [{"source_type": "first_course_record", "record_time": "2026-11-01 18:00:00"}],
        },
        {
            "failure_kind": "display_facts_contract_violation",
            "original_status": "non_compliant",
            "original_reason_code": "threshold_exceeded",
            "original_evidence_count": 1,
            "original_fact_ref_count": 1,
            "original_evidence": [{"source_type": "patient_synthetic_123"}],
        },
        {
            "failure_kind": "display_facts_contract_violation",
            "original_status": "non_compliant",
            "original_reason_code": "threshold_exceeded",
            "original_evidence_count": 1,
            "original_fact_ref_count": 1,
            "original_evidence": [{"source_table": "patient.synthetic.123"}],
        },
        {
            "failure_kind": "display_facts_contract_violation",
            "original_status": "non_compliant",
            "original_reason_code": "threshold_exceeded",
            "original_evidence_count": 1,
            "original_fact_ref_count": 1,
            "original_evidence": [{"source_key": "patient.synthetic.123"}],
        },
    ]

    # 1. 写入端校验：sanitize 与 _build_luxian_execution_failure_record 均拒绝伪标识
    for bad_diag in pseudo_cases:
        assert sanitize_delivery_contract_diagnostics(bad_diag) is None
        rec = _build_luxian_execution_failure_record(
            rule_job_id="rj-pseudo",
            rule_id=_RULE_FAIL,
            rule_code=_RULE_FAIL,
            rule_name="首次病程",
            record_id=_REF.visit_id,
            record_key=_REF.as_key(),
            institute_id=_REF.institute_id,
            patient_id=_REF.patient_id,
            visit_id=_REF.visit_id,
            raw_status="technical_error",
            eval_item={"status": "technical_error", "reason_code": CUSTOMER_RESULT_CONTRACT_VIOLATION},
            metadata={"delivery_contract_diagnostics": bad_diag},
        )
        assert "delivery_contract_diagnostics" not in rec
        assert "patient_synthetic_123" not in json.dumps(rec, ensure_ascii=False)
        assert "patient.synthetic.123" not in json.dumps(rec, ensure_ascii=False)

    # 2. 合法受控字段 + 未知字段：未知字段（自由文本/原始标识/整包 metadata）被安全剔除，合法受控字段保留
    mixed_valid = {
        "failure_kind": "display_facts_contract_violation",
        "original_status": "non_compliant",
        "original_reason_code": "threshold_exceeded",
        "original_evidence_count": 1,
        "original_fact_ref_count": 1,
        "raw_text": "病历敏感原文",
        "patient_id": "patient_synthetic_123",
        "metadata": {"dump": "patient.synthetic.123"},
        "original_evidence": [
            {
                "source_type": "first_course_record",
                "source_table": "first_course_record",
                "source_key": "first_course_record",
                "record_time": "2026-11-01 18:00:00",
                "decision_reference_positions": [1],
                "document_id": "patient_synthetic_123",
                "excerpt": "不应透传的自由文本",
            }
        ],
    }
    cleaned = sanitize_delivery_contract_diagnostics(mixed_valid)
    assert cleaned is not None
    assert cleaned["original_reason_code"] == "threshold_exceeded"
    assert cleaned["original_evidence"] == [
        {
            "source_type": "first_course_record",
            "source_table": "first_course_record",
            "source_key": "first_course_record",
            "record_time": "2026-11-01 18:00:00",
            "decision_reference_positions": [1],
        }
    ]
    cleaned_dump = json.dumps(cleaned, ensure_ascii=False)
    assert "patient_synthetic_123" not in cleaned_dump
    assert "patient.synthetic.123" not in cleaned_dump
    assert "病历敏感原文" not in cleaned_dump

    # 3. 旧记录读回端校验：即使历史 DB 中残留伪标识诊断，读回时一律剥离且记录本身仍可读
    engine, SessionLocal, ws = _setup_isolated_workspace(tmp_path, monkeypatch)
    try:
        now = datetime.now(timezone.utc)
        job_id = "job-p1-legacy-pseudo-id"
        legacy_rule_ids = [
            "LX0609-01-01-01",
            "LX0609-01-02-01",
            "LX0609-04-02-01",
            "LX0609-09-01-01",
        ]
        legacy_tampered = [
            {
                **_REF.as_dict(),
                "rule_id": rid,
                "rule_code": rid,
                "record_id": _REF.visit_id,
                "record_key": _REF.as_key(),
                "failure_status": "technical_error",
                "reason_code": CUSTOMER_RESULT_CONTRACT_VIOLATION,
                "delivery_contract_diagnostics": bad_diag,
            }
            for rid, bad_diag in zip(legacy_rule_ids, pseudo_cases)
        ]
        filters = {
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
            "selected_rule_ids": legacy_rule_ids,
            "rule_ids": legacy_rule_ids,
            "record_refs": [_REF.as_dict()],
            "record_rule_map": {_REF.as_key(): legacy_rule_ids},
            "customer_rule_count": len(legacy_rule_ids),
        }
        summary = {
            "execution_status": "failed",
            "total_records": 1,
            "success_count": 0,
            "failed_count": 1,
            "completed_rule_count": 0,
            "failed_rule_count": len(legacy_tampered),
            "failed_rule_ids": legacy_rule_ids,
            "rule_results": [
                {"rule_id": rid, "items": [], "failed_records": [row]}
                for rid, row in zip(legacy_rule_ids, legacy_tampered)
            ],
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
        }
        with SessionLocal() as write_db:
            write_db.execute(
                sa.insert(ws._batch_job_table).values(
                    id=job_id,
                    draft_id="draft-p1-pseudo",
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
                    failed_records_json=json.dumps(legacy_tampered, ensure_ascii=False),
                )
            )
            write_db.commit()

        loaded = ws.get_batch_job(job_id=job_id)
        projected = ws_mod.project_customer_safe_batch_job(loaded, hmac_key=_HMAC_KEY)
        assert len(projected["failed_records"]) == len(pseudo_cases)
        for row in projected["failed_records"]:
            assert "delivery_contract_diagnostics" not in row
        dump_batch = json.dumps(projected, ensure_ascii=False)
        assert "patient_synthetic_123" not in dump_batch
        assert "patient.synthetic.123" not in dump_batch

        single = ws.get_batch_job_luxian_0609_record_result(
            job=loaded, ref=_REF, projection_key=_HMAC_KEY, session_factory=SessionLocal,
        )
        assert len(single["failed_rules"]) == len(pseudo_cases)
        for row in single["failed_rules"]:
            assert "delivery_contract_diagnostics" not in row
        dump_single = json.dumps(single, ensure_ascii=False)
        assert "patient_synthetic_123" not in dump_single
        assert "patient.synthetic.123" not in dump_single
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_p1_real_service_worker_db_commit_fresh_session_mixed_batch_and_dual_role_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 service → worker → 067 事务提交 → 关原会话 → 新会话重查 failed_records_json → 全角色/导出/通知/统计端到端证明。

    绝不手拼最终失败记录、绝不直接 INSERT 评估结果、绝不 mock 保存函数。
    """
    from app.core.settings import Settings
    from app.services import (
        sample_programmatic_evidence as prog_ev_mod,
        sichuan_workspace_batch_worker as worker,
    )
    from app.services.luxian_0609 import (
        evidence_snapshot_provider as esp_mod,
        native_basic_timeliness as nbt_mod,
    )
    from app.services.sichuan_qc_service import SichuanQCService

    from app.services.luxian_0609 import rule_decision_settings as task_identity

    db_path = tmp_path / "p1_real_worker_067.db"
    write_engine = sa.create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    WriteSession = sessionmaker(bind=write_engine, autoflush=False, autocommit=False, expire_on_commit=False)

    monkeypatch.setattr(ws_mod, "engine", write_engine)
    monkeypatch.setattr(ws_mod, "_draft_schema", lambda: None)
    monkeypatch.setattr(ws_mod, "_sync_batch_job_parent_columns", lambda **_kw: None)
    monkeypatch.setattr(ws_mod, "_session", WriteSession)
    monkeypatch.setattr(ws_mod, "customer_safe_projection_key", lambda: _HMAC_KEY)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: _HMAC_KEY)
    ws_mod._drafts_table.cache_clear()
    ws_mod._batch_jobs_table.cache_clear()
    ws_mod._record_result_envelopes_table.cache_clear()

    ws = ws_mod.CustomQCWorkspaceService()
    ws._draft_table.metadata.create_all(write_engine)
    ws._batch_job_table.metadata.create_all(write_engine)
    ws._record_result_envelope_table.metadata.create_all(write_engine)
    create_qc_evaluation_items_table(write_engine)

    class _AllowActivation:
        def enforce(self) -> None:
            return None

    monkeypatch.setattr(worker, "get_product_activation_service", lambda: _AllowActivation())

    ref_corrupt = CaseRef(institute_id="INST-P1-W", patient_id="PAT-W-CORRUPT", visit_id="VIS-W-CORRUPT")
    ref_normal = CaseRef(institute_id="INST-P1-W", patient_id="PAT-W-NORMAL", visit_id="VIS-W-NORMAL")
    selected_rules = [_RULE_OK, _RULE_FAIL]

    cfg_for_job = Settings(
        _env_file=None,
        JWT_SECRET="p1-real-worker-secret-32-chars-ok",
        LUXIAN_0609_CUSTOMER_AGGREGATION_ENABLED=True,
        LUXIAN_0609_MAINLINE_RULE_DECISION_ENABLED=True,
        LUXIAN_0609_UNIFIED_ENGINE_ENABLED=True,
        LUXIAN_0609_NATIVE_BASIC_TIMELINESS_ENABLED=True,
        LUXIAN_0609_TRIGGER_GATE_ENABLED=False,
    )
    monkeypatch.setattr(worker, "get_settings", lambda: cfg_for_job)
    monkeypatch.setattr(
        task_identity,
        "_PROCESS_RUNTIME_BUILD",
        {"available": True, "build_id": "p1-worker-test-build", "git_commit": "a" * 40},
    )
    llm_cfg_dict = {
        "provider_code": "alibaba",
        "api_endpoint": "https://example.invalid/llm",
        "api_key": "synthetic-test-secret",
        "model": "p1-worker-stub",
        "source": "test",
    }
    svc_for_meta = SichuanQCService(llm_cfg_dict)

    from app.services.luxian_0609.evaluation_horizon import build_record_evaluation_horizon_snapshot

    records_by_visit = {
        ref_corrupt.visit_id: {
            **ref_corrupt.as_dict(),
            "record_id": ref_corrupt.visit_id,
            "patient_name": "合成病例甲",
            "department": "呼吸内科",
            "scope": "final",
            "admission_datetime": "2026-11-01 08:00:00",
            "discharge_datetime": "2026-11-08 10:00:00",
        },
        ref_normal.visit_id: {
            **ref_normal.as_dict(),
            "record_id": ref_normal.visit_id,
            "patient_name": "合成病例乙",
            "department": "呼吸内科",
            "scope": "final",
            "admission_datetime": "2026-11-01 08:00:00",
            "discharge_datetime": "2026-11-08 10:00:00",
        },
    }
    frozen_horizons = build_record_evaluation_horizon_snapshot(
        list(records_by_visit.values()),
        task_frozen_date="2026-12-10",
    )

    # 1. 经真实 create_batch_job 建单（非直接 INSERT 评估结果）
    draft = {
        "id": "sichuan-rule-library",
        "rule_code": LUXIAN_0609_RULE_SET_KEY,
        "name": "LX0609 混批真实 Worker 端到端",
        "scene": "final",
        "department": "呼吸内科",
    }
    created = ws.create_batch_job(
        draft=draft,
        created_by="admin-owner",
        scope="final",
        filters={
            "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": RULE_SET_VERSION,
            "selected_rule_ids": selected_rules,
            "rule_ids": selected_rules,
            "scoped_customer_rule_ids": selected_rules,
            "active_customer_rule_ids": selected_rules,
            "pending_customer_rule_ids": [],
            "paused_customer_rule_ids": [],
            "record_refs": [ref_corrupt.as_dict(), ref_normal.as_dict()],
            "record_rule_map": {
                ref_corrupt.as_key(): selected_rules,
                ref_normal.as_key(): selected_rules,
            },
            "record_evaluation_snapshot": frozen_horizons,
            "validation_mode": "programmatic",
            "customer_rule_count": len(selected_rules),
            "execution_rule_count": len(selected_rules),
            "pending_rule_count": 0,
            "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
            task_identity.LX0609_TASK_SETTINGS_FILTER_KEY: task_identity.capture_luxian_0609_task_settings(
                task_identity.resolve_mainline_rule_decision_settings(cfg_for_job)
            ),
            task_identity.LX0609_TASK_RUNTIME_FILTER_KEY: task_identity.capture_luxian_0609_task_runtime(svc_for_meta),
        },
        record_ids=[ref_corrupt.visit_id, ref_normal.visit_id],
        record_refs=[ref_corrupt, ref_normal],
        total_records=2,
        draft_ids=selected_rules,
        rule_count=len(selected_rules),
    )
    job_id = str(created["id"])

    # 2. 仅对外部临床数据源与模型做离线替身；规则执行、结果聚合、合同降级、worker 分流与 067 保存全走真实代码
    monkeypatch.setattr(ws, "collect_records", lambda **_kw: list(records_by_visit.values()))
    monkeypatch.setattr(
        ws,
        "hydrate_records_with_medical_text",
        lambda recs: [{**r, "medical_text": "合成病历正文"} for r in recs],
    )
    monkeypatch.setattr(
        worker,
        "load_running_final_bundle",
        lambda **kw: {
            "scene": "final",
            "visit_id": kw["visit_id"],
            "institute_id": kw["institute_id"],
            "patient_id": kw["patient_id"],
            "record_id": kw["visit_id"],
            "source_schema": "cdm",
            "medical_text": "合成病历正文",
            "structured_context": {},
            "document_hits": {},
            "text_available": True,
        },
    )
    monkeypatch.setattr(prog_ev_mod, "_fetch_source_table_fallback_items", lambda *_a, **_k: ([], {}))
    monkeypatch.setattr(prog_ev_mod, "_fetch_detail_service_fallback_items", lambda *_a, **_k: [])

    def _rows_for_visit(visit_id: str, source_key: str) -> tuple[dict[str, Any], ...]:
        pid = ref_corrupt.patient_id if visit_id == ref_corrupt.visit_id else ref_normal.patient_id
        base_ids = {"institute_id": ref_corrupt.institute_id, "patient_id": pid, "visit_id": visit_id}
        if source_key == "inpat_registration":
            return ({**base_ids, "admission_datetime": "2026-11-01 08:00:00", "discharge_datetime": "2026-11-08 10:00:00"},)
        if source_key == "admission_record":
            return (
                {
                    **base_ids,
                    "document_id": f"ADM-{visit_id}",
                    "document_title": "入院记录",
                    "document_status": "Save",
                    "admission_datetime": "2026-11-01 08:00:00",
                    "record_datetime": "2026-11-01 12:00:00",
                    "submit_datetime": "2026-11-01 12:00:00",
                    "record_content": "主诉：发热咳嗽3天。现病史：入院诊断肺炎。",
                },
            )
        if source_key == "first_course_record":
            # 病例甲：10h 超时首程（真实规则判 non_compliant / threshold_exceeded）；病例乙：4h 按时首程（compliant）
            t = "2026-11-01 18:00:00" if visit_id == ref_corrupt.visit_id else "2026-11-01 12:00:00"
            return (
                {
                    **base_ids,
                    "document_id": f"FC-{visit_id}",
                    "document_title": "首次病程记录",
                    "document_status": "Save",
                    "record_datetime": t,
                    "submit_datetime": t,
                    "record_content": "一、病例特点：发热咳嗽3天。二、初步诊断：肺炎。三、诊疗计划：抗感染。",
                },
            )
        return ()

    orig_build_session = esp_mod.build_luxian_0609_evidence_read_session

    def _patched_build_session(**kwargs: Any) -> Any:
        vid = str(kwargs.get("visit_id") or "")

        def _row_reader(**query: Any) -> SnapshotSourceRows:
            skey = str(query["source_key"])
            rows = _rows_for_visit(vid, skey)
            scope = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available",
                "coverage": "unknown",
                "can_judge_clinical_absence": False,
                "row_count": len(rows),
                "publication": "receipt_unverified",
            }
            return SnapshotSourceRows.create(
                source_key=skey, rows=rows, truncated=False, limit_rows=200, material_scope=scope,
            )

        return orig_build_session(**kwargs, row_reader=_row_reader)

    from app.services.luxian_0609 import execution as exec_mod
    monkeypatch.setattr(esp_mod, "build_luxian_0609_evidence_read_session", _patched_build_session)
    monkeypatch.setattr(exec_mod, "build_luxian_0609_evidence_read_session", _patched_build_session)

    # 仅对病例甲的 01-02-01 注入“展示事实损坏”故障，验证真实 finalizer 降级 + 真实 worker 落库；病例乙不受影响
    orig_exec_bt = nbt_mod.execute_luxian_0609_native_basic_timeliness

    def _corrupt_bt_res(res: Any) -> Any:
        from dataclasses import replace as dc_replace
        corrupted_pairs = tuple(
            (
                rid,
                {
                    "verification_kind": "corrupted_unknown",
                    "raw_private_excerpt": "RAW-PRIVATE-EXCERPT-NEVER-LEAK",
                },
            )
            if rid == _RULE_FAIL
            else (rid, facts)
            for rid, facts in res.customer_display_facts
        )
        return dc_replace(res, customer_display_facts=corrupted_pairs)

    def _fault_injected_bt(*args: Any, **kwargs: Any) -> Any:
        res = orig_exec_bt(*args, **kwargs)
        vid = str(kwargs.get("visit_id") or getattr(kwargs.get("evidence_snapshot"), "visit_id", "") or "")
        if vid != ref_corrupt.visit_id:
            return res
        if hasattr(res, "__await__"):
            async def _corrupt_async() -> Any:
                return _corrupt_bt_res(await res)
            return _corrupt_async()
        return _corrupt_bt_res(res)

    monkeypatch.setattr(nbt_mod, "execute_luxian_0609_native_basic_timeliness", _fault_injected_bt)
    monkeypatch.setattr(exec_mod, "execute_luxian_0609_native_basic_timeliness", _fault_injected_bt)

    async def _qc_provider() -> SichuanQCService:
        svc = SichuanQCService(llm_cfg_dict)

        async def _forbid_llm(*_a: Any, **_k: Any) -> Any:
            raise AssertionError("P1 端到端回归禁止调用真实 LLM")

        svc.client.generate = _forbid_llm
        return svc

    # 3. 执行真实 worker 完整主链并提交 067 事务
    await worker.run_sichuan_workspace_batch_job(
        job_id,
        workspace=ws,
        qc_service_provider=_qc_provider,
    )

    # 4. 彻底关闭原写引擎与会话，建立全新独立引擎与新会话重读 DB 落盘数据
    write_engine.dispose()

    read_engine = sa.create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    ReadSession = sessionmaker(bind=read_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    try:
        with ReadSession() as fresh_db:
            raw_row = fresh_db.execute(
                sa.select(
                    ws._batch_job_table.c.status,
                    ws._batch_job_table.c.failed_records_json,
                    ws._batch_job_table.c.summary_json,
                ).where(ws._batch_job_table.c.id == job_id)
            ).mappings().one()
            raw_failures = json.loads(raw_row["failed_records_json"] or "[]")
            assert len(raw_failures) == 1
            persisted_fail = raw_failures[0]
            assert persisted_fail["rule_id"] == _RULE_FAIL
            assert persisted_fail["visit_id"] == ref_corrupt.visit_id
            assert persisted_fail["failure_status"] == "technical_error"
            p_diag = persisted_fail.get("delivery_contract_diagnostics")
            assert isinstance(p_diag, dict), f"真实 worker 落库后缺少诊断: {persisted_fail}"
            assert p_diag["failure_kind"] == "display_facts_contract_violation"
            assert p_diag["original_status"] == "non_compliant"
            assert p_diag["original_reason_code"] == "threshold_exceeded"
            assert p_diag["original_evidence_count"] >= 1
            assert any(
                ev.get("source_type") == "first_course_record"
                for ev in p_diag.get("original_evidence") or []
            )
            assert "合成病历正文" not in json.dumps(p_diag, ensure_ascii=False)
            assert f"FC-{ref_corrupt.visit_id}" not in json.dumps(p_diag, ensure_ascii=False)

        # 5. 新会话下验证真实 FastAPI 全角色接口、通知、CSV 导出、科室统计及混批正常病例
        monkeypatch.setattr(ws_mod, "_session", ReadSession)
        monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda **_kw: ws)
        monkeypatch.setattr(clinical_sources, "prepare_request", lambda *_a, **_k: None)
        monkeypatch.setattr(clinical_sources, "job_matches", lambda *_a, **_k: True)

        users_by_sub = {
            "admin-owner": {
                "id": "admin-owner", "username": "admin_owner", "account": "admin_owner",
                "role": "admin", "roles": ["admin"], "institute_id": ref_corrupt.institute_id,
                "is_active": True, "is_demo_account": False, "token_version": 1,
            },
            "admin-demo": {
                "id": "admin-owner", "username": "demo", "account": "demo",
                "role": "admin", "roles": ["admin"], "institute_id": ref_corrupt.institute_id,
                "is_active": True, "is_demo_account": True, "token_version": 1,
            },
            "doctor-1": {
                "id": "doctor-1", "username": "doctor_1", "account": "doctor_1",
                "role": "doctor", "roles": ["doctor"], "institute_id": ref_corrupt.institute_id,
                "is_active": True, "is_demo_account": False, "token_version": 1,
            },
        }
        monkeypatch.setattr(security_mod, "resolve_user_by_subject", lambda sub: users_by_sub.get(str(sub)))
        monkeypatch.setattr(
            saved_result_access,
            "saved_result_institute_scope",
            lambda _actor_id: ref_corrupt.institute_id,
        )
        monkeypatch.setattr(security_mod, "_load_persistent_user_scope", lambda _uid: None)

        async def _allow_doc(_req: Any, _user: Any) -> None:
            return None

        monkeypatch.setattr(doctor_case_scope, "enforce_doctor_case_access", _allow_doc)

        def _hdr(sub: str) -> dict[str, str]:
            tok = security_mod.create_access_token({"sub": sub, "tv": 1})
            return {"Authorization": f"Bearer {tok}"}

        corrupt_rec_ref = keyed_ref("rec", ref_corrupt.as_key(), hmac_key=_HMAC_KEY)
        normal_rec_ref = keyed_ref("rec", ref_normal.as_key(), hmac_key=_HMAC_KEY)
        client = TestClient(create_app())

        # 5a. 管理员批详情：可见合法受控诊断，且仍为技术失败而非确定问题
        r_adm = client.get(f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}", headers=_hdr("admin-owner"))
        assert r_adm.status_code == 200, r_adm.text
        adm_job = r_adm.json()["data"]
        assert len(adm_job["failed_records"]) == 1
        adm_diag = adm_job["failed_records"][0].get("delivery_contract_diagnostics")
        assert adm_diag is not None
        assert adm_diag["original_status"] == "non_compliant"
        assert adm_diag["original_reason_code"] == "threshold_exceeded"
        assert adm_job["failed_records"][0]["reason_code"] == CUSTOMER_RESULT_CONTRACT_VIOLATION
        assert all(it["status"] != "non_compliant" for it in adm_job.get("items") or [])

        # 5b. 管理员单病例：故障病例带诊断，混批正常病例 2/2 compliant 且无失败
        r_adm_fail = client.get(
            f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{corrupt_rec_ref}/result",
            headers=_hdr("admin-owner"),
        )
        assert r_adm_fail.status_code == 200, r_adm_fail.text
        fail_data = r_adm_fail.json()["data"]
        assert len(fail_data["failed_rules"]) == 1
        assert fail_data["failed_rules"][0]["delivery_contract_diagnostics"]["original_reason_code"] == "threshold_exceeded"
        assert [it["status"] for it in fail_data["items"]] == ["compliant"]

        r_adm_ok = client.get(
            f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{normal_rec_ref}/result",
            headers=_hdr("admin-owner"),
        )
        assert r_adm_ok.status_code == 200, r_adm_ok.text
        ok_data = r_adm_ok.json()["data"]
        assert ok_data.get("failed_rules", []) == []
        assert sorted(it["rule_id"] for it in ok_data["items"]) == sorted(selected_rules)
        assert all(it["status"] == "compliant" for it in ok_data["items"])

        # 5c. 受限演示账号与医生角色：零 failed_records / failed_rules / delivery_contract_diagnostics
        r_demo_batch = client.get(f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}", headers=_hdr("admin-demo"))
        assert r_demo_batch.status_code == 200, r_demo_batch.text
        assert r_demo_batch.json()["data"]["failed_records"] == []
        assert "delivery_contract_diagnostics" not in r_demo_batch.text

        r_demo_rec = client.get(
            f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{corrupt_rec_ref}/result",
            headers=_hdr("admin-demo"),
        )
        assert r_demo_rec.status_code == 200, r_demo_rec.text
        assert r_demo_rec.json()["data"]["failed_rules"] == []
        assert all(it.get("status") != "non_compliant" for it in r_demo_rec.json()["data"].get("items") or [])
        assert "delivery_contract_diagnostics" not in r_demo_rec.text
        assert "threshold_exceeded" not in r_demo_rec.text

        r_doc_batch = client.get(f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}", headers=_hdr("doctor-1"))
        assert r_doc_batch.status_code in (403, 404)
        assert "delivery_contract_diagnostics" not in r_doc_batch.text

        # 5d. CSV 导出：零诊断泄露
        r_csv = client.get(
            f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/export",
            headers=_hdr("admin-owner"),
        )
        assert r_csv.status_code == 200, r_csv.text
        assert "delivery_contract_diagnostics" not in r_csv.text
        assert "display_facts_contract_violation" not in r_csv.text

        # 5e. 通知/概览投影 & 科室统计：技术失败绝不进入医生确定问题通知或缺陷统计
        overview_text = json.dumps(ws_mod.project_batch_job_overview(adm_job), ensure_ascii=False)
        assert "delivery_contract_diagnostics" not in overview_text
        assert "threshold_exceeded" not in overview_text
        loaded_job = ws.get_batch_job(job_id=job_id)
        doc_proj = project_saved_result(
            {"items": loaded_job.get("items") or [], "failed_records": loaded_job.get("failed_records") or []},
            restricted=True,
        )
        assert all(it.get("status") != "non_compliant" for it in doc_proj.get("items") or [])
        assert doc_proj.get("failed_records") == []
        assert "delivery_contract_diagnostics" not in json.dumps(doc_proj, ensure_ascii=False)

        with ReadSession() as stats_db:
            dept_rows = query_department_defect_summary(
                stats_db,
                institute_id=ref_corrupt.institute_id,
            )
            assert len(dept_rows) == 1
            assert dept_rows[0]["total_items"] == 4
            assert dept_rows[0]["evaluated_items"] == 3
            assert dept_rows[0]["defect_items"] == 0
            assert dept_rows[0]["technical_error_items"] == 1
    finally:
        read_engine.dispose()

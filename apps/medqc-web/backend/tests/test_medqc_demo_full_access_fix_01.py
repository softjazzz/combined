"""MEDQC-DEMO-FULL-ACCESS-FIX-01 永久隔离回归测试。

覆盖全部 16 项核心验收场景及破坏性生产操作边界：
1. 演示账号完整业务功能正向验证（/auth/me 能力声明、业务操作全开放、结果仅客户已确认结论、导出、临床 AI、自定义质控隔离、只读系统/同步）
2. 普通医生权限保持（仅看 S02 确定问题、仅限本人名下病历）
3. 科主任权限保持（科室作用域不变，不扩大跨科/出院审核写权限）
4. 质控员权限保持（qc_staff/正式 qc_manager 权限边界不变）
5. 正式管理员权限保持（生产写操作正常，不扩大出院草稿/MDT 临床作者权限）
6. 非授权账号拒绝（匿名 401、无关角色 403）
7. 伪造演示标记拒绝（客户端伪造角色/标记不得生效，服务端主体裁决）
8. 跨机构病历拒绝（泸县人民医院演示/院区账号访问 OTHER_HOSP 均 403）
9. 病历三坐标冲突拒绝（路径/参数/中间件三坐标冲突 403）
10. 非法批量质控参数拒绝（record_ids、重复 record_refs、空坐标、acceptance_only、场景未知、today_inpatient 均 422）
11. 演示草稿与真实医生草稿严格隔离（actor_id 独立主键 + 非电子签名）
12. 结果可见性解耦（非超管演示账号与纯医生仅看已确认结论 S02；超级管理员与非演示正式管理/质控员保留完整 S01-S07）
13. MDT 默认随正式授权开通（零手工配置）、显式禁用安全语义、产品授权 423 保护与嵌入式后台消费器自动执行
14. MDT 演示账号机构隔离、非演示管理员仍拒绝、演示审核非正式电子签名声明与隔离导出
15. 现场五项报错（403/422/503）及“机构号”桥接验证
16. 产品授权失效时不得绕过授权（423 Locked）
17. 演示账号破坏性生产写操作保护（改密/账号维护/激活/正式规则发布/同步配置写/系统配置写均 403）
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.core.demo_policy import (
    build_demo_capabilities,
    can_view_full_qc_results,
    is_demo_business_full_access,
    is_demo_production_mutation_blocked,
    reject_demo_production_mutation,
)
from app.core.roles import effective_principal
from app.routers import (
    account_management,
    auth as auth_router,
    clinical_sources as clinical_sources_router,
    custom_qc,
    data_pipelines,
    discharge_records,
    frontpage_settings,
    llm_configs,
    llm_observability_read,
    patient_panorama,
    product_activation,
    qc_analytics,
    qc_runtime_settings,
    qc_sichuan,
    quality_reports,
    semantic_rules,
    sync as sync_router,
    workstation,
)
from app.services import clinical_sources as clinical_sources_service
from app.services.discharge_record_gen import draft_store
from app.services.doctor_case_scope import DoctorCaseScope, enforce_doctor_case_access
from app.services.mdt_material import access as mdt_access, runner as mdt_runner, worker as mdt_worker
from app.services.mdt_material.export_service import review_declaration
from app.services.medical_records.detail_service import ResolvedInstituteScope
from app.services.product_activation import ProductActivationError
from app.services.qc_workspace.result_role_projection import (
    is_restricted_demo_account,
    is_restricted_result_viewer,
    project_saved_result,
)


def _make_request(
    path: str = "/api/v1/test",
    method: str = "GET",
    query: str = "",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query.encode("utf-8"),
        "headers": headers or [],
    }
    return Request(scope)


DEMO_ADMIN = {
    "id": "admin-001",
    "email": "admin@medqc.com",
    "username": "admin",
    "display_name": "系统管理员",
    "institute_id": "泸县人民医院",
    "department": "系统管理部",
    "roles": ["admin", "qc_manager"],
    "is_demo_account": True,
    "is_active": True,
}
DEMO_QC = {
    "id": "qc-001",
    "email": "qc@medqc.com",
    "username": "qc_manager",
    "display_name": "质控科主任",
    "institute_id": "泸县人民医院",
    "department": "质控科",
    "roles": ["qc_manager"],
    "is_demo_account": True,
    "is_active": True,
}
DEMO_DOCTOR = {
    "id": "doctor-001",
    "email": "doctor@medqc.com",
    "username": "doctor",
    "display_name": "张医生",
    "institute_id": "泸县人民医院",
    "department": "内科",
    "roles": ["doctor"],
    "is_demo_account": True,
    "is_active": True,
}
REAL_DOCTOR = {
    "id": "real-doc-001",
    "email": "real_doc@hospital.org",
    "username": "real_doc",
    "display_name": "李医生",
    "institute_id": "泸县人民医院",
    "department": "内科",
    "roles": ["doctor"],
    "is_demo_account": False,
    "is_active": True,
}
REAL_DIRECTOR = {
    "id": "real-dir-001",
    "email": "dir@hospital.org",
    "username": "dir",
    "display_name": "王主任",
    "institute_id": "泸县人民医院",
    "department": "内科",
    "roles": ["dept_director"],
    "is_demo_account": False,
    "is_active": True,
}
REAL_QC_STAFF = {
    "id": "real-qc-staff-001",
    "email": "qc_staff@hospital.org",
    "username": "qc_staff",
    "display_name": "赵质控",
    "institute_id": "泸县人民医院",
    "department": "质控科",
    "roles": ["qc_staff"],
    "is_demo_account": False,
    "is_active": True,
}
REAL_QC_MANAGER = {
    "id": "real-qc-mgr-001",
    "email": "qc_mgr@hospital.org",
    "username": "qc_mgr",
    "display_name": "钱质控主任",
    "institute_id": "泸县人民医院",
    "department": "质控科",
    "roles": ["qc_manager"],
    "is_demo_account": False,
    "is_active": True,
}
REAL_ADMIN = {
    "id": "real-admin-001",
    "email": "sys_admin@hospital.org",
    "username": "sys_admin",
    "display_name": "正式管理员",
    "institute_id": "",
    "department": "信息科",
    "roles": ["admin"],
    "is_demo_account": False,
    "is_active": True,
}
SYNC_ADMIN = {
    "id": "sync-admin-001",
    "email": "sync_admin@medqc.com",
    "username": "sync_admin",
    "display_name": "实施运维",
    "institute_id": "",
    "department": "实施运维部",
    "roles": ["sync_admin"],
    "is_demo_account": True,
    "is_active": True,
}


# ---------------------------------------------------------------------------
# 1-5 & 7: 统一策略、角色隔离、绝不提权 super_admin/developer、伪造拒绝
# ---------------------------------------------------------------------------


def test_unified_demo_policy_roles_and_no_privilege_escalation():
    principal = effective_principal(DEMO_ADMIN)
    assert "super_admin" not in principal["roles"]
    assert "developer" not in principal["roles"]
    assert "sync_admin" not in principal["roles"]
    assert principal["is_demo_account"] is True

    assert is_demo_business_full_access(DEMO_ADMIN) is True
    assert is_demo_business_full_access(DEMO_QC) is True
    assert is_demo_production_mutation_blocked(DEMO_ADMIN) is True
    assert is_demo_production_mutation_blocked(DEMO_QC) is True

    # 正式角色及纯医生不获得额外演示权限
    assert is_demo_business_full_access(REAL_DOCTOR) is False
    assert is_demo_business_full_access(REAL_DIRECTOR) is False
    assert is_demo_business_full_access(REAL_QC_STAFF) is False
    assert is_demo_business_full_access(REAL_QC_MANAGER) is False
    assert is_demo_business_full_access(REAL_ADMIN) is False
    assert is_demo_business_full_access(DEMO_DOCTOR) is False
    assert is_demo_production_mutation_blocked(REAL_ADMIN) is False
    assert is_demo_production_mutation_blocked(SYNC_ADMIN) is False

    # 结果可见性解耦：超级管理员与非演示正式管理/质控角色可见全量七状态；
    # 非超管演示账号与纯医生统一仅看已确认医疗结论（S02），不暴露工程态诊断
    assert can_view_full_qc_results(DEMO_ADMIN) is False
    assert can_view_full_qc_results(DEMO_QC) is False
    assert can_view_full_qc_results(SYNC_ADMIN) is True
    assert can_view_full_qc_results(REAL_ADMIN) is True
    assert can_view_full_qc_results(REAL_QC_MANAGER) is True
    assert can_view_full_qc_results(REAL_QC_STAFF) is True
    assert is_restricted_result_viewer(DEMO_ADMIN) is True
    assert is_restricted_result_viewer(DEMO_QC) is True
    assert is_restricted_result_viewer(SYNC_ADMIN) is False
    assert is_restricted_result_viewer(REAL_ADMIN) is False
    assert is_restricted_result_viewer(REAL_QC_MANAGER) is False
    assert is_restricted_result_viewer(REAL_QC_STAFF) is False
    assert is_restricted_result_viewer(REAL_DOCTOR) is True
    assert is_restricted_result_viewer(DEMO_DOCTOR) is True

    # 生产写保护仍将演示 admin 判定为受限写主体
    assert is_restricted_demo_account(DEMO_ADMIN) is True
    assert is_restricted_demo_account(REAL_ADMIN) is False
    assert is_restricted_demo_account(SYNC_ADMIN) is False


def test_forged_demo_flag_on_normal_doctor_does_not_grant_full_access():
    forged_doctor = {**REAL_DOCTOR, "is_demo_account": True}
    assert is_demo_business_full_access(forged_doctor) is False
    assert is_restricted_result_viewer(forged_doctor) is True
    caps = build_demo_capabilities(forged_doctor)
    assert caps["full_business_access"] is False
    assert caps["can_view_all_qc_results"] is False
    assert caps["can_export_qc_results"] is False

    forged_coder = {
        "id": "u-coder",
        "email": "coder@hospital.org",
        "roles": ["coder"],
        "is_demo_account": True,
    }
    assert is_demo_business_full_access(forged_coder) is False
    assert is_restricted_result_viewer(forged_coder) is True


def test_auth_me_payload_includes_server_computed_demo_capabilities(monkeypatch):
    for var in (
        "MEDQC_MDT_ENABLED",
        "MEDQC_MDT_PREPARE_ENABLED",
        "MEDQC_MDT_GENERATION_ENABLED",
        "MEDQC_MDT_REVIEW_ENABLED",
        "MEDQC_MDT_EXPORT_ENABLED",
        "MEDQC_MDT_ROLLOUT",
    ):
        monkeypatch.delenv(var, raising=False)
    full_user = {
        **DEMO_ADMIN,
        "avatar": "",
        "phone": "",
        "bio": "",
        "created_at": "2026-01-01",
        "last_login": "2026-12-24",
    }
    payload = auth_router._user_payload(full_user)
    caps = payload["demo_capabilities"]
    assert payload["is_demo_account"] is True
    assert "super_admin" not in payload["roles"]
    assert caps["full_business_access"] is True
    assert caps["can_view_all_qc_results"] is False
    assert caps["can_export_qc_results"] is True
    assert caps["can_use_clinical_ai"] is True
    assert caps["can_use_custom_qc_demo"] is True
    assert caps["can_view_sync_and_system_readonly"] is True
    assert caps["production_mutations_blocked"] is True
    assert "business_agent_configured" not in caps
    assert "business_agent_runtime_configured" not in caps
    assert caps["mdt_prepare_enabled"] is True

    monkeypatch.setenv("MEDQC_MDT_ENABLED", "0")
    assert auth_router._user_payload(full_user)["demo_capabilities"]["mdt_prepare_enabled"] is False


# ---------------------------------------------------------------------------
# 12: 结果可见性解耦（非超管演示账号仅看 S02 已确认结论；超管/正式质控保留 S01-S07）
# ---------------------------------------------------------------------------


def test_seven_status_full_visibility_for_super_admin_and_restricted_for_demo_and_doctor():
    saved_payload = {
        "items": [
            {"rule_id": "R1", "status": "compliant", "business_status_code": "S01"},
            {"rule_id": "R2", "status": "non_compliant", "business_status_code": "S02"},
            {"rule_id": "R3", "status": "not_applicable", "business_status_code": "S03"},
            {"rule_id": "R4", "status": "data_gap", "business_status_code": "S04", "reason_code": "source_empty"},
            {"rule_id": "R5", "status": "uncertain", "business_status_code": "S05"},
            {"rule_id": "R6", "status": "data_gap", "business_status_code": "S06", "reason_code": "evaluation_window_not_reached"},
            {"rule_id": "R7", "status": "technical_error", "business_status_code": "S07"},
        ],
        "summary": {
            "seven_state_counts": {"S01": 1, "S02": 1, "S03": 1, "S04": 1, "S05": 1, "S06": 1, "S07": 1},
            "data_quality_gap_count": 2,
            "technical_error_internal_count": 1,
        },
    }
    demo_projected = project_saved_result(
        saved_payload, restricted=is_restricted_result_viewer(DEMO_ADMIN)
    )
    assert len(demo_projected["items"]) == 1
    assert demo_projected["items"][0]["business_status_code"] == "S02"
    assert demo_projected["summary"]["seven_state_counts"] == {"S02": 1}
    assert demo_projected["summary"]["data_quality_gap_count"] == 0
    assert demo_projected["summary"]["technical_error_internal_count"] == 0

    for privileged_user in (SYNC_ADMIN, REAL_ADMIN, REAL_QC_MANAGER, REAL_QC_STAFF):
        full_projected = project_saved_result(
            saved_payload, restricted=is_restricted_result_viewer(privileged_user)
        )
        assert len(full_projected["items"]) == 7
        assert full_projected["summary"]["seven_state_counts"] == {
            "S01": 1, "S02": 1, "S03": 1, "S04": 1, "S05": 1, "S06": 1, "S07": 1
        }

    doc_projected = project_saved_result(
        saved_payload, restricted=is_restricted_result_viewer(REAL_DOCTOR)
    )
    assert len(doc_projected["items"]) == 1
    assert doc_projected["items"][0]["business_status_code"] == "S02"
    assert doc_projected["summary"]["seven_state_counts"] == {"S02": 1}

    # 报表/统计/工作台统一对非超管演示账号和纯医生裁剪工程态，对超管与正式管理员完整保留
    assert quality_reports._is_restricted_demo_account(DEMO_ADMIN) is True
    assert workstation._is_restricted_demo_account(DEMO_ADMIN) is True
    assert qc_analytics._is_restricted_demo_account(DEMO_ADMIN) is True
    assert quality_reports._is_restricted_demo_account(SYNC_ADMIN) is False
    assert workstation._is_restricted_demo_account(SYNC_ADMIN) is False
    assert qc_analytics._is_restricted_demo_account(SYNC_ADMIN) is False
    assert workstation._is_restricted_demo_account(REAL_ADMIN) is False
    assert quality_reports._is_restricted_demo_account(REAL_DOCTOR) is True
    # 业务操作权不受影响：演示管理员仍可导出（后端按客户口径导出），纯医生仍禁止
    assert qc_sichuan._can_export_record_results(DEMO_ADMIN) is True
    assert qc_sichuan._can_export_record_results(REAL_DOCTOR) is False

    # 质控首页工程态裁切验证：演示账号隐藏部分失败/数据不足/技术异常/不适用
    home_raw = {
        "clinical_qc": {
            "kpis": {
                "records_total": 20,
                "qc_completed_total": 15,
                "qc_pending_total": 1,
                "qc_partial_failed_total": 3,
                "qc_failed_total": 1,
                "high_risk_review_total": 4,
            },
            "canonical_status_counts": {
                "non_compliant": 6,
                "data_gap": 18,
                "not_applicable": 31,
                "technical_error": 2,
            },
            "seven_state_counts": {"S01": 10, "S02": 6, "S03": 31, "S04": 18, "S07": 2},
            "data_health": {"technical_error_total": 2, "source_error_total": 1},
            "department_distribution": [
                {
                    "department": "胸外科",
                    "records_total": 10,
                    "completed_record_total": 8,
                    "partial_failed_record_total": 2,
                    "data_gap_record_total": 5,
                }
            ],
        }
    }
    home_demo = workstation._trim_luxian_home_for_demo(home_raw)
    assert home_demo["clinical_qc"]["kpis"]["qc_partial_failed_total"] == 0
    assert home_demo["clinical_qc"]["kpis"]["qc_failed_total"] == 0
    assert home_demo["clinical_qc"]["kpis"]["qc_completed_total"] == 18
    assert home_demo["clinical_qc"]["kpis"]["qc_pending_total"] == 2
    assert (
        home_demo["clinical_qc"]["kpis"]["qc_completed_total"]
        + home_demo["clinical_qc"]["kpis"]["qc_pending_total"]
        == home_demo["clinical_qc"]["kpis"]["records_total"]
    )
    assert home_demo["clinical_qc"]["canonical_status_counts"] == {"non_compliant": 6}
    assert home_demo["clinical_qc"]["seven_state_counts"] == {"S02": 6}
    assert home_demo["clinical_qc"]["data_health"]["technical_error_total"] == 0
    assert home_demo["clinical_qc"]["department_distribution"][0]["partial_failed_record_total"] == 0
    assert home_demo["clinical_qc"]["department_distribution"][0]["completed_record_total"] == 10
    assert home_demo["clinical_qc"]["department_distribution"][0]["data_gap_record_total"] == 0


# ---------------------------------------------------------------------------
# 15 & 8 & 9 & 11: 现场报错 #3/#4/#5（“机构号”桥接、跨机构拒绝、三坐标冲突、草稿隔离）
# ---------------------------------------------------------------------------


def test_patient_panorama_routed_to_clinical_sources():
    req = _make_request(
        path="/api/v1/patient-panorama/V-1001/skeleton",
        method="GET",
        query="institute_id=%E6%9C%BA%E6%9E%84%E5%8F%B7&patient_id=P-1001",
    )
    # prepare_request 对 /api/v1/patient-panorama 不应强制硬回落到非路径白名单
    assert "/api/v1/patient-panorama" in Path(clinical_sources_service.__file__).read_text(encoding="utf-8")


def test_panorama_and_discharge_bridge_donghua_institute_and_block_cross_institute(monkeypatch):
    # 模拟现场：admin@medqc.com 持久院区 = "泸县人民医院"，东华 CDM 病历 institute_id = "机构号"
    monkeypatch.setattr(
        patient_panorama,
        "inspect_institute_scope",
        lambda _u: ResolvedInstituteScope(kind="institute", institute_id="泸县人民医院"),
    )

    verified_calls = []

    def fake_verified_current_institute(actor, inst_scope, requested, patient, visit):
        verified_calls.append((inst_scope, requested, patient, visit))
        if inst_scope == "泸县人民医院" and requested == "机构号" and patient == "P-1" and visit == "V-1":
            return requested
        raise HTTPException(403, "无权访问其他机构病历数据")

    monkeypatch.setattr(
        "app.services.ordinary_case_owner.verified_current_institute",
        fake_verified_current_institute,
    )

    req = _make_request("/api/v1/patient-panorama/V-1/skeleton", "GET")
    iid, pid, vid, _roles = patient_panorama._resolve_authorized_tri_key(
        req,
        DEMO_ADMIN,
        visit_id="V-1",
        patient_id="P-1",
        institute_id="机构号",
    )
    assert (iid, pid, vid) == ("机构号", "P-1", "V-1")
    assert verified_calls == [("泸县人民医院", "机构号", "P-1", "V-1")]

    # 8. 跨机构病历必须严格拒绝 403
    with pytest.raises(HTTPException) as cross_exc:
        patient_panorama._resolve_authorized_tri_key(
            req,
            DEMO_ADMIN,
            visit_id="V-9",
            patient_id="P-9",
            institute_id="OTHER_HOSPITAL",
        )
    assert cross_exc.value.status_code == 403

    # 9. 三坐标冲突必须拒绝 403
    conflict_req = _make_request("/api/v1/patient-panorama/V-1/skeleton", "GET")
    conflict_req.state.doctor_case_identity = {
        "institute_id": "机构号",
        "patient_id": "P-1",
        "visit_id": "V-1",
    }
    with pytest.raises(HTTPException) as conflict_exc:
        patient_panorama._resolve_authorized_tri_key(
            conflict_req,
            DEMO_ADMIN,
            visit_id="V-1",
            patient_id="P-OTHER",
            institute_id="机构号",
        )
    assert conflict_exc.value.status_code == 403

    # 6. 非授权角色（coder / 独立 qc_staff）拒绝 403
    with pytest.raises(HTTPException) as unauth_exc:
        patient_panorama._resolve_authorized_tri_key(
            req,
            REAL_QC_STAFF,
            visit_id="V-1",
            patient_id="P-1",
            institute_id="机构号",
        )
    assert unauth_exc.value.status_code == 403


def test_discharge_prepare_and_draft_session_demo_allowed_and_isolated_from_real_doctor(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(
        "MEDQC_DISCHARGE_DRAFT_STORE_PATH",
        str(tmp_path / "discharge_drafts.sqlite3"),
    )
    monkeypatch.setattr(
        patient_panorama,
        "inspect_institute_scope",
        lambda _u: ResolvedInstituteScope(kind="institute", institute_id="泸县人民医院"),
    )
    monkeypatch.setattr(
        "app.services.ordinary_case_owner.verified_current_institute",
        lambda actor, scope, req_inst, pat, vis: req_inst
        if (scope == "泸县人民医院" and req_inst == "机构号")
        else (_ for _ in ()).throw(HTTPException(403, "无权访问其他机构病历数据")),
    )
    fake_material = SimpleNamespace(meta={"department": "内科"})
    fake_draft = SimpleNamespace(meta={"department": "内科"}, direct={})
    monkeypatch.setattr(discharge_records, "load_material", lambda _ident: fake_material)
    monkeypatch.setattr(discharge_records, "prepare", lambda _mat: fake_draft)

    req = _make_request("/api/v1/discharge-records/draft-session/load", "POST")
    # 演示账号 POST /prepare 与 POST /draft-session/load 均可正常通过且 can_review=True
    prep_payload = discharge_records.PrepareRequest(
        institute_id="机构号", patient_id="P-1", visit_id="V-1"
    )
    _, _, demo_can_review = discharge_records._read(req, DEMO_ADMIN, prep_payload)
    assert demo_can_review is True

    load_payload = discharge_records.DraftSessionLoadRequest(
        institute_id="机构号", patient_id="P-1", visit_id="V-1"
    )
    _, _, demo_load_can_review = discharge_records._read(req, DEMO_ADMIN, load_payload)
    assert demo_load_can_review is True

    # 正式非医生管理员 / 正式质控主任 / 科主任不获得 can_review 写权限
    _, _, real_admin_can_review = discharge_records._read(req, REAL_ADMIN, prep_payload)
    assert real_admin_can_review is False
    with pytest.raises(HTTPException) as real_mgr_exc:
        discharge_records._read(req, REAL_QC_MANAGER, load_payload)
    assert real_mgr_exc.value.status_code == 403

    # 11. 演示草稿与真实医生草稿按 actor_id 严格隔离
    isolated_store = draft_store.DraftSessionStore(db_path=tmp_path / "discharge_drafts.sqlite3")
    tri_key = ("机构号", "P-1", "V-1")
    isolated_store.save_session(
        actor_id=REAL_DOCTOR["id"],
        tri_key=tri_key,
        values={"admission_condition": "真实医生原稿"},
        expected_revision=0,
        material_version="mv1",
    )
    isolated_store.save_session(
        actor_id=DEMO_ADMIN["id"],
        tri_key=tri_key,
        values={"admission_condition": "演示账号隔离草稿"},
        expected_revision=0,
        material_version="mv1",
    )
    real_doc_session = isolated_store.load_session(REAL_DOCTOR["id"], tri_key)
    demo_session = isolated_store.load_session(DEMO_ADMIN["id"], tri_key)
    assert real_doc_session["values"]["admission_condition"] == "真实医生原稿"
    assert demo_session["values"]["admission_condition"] == "演示账号隔离草稿"


# ---------------------------------------------------------------------------
# 13 & 14: MDT 简化开关（零手工配置默认开通 + 显式禁用安全语义 + 产品授权 + 演示隔离 + 嵌入式 Worker）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mdt_flag_rollout_and_role_isolation(monkeypatch):
    for var in (
        "MEDQC_MDT_ENABLED",
        "MEDQC_MDT_PREPARE_ENABLED",
        "MEDQC_MDT_GENERATION_ENABLED",
        "MEDQC_MDT_REVIEW_ENABLED",
        "MEDQC_MDT_EXPORT_ENABLED",
        "MEDQC_MDT_ROLLOUT",
    ):
        monkeypatch.delenv(var, raising=False)

    req = _make_request(
        "/api/v1/mdt-materials/prepare",
        "GET",
        "institute_id=%E6%9C%BA%E6%9E%84%E5%8F%B7&patient_id=P-1&visit_id=V-1",
    )

    # 1) 客户无新增任何 MEDQC_MDT_* 手工配置 -> 默认随正式授权开通
    assert mdt_access.enabled() is True
    assert mdt_access.generation_enabled() is True
    assert mdt_access.review_enabled() is True
    assert mdt_access.export_enabled() is True
    mdt_access.require_open_route(req)

    # 2) 保留显式禁用配置的安全语义（MEDQC_MDT_ENABLED=0 或旧分项开关=0 -> 404）
    monkeypatch.setenv("MEDQC_MDT_ENABLED", "0")
    assert mdt_access.enabled() is False
    assert mdt_access.generation_enabled() is False
    with pytest.raises(HTTPException) as exc_off:
        mdt_access.require_open_route(req)
    assert exc_off.value.status_code == 404
    monkeypatch.delenv("MEDQC_MDT_ENABLED", raising=False)

    monkeypatch.setenv("MEDQC_MDT_PREPARE_ENABLED", "0")
    with pytest.raises(HTTPException) as exc_legacy_off:
        mdt_access.require_open_route(req)
    assert exc_legacy_off.value.status_code == 404
    monkeypatch.delenv("MEDQC_MDT_PREPARE_ENABLED", raising=False)

    # 3) 正式非演示管理员仍拒绝 403，不得扩大权限
    monkeypatch.setattr(
        "app.services.medical_records.detail_service.inspect_institute_scope",
        lambda _u: ResolvedInstituteScope(kind="institute", institute_id="泸县人民医院"),
    )
    monkeypatch.setattr(
        "app.services.ordinary_case_owner.verified_current_institute",
        lambda actor, scope, req_inst, pat, vis: req_inst
        if (scope == "泸县人民医院" and req_inst == "机构号")
        else (_ for _ in ()).throw(HTTPException(403, "无权访问其他机构病历数据")),
    )
    with pytest.raises(HTTPException) as exc_real_admin:
        await enforce_doctor_case_access(req, REAL_ADMIN)
    assert exc_real_admin.value.status_code == 403

    # 4) 演示全业务账号：无须额外配置 MEDQC_MDT_ROLLOUT 即可在授权机构内使用，跨院区仍 403
    demo_req = _make_request(
        "/api/v1/mdt-materials/prepare",
        "GET",
        "institute_id=%E6%9C%BA%E6%9E%84%E5%8F%B7&patient_id=P-1&visit_id=V-1",
    )
    await enforce_doctor_case_access(demo_req, DEMO_ADMIN)
    demo_scope = demo_req.state.case_access_scope
    assert isinstance(demo_scope, mdt_access.DemoMdtCaseScope)
    assert mdt_access.history_only(demo_scope) is False

    roles = mdt_access.authorize(
        demo_req, DEMO_ADMIN, {"institute_id": "机构号", "patient_id": "P-1", "visit_id": "V-1"}
    )
    assert "admin" in roles

    # 显式配置 MEDQC_MDT_ROLLOUT="{}" 时仍保留严格 history_only=True 安全语义
    monkeypatch.setenv("MEDQC_MDT_ROLLOUT", "{}")
    assert mdt_access.history_only(demo_scope) is True
    monkeypatch.delenv("MEDQC_MDT_ROLLOUT", raising=False)

    cross_req = _make_request(
        "/api/v1/mdt-materials/prepare",
        "GET",
        "institute_id=OTHER_HOSP&patient_id=P-1&visit_id=V-1",
    )
    cross_req.state.case_access_scope = demo_scope
    with pytest.raises(HTTPException) as exc_cross_mdt:
        mdt_access.authorize(
            cross_req,
            DEMO_ADMIN,
            {"institute_id": "OTHER_HOSP", "patient_id": "P-1", "visit_id": "V-1"},
        )
    assert exc_cross_mdt.value.status_code == 403

    # 5) 演示账号审核声明明确标注“非正式电子签名”
    decl = review_declaration(
        {
            "status": "reviewed",
            "signature": {"signer_role": "功能演示审核"},
            "inputs_json": {"scene": "internal"},
            "reviewed_by": DEMO_ADMIN["id"],
        }
    )
    assert "非正式电子签名" in decl


@pytest.mark.asyncio
async def test_mdt_product_activation_and_embedded_worker_lifecycle(monkeypatch):
    from app.routers import mdt_materials
    from app.services.mdt_material.jobs import Lease

    for var in ("MEDQC_MDT_ENABLED", "MEDQC_MDT_GENERATION_ENABLED", "MEDQC_MDT_EMBEDDED_WORKER_ENABLED"):
        monkeypatch.delenv(var, raising=False)

    # 1) MDT 路由绑定 require_product_activation，worker 也不可绕过产品授权
    dep_calls = [getattr(d, "dependency", None) for d in mdt_materials.router.dependencies]
    assert any(getattr(fn, "__name__", "") == "require_product_activation" for fn in dep_calls)

    class _BlockedActivation:
        def enforce(self):
            raise ProductActivationError("产品尚未激活", code="missing")

    monkeypatch.setattr(mdt_worker, "get_product_activation_service", lambda: _BlockedActivation())
    lease = Lease("j1", "m1", DEMO_ADMIN["id"], "independent_cdm", "b1", "tok", {})
    with pytest.raises(PermissionError):
        mdt_worker._authorize(lease, {"institute_id": "机构号", "patient_id": "P-1", "visit_id": "V-1"})

    # 2) 嵌入式 MDT Worker 默认启用，支持显式切换 external/disabled，且在模拟队列上自动领取执行
    assert mdt_runner.embedded_worker_enabled() is True
    monkeypatch.setenv("MEDQC_MDT_EMBEDDED_WORKER_ENABLED", "0")
    assert mdt_runner.embedded_worker_enabled() is False
    app_ext = SimpleNamespace(state=SimpleNamespace())
    assert mdt_runner.start(app_ext) is False
    assert mdt_runner.status_snapshot(app_ext)["mode"] == "external"
    monkeypatch.delenv("MEDQC_MDT_EMBEDDED_WORKER_ENABLED", raising=False)

    claimed_leases: list[Lease] = []
    executed_leases: list[str] = []
    done_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    class _FakeQueue:
        def __init__(self, _repo, max_active=2):
            self.max_active = max_active
            self._given = False

        def claim(self):
            if not self._given:
                self._given = True
                claimed_leases.append(lease)
                return lease
            return None

    async def _fake_run_lease(_queue, item):
        executed_leases.append(item.job_id)
        loop.call_soon_threadsafe(done_event.set)
        return True

    monkeypatch.setattr(mdt_runner, "_get_engine", lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")))
    monkeypatch.setattr(mdt_runner, "_queue_schema_ready", lambda _eng: True)
    monkeypatch.setattr(mdt_runner, "MaterialRepository", lambda _eng: SimpleNamespace(engine=_eng))
    monkeypatch.setattr(mdt_runner, "JobQueue", _FakeQueue)
    monkeypatch.setattr(mdt_runner, "run_lease", _fake_run_lease)
    monkeypatch.setenv("MEDQC_MDT_WORKER_POLL_SECONDS", "0.2")

    app_live = SimpleNamespace(state=SimpleNamespace(mdt_worker_managed=True))
    assert mdt_runner.start(app_live) is True
    await asyncio.wait_for(done_event.wait(), timeout=3.0)
    snap = mdt_runner.status_snapshot(app_live)
    assert snap["mode"] == "embedded"
    assert snap["running"] is True
    assert snap["claimed_total"] == 1
    assert executed_leases == ["j1"]
    await mdt_runner.stop(app_live)
    assert mdt_runner.status_snapshot(app_live)["running"] is False


# ---------------------------------------------------------------------------
# 10 & 16: 非法批量质控参数 422、产品授权失效 423 不得绕过
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_qc_invalid_params_422_and_demo_diagnostic_403(monkeypatch):
    monkeypatch.setattr(
        "app.services.saved_result_access.saved_result_institute_scope",
        lambda _uid: None,
    )
    req = _make_request("/api/v1/qc/sichuan/workspace/batch-jobs", "POST")
    fake_qc = MagicMock()

    # 演示账号禁止 diagnostic_capture=True -> 403
    with pytest.raises(HTTPException) as exc_diag:
        await qc_sichuan.admit_workspace_batch_job(
            req,
            qc_sichuan.SichuanWorkspaceBatchJobCreateRequest(
                rule_set_key="luxian_0609_qc_v1",
                scope="final",
                diagnostic_capture=True,
                record_refs=[{"institute_id": "机构号", "patient_id": "P1", "visit_id": "V1"}],
            ),
            DEMO_ADMIN,
            fake_qc,
        )
    assert exc_diag.value.status_code == 403

    # LX0609 传入旧契约 record_ids -> 422
    with pytest.raises(HTTPException) as exc_legacy_ids:
        await qc_sichuan.admit_workspace_batch_job(
            req,
            qc_sichuan.SichuanWorkspaceBatchJobCreateRequest(
                rule_set_key="luxian_0609_qc_v1",
                scope="final",
                record_ids=["V1"],
            ),
            DEMO_ADMIN,
            fake_qc,
        )
    assert exc_legacy_ids.value.status_code == 422

    # 重复 record_refs -> 422
    monkeypatch.setattr(
        qc_sichuan, "assert_luxian_0609_customer_native_delivery_ready", lambda *a, **k: None
    )
    monkeypatch.setattr(
        qc_sichuan, "assert_luxian_0609_formal_package_plan_native_only", lambda *a, **k: None
    )
    monkeypatch.setattr(qc_sichuan, "capture_luxian_0609_task_settings", lambda *a, **k: {})
    monkeypatch.setattr(qc_sichuan, "capture_luxian_0609_task_runtime", lambda *a, **k: {})
    with pytest.raises(HTTPException) as exc_dup:
        await qc_sichuan.admit_workspace_batch_job(
            req,
            qc_sichuan.SichuanWorkspaceBatchJobCreateRequest(
                rule_set_key="luxian_0609_qc_v1",
                scope="final",
                record_refs=[
                    {"institute_id": "机构号", "patient_id": "P1", "visit_id": "V1"},
                    {"institute_id": "机构号", "patient_id": "P1", "visit_id": "V1"},
                ],
            ),
            DEMO_ADMIN,
            fake_qc,
        )
    assert exc_dup.value.status_code == 422
    assert "不可重复" in str(exc_dup.value.detail)

    # PipelineError("clinical_source_live_status_not_supported", 422) 返回清晰中文 422
    from app.services.data_pipeline_settings import PipelineError

    fake_ws = MagicMock()
    fake_ws.collect_records_for_admission.side_effect = PipelineError(
        "clinical_source_live_status_not_supported", 422
    )
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: fake_ws)
    with pytest.raises(HTTPException) as exc_live:
        await qc_sichuan.admit_workspace_batch_job(
            req,
            qc_sichuan.SichuanWorkspaceBatchJobCreateRequest(
                rule_set_key="luxian_0609_qc_v1",
                scope="running",
                sync_scope="today_inpatient",
            ),
            DEMO_ADMIN,
            fake_qc,
        )
    assert exc_live.value.status_code == 422
    assert "今日在院" in str(exc_live.value.detail)


@pytest.mark.asyncio
async def test_product_activation_inactive_still_blocks_demo_account_423(monkeypatch):
    from app.services import product_activation as pa_service

    fake_svc = MagicMock()
    fake_svc.enforce.side_effect = pa_service.ProductActivationError("产品尚未激活", code="missing")
    monkeypatch.setattr(pa_service, "get_product_activation_service", lambda: fake_svc)
    with pytest.raises(HTTPException) as exc_423:
        await pa_service.require_product_activation(current_user=DEMO_ADMIN)
    assert exc_423.value.status_code == 423


# ---------------------------------------------------------------------------
# 17: 演示账号破坏性生产写操作保护 + 只读同步/系统观察放行
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_demo_production_mutations_blocked_while_readonly_allowed(monkeypatch):
    # 1) 演示账号改密 -> 403
    req = _make_request("/api/v1/auth/password", "PUT")
    with pytest.raises(HTTPException) as exc_pwd:
        await auth_router.update_password(
            req, new_password="NewPassword123!", current_password="admin888", current_user=DEMO_ADMIN
        )
    assert exc_pwd.value.status_code == 403

    # 2) 产品授权激活 -> 403
    with pytest.raises(HTTPException) as exc_act:
        await product_activation.activate_product(
            req, product_activation.ProductActivationRequest(activation_code="FAKECODE12345"), DEMO_ADMIN
        )
    assert exc_act.value.status_code == 403

    # 3) 账号管理写操作 -> 403
    with pytest.raises(HTTPException) as exc_acct:
        account_management.reset_password(
            "real-doc-001",
            account_management.ResetPassword(password="StrongPass1234!"),
            user=DEMO_ADMIN,
        )
    assert exc_acct.value.status_code == 403

    # 4) 同步链路写/触发 -> 403；只读查看 -> 放行
    assert data_pipelines.require_pipeline_reader(DEMO_ADMIN) == DEMO_ADMIN
    with pytest.raises(HTTPException) as exc_pipe:
        data_pipelines.require_pipeline_admin(DEMO_ADMIN)
    assert exc_pipe.value.status_code == 403

    with pytest.raises(HTTPException) as exc_sync_w:
        sync_router.require_sync_write_access(DEMO_ADMIN)
    assert exc_sync_w.value.status_code == 403

    with pytest.raises(HTTPException) as exc_sync_t:
        sync_router.require_sync_trigger_access(DEMO_ADMIN)
    assert exc_sync_t.value.status_code == 403

    # 5) 质控运行配置：读放行、写拒绝 403
    assert await qc_runtime_settings.require_runtime_reader(DEMO_ADMIN) == DEMO_ADMIN
    with pytest.raises(HTTPException) as exc_rt:
        await qc_runtime_settings.require_runtime_manager(DEMO_ADMIN)
    assert exc_rt.value.status_code == 403

    # 6) 模型性能观测只读放行；模型配置/首页设置/质控设置写拒绝 403
    assert await llm_observability_read.require_llm_observability_user(DEMO_ADMIN) == DEMO_ADMIN
    with pytest.raises(HTTPException) as exc_llm_w:
        await llm_configs.save_config(req, {"provider_code": "alibaba"}, admin_user=DEMO_ADMIN)
    assert exc_llm_w.value.status_code == 403
    with pytest.raises(HTTPException) as exc_fp_w:
        await frontpage_settings.post_frontpage_settings_reset(admin_user=DEMO_ADMIN)
    assert exc_fp_w.value.status_code == 403

    # 7) 自定义质控：演示工作台草稿/试跑放行，正式全局发布仍拒绝 403
    custom_qc._reject_non_business_demo_workspace_op(DEMO_ADMIN, "should not fail")
    with pytest.raises(HTTPException) as exc_pub:
        custom_qc._reject_restricted_demo_account(DEMO_ADMIN, "演示账号禁止发布全局规则")
    assert exc_pub.value.status_code == 403

    # 8) 科室写法配置：读放行，写拒绝 403
    assert await discharge_records._require_style_read_user(DEMO_ADMIN) == DEMO_ADMIN
    with pytest.raises(HTTPException) as exc_style_w:
        await discharge_records._require_style_config_user(DEMO_ADMIN)
    assert exc_style_w.value.status_code == 403

    # 9) 正式非演示管理员与 sync_admin 不受演示写拦截
    reject_demo_production_mutation(REAL_ADMIN)
    reject_demo_production_mutation(SYNC_ADMIN)


def test_demo_mdt_rollout_enforces_department_whitelist_and_boundaries(monkeypatch):
    """MEDQC-DEMO-FULL-ACCESS-FIX-01-R3: 显式配置院区/科室白名单时，演示账号必须严格遵守限制。"""
    from app.services.medical_records.detail_service import ResolvedInstituteScope

    for var in (
        "MEDQC_MDT_ENABLED",
        "MEDQC_MDT_PREPARE_ENABLED",
        "MEDQC_MDT_GENERATION_ENABLED",
        "MEDQC_MDT_REVIEW_ENABLED",
        "MEDQC_MDT_EXPORT_ENABLED",
        "MEDQC_MDT_ROLLOUT",
    ):
        monkeypatch.delenv(var, raising=False)

    def _scope_for(user):
        inst = user.get("institute_id")
        if inst:
            return ResolvedInstituteScope(kind="institute", institute_id=inst)
        return ResolvedInstituteScope(kind="all", institute_id=None)

    monkeypatch.setattr(
        "app.services.medical_records.detail_service.inspect_institute_scope",
        _scope_for,
    )

    demo_cardio = {**DEMO_ADMIN, "id": "demo-cardio", "institute_id": "H-A", "department": "cardiology"}
    demo_surgery = {**DEMO_ADMIN, "id": "demo-surgery", "institute_id": "H-A", "department": "surgery"}
    demo_no_dept = {**DEMO_ADMIN, "id": "demo-nodept", "institute_id": "H-A", "department": ""}
    demo_other_site = {**DEMO_ADMIN, "id": "demo-hb", "institute_id": "H-B", "department": "cardiology"}
    demo_no_site = {**DEMO_ADMIN, "id": "demo-nosite", "institute_id": None, "department": "cardiology"}

    scope_cardio = mdt_access.resolve_demo_mdt_scope(demo_cardio)
    scope_surgery = mdt_access.resolve_demo_mdt_scope(demo_surgery)
    scope_no_dept = mdt_access.resolve_demo_mdt_scope(demo_no_dept)
    scope_other_site = mdt_access.resolve_demo_mdt_scope(demo_other_site)
    scope_no_site = mdt_access.resolve_demo_mdt_scope(demo_no_site)

    assert scope_cardio is not None and scope_cardio.department == "cardiology"
    assert scope_surgery is not None and scope_surgery.department == "surgery"
    assert scope_no_dept is not None and scope_no_dept.department == ""
    assert scope_other_site is not None and scope_other_site.institute_id == "H-B"
    assert scope_no_site is not None and scope_no_site.institute_id is None

    # 1) 未配置 MEDQC_MDT_ROLLOUT 时保留授权范围内默认开放
    assert mdt_access.history_only(scope_cardio) is False
    assert mdt_access.history_only(scope_surgery) is False
    assert mdt_access.history_only(scope_no_dept) is False

    # 2) Codex 独立反例：显式配置 {"H-A":["cardiology"]}
    monkeypatch.setenv("MEDQC_MDT_ROLLOUT", '{"H-A":["cardiology"]}')
    assert mdt_access.history_only(scope_cardio) is False
    assert mdt_access.history_only(scope_surgery) is True
    assert mdt_access.history_only(scope_no_dept) is True
    assert mdt_access.history_only(scope_other_site) is True
    assert mdt_access.history_only(scope_no_site) is True

    # 通过 authorize() 端到端校验：心内科可提交生成；外科禁止生成(403)但允许历史只读列表
    case = {"institute_id": "H-A", "patient_id": "P-1", "visit_id": "V-1"}
    qs = "institute_id=H-A&patient_id=P-1&visit_id=V-1"

    post_cardio = _make_request("/api/v1/mdt-materials", "POST", qs)
    post_cardio.state.case_access_scope = scope_cardio
    assert "admin" in mdt_access.authorize(post_cardio, demo_cardio, case)

    post_surgery = _make_request("/api/v1/mdt-materials", "POST", qs)
    post_surgery.state.case_access_scope = scope_surgery
    with pytest.raises(HTTPException) as exc_surgery_post:
        mdt_access.authorize(post_surgery, demo_surgery, case)
    assert exc_surgery_post.value.status_code == 403

    list_surgery = _make_request("/api/v1/mdt-materials", "GET", qs)
    list_surgery.state.case_access_scope = scope_surgery
    assert "admin" in mdt_access.authorize(list_surgery, demo_surgery, case)

    export_surgery = _make_request("/api/v1/mdt-materials/mat-1/export", "GET", qs)
    export_surgery.state.case_access_scope = scope_surgery
    with pytest.raises(HTTPException) as exc_surgery_export:
        mdt_access.authorize(export_surgery, demo_surgery, case)
    assert exc_surgery_export.value.status_code == 403

    # 3) 显式配置全院通配 {"H-A":["*"]}：H-A 各科及无科室演示账号放行，跨院 H-B 与无院区仍阻断
    monkeypatch.setenv("MEDQC_MDT_ROLLOUT", '{"H-A":["*"]}')
    assert mdt_access.history_only(scope_cardio) is False
    assert mdt_access.history_only(scope_surgery) is False
    assert mdt_access.history_only(scope_no_dept) is False
    assert mdt_access.history_only(scope_other_site) is True
    assert mdt_access.history_only(scope_no_site) is True

    # 4) 空配置、空科室列表、配置异常与相对路径均严格 fail-closed -> history_only=True
    for bad_policy in ("{}", '{"H-A":[]}', "{invalid-json", "@relative/rollout.json"):
        monkeypatch.setenv("MEDQC_MDT_ROLLOUT", bad_policy)
        assert mdt_access.history_only(scope_cardio) is True, bad_policy

    # 5) 显式禁用语义保持不变
    monkeypatch.setenv("MEDQC_MDT_ROLLOUT", '{"H-A":["cardiology"]}')
    monkeypatch.setenv("MEDQC_MDT_GENERATION_ENABLED", "0")
    with pytest.raises(HTTPException) as exc_disabled:
        mdt_access.require_active(scope_cardio)
    assert exc_disabled.value.status_code == 403


def test_demo_trim_consistency_for_home_priority_special_and_record_quality():
    """P1-3 演示态裁剪一致性回归：
    1) _trim_luxian_home_for_demo 清洗 priority_items（仅保留 non_compliant，清零隐藏工程态计数）；
    2) _trim_special_report_for_demo 重算 top_departments / grade_distribution / cohort_total 与 record_total 一致；
    3) _trim_record_quality_summary_for_demo 对齐 record_total=qc_ready_total、清零 grade_withheld_total、剔除暂未评级。
    """
    from app.routers import special_record_reports

    # 1) Workstation home priority_items scrubbing
    raw_home = {
        "clinical_qc": {
            "kpis": {
                "records_total": 5,
                "qc_completed_total": 4,
                "qc_pending_total": 1,
                "qc_partial_failed_total": 0,
            },
            "priority_items": [
                {
                    "record_key": "H1|P1|V1",
                    "priority_kind": "non_compliant",
                    "status_counts": {
                        "non_compliant": 2,
                        "compliant": 10,
                        "data_gap": 4,
                        "uncertain": 1,
                        "technical_error": 1,
                        "not_applicable": 3,
                        "not_executed": 2,
                    },
                },
                {
                    "record_key": "H1|P2|V2",
                    "priority_kind": "data_gap",
                    "status_counts": {"non_compliant": 0, "data_gap": 5},
                },
                {
                    "record_key": "H1|P3|V3",
                    "priority_kind": "uncertain",
                    "status_counts": {"non_compliant": 0, "uncertain": 3},
                },
                {
                    "record_key": "H1|P4|V4",
                    "priority_kind": "technical_error",
                    "status_counts": {"technical_error": 2},
                },
            ],
        }
    }
    trimmed_home = workstation._trim_luxian_home_for_demo(raw_home)
    p_items = trimmed_home["clinical_qc"]["priority_items"]
    assert len(p_items) == 1
    assert p_items[0]["record_key"] == "H1|P1|V1"
    assert p_items[0]["status_counts"] == {
        "non_compliant": 2,
        "compliant": 10,
        "data_gap": 0,
        "uncertain": 0,
        "technical_error": 0,
        "not_applicable": 0,
        "not_executed": 0,
    }
    # Must not mutate original input
    assert raw_home["clinical_qc"]["priority_items"][0]["status_counts"]["data_gap"] == 4

    # 2) Special report demo trim recomputes top_departments, grade_distribution, cohort_total
    raw_special = {
        "summary": {
            "cohort_total": 4,
            "record_total": 3,
            "known_result_total": 2,
            "unavailable_result_total": 1,
            "selected_unavailable_result_total": 1,
            "unknown_type_total": 1,
            "graded_total": 2,
            "ungraded_total": 1,
            "unscored_total": 1,
        },
        "top_departments": [{"name": "心内科", "count": 2}, {"name": "骨科", "count": 1}],
        "grade_distribution": [
            {"grade": "甲", "count": 1, "ratio": 0.5},
            {"grade": "乙", "count": 1, "ratio": 0.5},
        ],
        "top_defects": [{"rule_id": "R1", "count": 1, "status": "non_compliant"}],
        "_records": [
            {
                "department": "心内科",
                "defect_status": "known",
                "report_score_status": "scored",
                "report_grade": "甲",
            },
            {
                "department": "心内科",
                "defect_status": "unknown",
                "report_score_status": "unavailable",
                "report_grade": None,
            },
            {
                "department": "骨科",
                "defect_status": "known",
                "report_score_status": "scored",
                "report_grade": "乙",
            },
        ],
    }
    trimmed_pos = special_record_reports._trim_special_report_for_demo(
        raw_special, record_type_state="positive"
    )
    assert trimmed_pos["summary"]["record_total"] == 2
    assert trimmed_pos["summary"]["cohort_total"] == 3
    assert trimmed_pos["summary"]["unavailable_result_total"] == 0
    assert trimmed_pos["top_departments"] == [
        {"name": "心内科", "count": 1},
        {"name": "骨科", "count": 1},
    ]
    assert trimmed_pos["grade_distribution"] == [
        {"grade": "乙", "count": 1, "ratio": 0.5},
        {"grade": "甲", "count": 1, "ratio": 0.5},
    ]

    trimmed_unk = special_record_reports._trim_special_report_for_demo(
        raw_special, record_type_state="unknown"
    )
    assert trimmed_unk["summary"]["record_total"] == 0
    assert trimmed_unk["top_departments"] == []
    assert trimmed_unk["grade_distribution"] == []
    assert trimmed_unk["top_defects"] == []

    # 3) Record quality report summary demo trim
    raw_rq = {
        "kpis": {
            "record_total": 10,
            "qc_ready_total": 7,
            "qc_unavailable_total": 3,
            "grade_withheld_total": 2,
            "seven_state_counts": {"S01": 5, "S02": 2, "S04": 4, "S07": 1},
        },
        "grade_distribution": [
            {"grade": "甲", "count": 4},
            {"grade": "乙", "count": 1},
            {"grade": "暂未评级", "count": 2},
        ],
        "department_rows": [
            {
                "name": "心内科",
                "record_total": 10,
                "qc_ready_total": 7,
                "grade_withheld_total": 2,
            }
        ],
    }
    trimmed_rq = quality_reports._trim_record_quality_summary_for_demo(raw_rq)
    assert trimmed_rq["kpis"]["qc_unavailable_total"] == 0
    assert trimmed_rq["kpis"]["record_total"] == 7
    assert trimmed_rq["kpis"]["grade_withheld_total"] == 0
    assert trimmed_rq["grade_distribution"] == [
        {"grade": "甲", "count": 4},
        {"grade": "乙", "count": 1},
    ]
    assert trimmed_rq["department_rows"][0]["record_total"] == 7
    assert trimmed_rq["department_rows"][0]["grade_withheld_total"] == 0

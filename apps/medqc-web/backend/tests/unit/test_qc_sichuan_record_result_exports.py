import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.access_control import enforce_default_auth
from app.core.security import get_current_user
from app.routers import qc_sichuan
from app.database.models.v36_reports import SysUser
from test_qc_record_read_permissions import persistent_accounts


@pytest.fixture
def client(persistent_accounts):
    app = FastAPI()
    app.include_router(qc_sichuan.router)
    app.state.synthetic_sessions = persistent_accounts
    with TestClient(app) as client:
        yield client


class _Workspace:
    def __init__(self, *, record_count: int = 1):
        self.record_count = record_count
        self.latest_calls = []
        self.bulk_calls = []

    def collect_records(self, **kwargs):
        self.collect_kwargs = kwargs
        record_refs = kwargs.get("record_refs")
        if record_refs:
            return [
                {
                    "institute_id": ref["institute_id"],
                    "patient_id": ref["patient_id"],
                    "visit_id": ref["visit_id"],
                    "patient_name": f"患者{index}",
                    "department": "重症医学科（ICU）",
                    "doctor": "李医生",
                    "scope": kwargs.get("scope"),
                }
                for index, ref in enumerate(record_refs)
            ]
        return [
            {
                "institute_id": "H-1",
                "patient_id": f"P-{index}",
                "visit_id": f"V-{index}",
                "patient_name": f"患者{index}",
                "department": "重症医学科（ICU）",
                "doctor": "李医生",
                "scope": "final",
            }
            for index in range(self.record_count)
        ]

    def count_records(self, **kwargs):
        self.count_kwargs = kwargs
        return self.record_count

    def get_latest_luxian_0609_record_result(self, **kwargs):
        self.latest_calls.append(kwargs)
        return {
            "schema_version": "lx0609-single-record-result-v1",
            "state": "ready",
            "record_ref": "rec-safe",
            "job_id": "job-safe",
            "rule_set_key": "luxian_0609_qc_v1",
            "rule_set_version": "2026-06-09",
            "expected_rule_count": 1,
            "result_rule_count": 1,
            "is_complete": True,
            "items": [
                {
                    "rule_id": "LX0609-01-01-01",
                    "rule_name": "入院记录及时完成",
                    "source_document": "入院记录",
                    "qc_point": "入院后24小时内完成",
                    "status": "non_compliant",
                    "conclusion": "未在规定时限内完成。",
                }
            ],
        }

    def build_latest_luxian_0609_record_result_dtos(self, *, record_refs):
        self.bulk_calls.append(record_refs)
        return {
            (ref["institute_id"], ref["patient_id"], ref["visit_id"]): {
                "schema_version": "lx0609-single-record-result-v1",
                "state": "ready",
                "record_ref": f"rec-{ref['visit_id']}",
                "job_id": "job-safe",
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": "2026-06-09",
                "expected_rule_count": 1,
                "result_rule_count": 1,
                "is_complete": True,
                "items": [
                    {
                        "rule_id": "LX0609-01-01-01",
                        "source_document": "入院记录",
                        "qc_point": "入院后24小时内完成",
                        "status": "non_compliant",
                        "conclusion": "未在规定时限内完成。",
                    }
                ],
            }
            for ref in record_refs
        }


def _authorize(client, *, email="qc-admin@hospital.local", roles=None, is_demo_account=None):
    async def _auth_gate():
        return None

    user = {"id": "u-admin", "email": email, "roles": roles or ["admin"]}
    with client.app.state.synthetic_sessions.begin() as session:
        actor = session.get(SysUser, "u-admin")
        actor.role = user["roles"][0]
        actor.roles_json = None
        actor.institute_id = (
            None
            if set(user["roles"]) & {"admin", "super_admin", "sync_admin"}
            else "H-1"
        )
    if is_demo_account is not None:
        user["is_demo_account"] = is_demo_account
    client.app.dependency_overrides[enforce_default_auth] = _auth_gate
    client.app.dependency_overrides[get_current_user] = lambda: user


def test_single_record_html_export_uses_exact_coordinates(client, monkeypatch):
    _authorize(client)
    workspace = _Workspace()
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.get(
        "/api/v1/qc/sichuan/workspace/records/V-0/latest-result/export",
        params={"institute_id": "H-1", "patient_id": "P-0"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "attachment" in response.headers["content-disposition"]
    assert "单病历质控结果" in response.text
    assert workspace.latest_calls == [
        {"institute_id": "H-1", "patient_id": "P-0", "visit_id": "V-0"}
    ]


def test_current_filter_excel_export_freezes_server_records_and_latest_canonical(client, monkeypatch):
    _authorize(client)
    workspace = _Workspace(record_count=2)
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.post(
        "/api/v1/qc/sichuan/workspace/records/export",
        json={
            "scope": "final",
            "department": "重症医学科（ICU）",
            "doctor": "李医生",
            "date_field": "discharge",
            "start_date": "2026-07-01",
            "end_date": "2026-07-31",
            "keyword": "患者",
        },
    )

    assert response.status_code == 200
    assert response.content.startswith(b"PK")
    assert workspace.collect_kwargs == {
        "scope": "final",
        "department": "重症医学科（ICU）",
        "doctor": "李医生",
        "date_field": "discharge",
        "start_date": "2026-07-01",
        "end_date": "2026-07-31",
        "keyword": "患者",
    }
    assert workspace.count_kwargs == workspace.collect_kwargs
    assert workspace.latest_calls == []
    assert len(workspace.bulk_calls) == 1
    assert workspace.bulk_calls[0] == [
        {"institute_id": "H-1", "patient_id": "P-0", "visit_id": "V-0"},
        {"institute_id": "H-1", "patient_id": "P-1", "visit_id": "V-1"},
    ]


def test_selected_record_excel_export_uses_exact_coordinates_without_counting_filter_scope(client, monkeypatch):
    _authorize(client)
    workspace = _Workspace(record_count=99)
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.post(
        "/api/v1/qc/sichuan/workspace/records/export",
        json={
            "scope": "final",
            "date_field": "discharge",
            "record_refs": [
                {"institute_id": "H-1", "patient_id": "P-7", "visit_id": "V-7"},
                {"institute_id": "H-2", "patient_id": "P-8", "visit_id": "V-8"},
            ],
        },
    )

    assert response.status_code == 200
    assert response.content.startswith(b"PK")
    assert not hasattr(workspace, "count_kwargs")
    assert workspace.collect_kwargs == {
        "scope": "final",
        "department": None,
        "doctor": None,
        "date_field": "discharge",
        "start_date": None,
        "end_date": None,
        "keyword": None,
        "record_refs": [
            {"institute_id": "H-1", "patient_id": "P-7", "visit_id": "V-7"},
            {"institute_id": "H-2", "patient_id": "P-8", "visit_id": "V-8"},
        ],
    }
    assert workspace.bulk_calls == [
        [
            {"institute_id": "H-1", "patient_id": "P-7", "visit_id": "V-7"},
            {"institute_id": "H-2", "patient_id": "P-8", "visit_id": "V-8"},
        ]
    ]


@pytest.mark.parametrize(
    "record_refs",
    [
        [{"institute_id": "H-1", "patient_id": "", "visit_id": "V-1"}],
        [
            {"institute_id": "H-1", "patient_id": "P-1", "visit_id": "V-1"},
            {"institute_id": "H-1", "patient_id": "P-1", "visit_id": "V-1"},
        ],
    ],
)
def test_selected_record_excel_rejects_incomplete_or_duplicate_coordinates(
    client, monkeypatch, record_refs
):
    _authorize(client)
    workspace = _Workspace()
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.post(
        "/api/v1/qc/sichuan/workspace/records/export",
        json={"scope": "final", "date_field": "discharge", "record_refs": record_refs},
    )

    assert response.status_code == 422
    assert not hasattr(workspace, "collect_kwargs")
    assert workspace.bulk_calls == []


def test_selected_record_excel_rejects_when_loaded_records_do_not_match_selection(client, monkeypatch):
    _authorize(client)
    workspace = _Workspace()
    workspace.collect_records = lambda **_kwargs: [
        {
            "institute_id": "H-1",
            "patient_id": "P-other",
            "visit_id": "V-other",
        }
    ]
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.post(
        "/api/v1/qc/sichuan/workspace/records/export",
        json={
            "scope": "final",
            "date_field": "discharge",
            "record_refs": [
                {"institute_id": "H-1", "patient_id": "P-1", "visit_id": "V-1"}
            ],
        },
    )

    assert response.status_code == 422
    assert workspace.bulk_calls == []


def test_current_filter_excel_rejects_more_than_one_thousand_records(client, monkeypatch):
    _authorize(client)
    workspace = _Workspace(record_count=1001)
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.post(
        "/api/v1/qc/sichuan/workspace/records/export",
        json={"scope": "final", "date_field": "discharge"},
    )

    assert response.status_code == 422
    assert not hasattr(workspace, "collect_kwargs")
    assert workspace.latest_calls == []


def test_current_filter_excel_rechecks_loaded_count_after_scope_changes(client, monkeypatch):
    _authorize(client)
    workspace = _Workspace(record_count=1001)
    workspace.count_records = lambda **_kwargs: 1000
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.post(
        "/api/v1/qc/sichuan/workspace/records/export",
        json={"scope": "final", "date_field": "discharge"},
    )

    assert response.status_code == 422
    assert workspace.bulk_calls == []


@pytest.mark.parametrize(
    ("email", "roles", "is_demo_account", "expected_status"),
    [
        ("admin@medqc.com", ["admin"], False, 200),
        ("qc@medqc.com", ["qc_manager"], False, 200),
        ("sync_admin@medqc.com", ["sync_admin"], True, 200),
        ("admin@medqc.com", ["admin"], True, 200),
        ("qc@medqc.com", ["qc_manager"], True, 200),
    ],
)
def test_builtin_demo_management_account_can_export_record_results(
    client, monkeypatch, email, roles, is_demo_account, expected_status
):
    _authorize(client, email=email, roles=roles, is_demo_account=is_demo_account)
    workspace = _Workspace()
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.get(
        "/api/v1/qc/sichuan/workspace/records/V-0/latest-result/export",
        params={"institute_id": "H-1", "patient_id": "P-0"},
    )

    assert response.status_code == expected_status
    if expected_status == 200:
        assert workspace.latest_calls == [
            {"institute_id": "H-1", "patient_id": "P-0", "visit_id": "V-0"}
        ]
    else:
        assert workspace.latest_calls == []


def test_builtin_demo_doctor_still_cannot_export_record_results(client, monkeypatch):
    _authorize(
        client,
        email="doctor@medqc.com",
        roles=["doctor"],
        is_demo_account=True,
    )
    workspace = _Workspace()
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    response = client.get(
        "/api/v1/qc/sichuan/workspace/records/V-0/latest-result/export",
        params={"institute_id": "H-1", "patient_id": "P-0"},
    )

    assert response.status_code == 403
    assert workspace.latest_calls == []


@pytest.mark.parametrize("selected", [False, True])
def test_manager_export_rejects_foreign_institute_before_results(client, monkeypatch, selected):
    _authorize(client, roles=["qc_manager"])
    workspace = _Workspace()
    if not selected:
        workspace.collect_records = lambda **kwargs: [
            {"institute_id": "H-2", "patient_id": "P", "visit_id": "V"}
        ]
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)
    payload = {"scope": "final", "date_field": "discharge"}
    if selected:
        payload["record_refs"] = [{"institute_id": "H-2", "patient_id": "P", "visit_id": "V"}]
    response = client.post("/api/v1/qc/sichuan/workspace/records/export", json=payload)
    assert response.status_code == 403
    assert workspace.bulk_calls == workspace.latest_calls == []
    if selected:
        assert not hasattr(workspace, "collect_kwargs")


def test_manager_can_export_own_institute(client, monkeypatch):
    _authorize(client, roles=["qc_manager"])
    workspace = _Workspace()
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)
    response = client.post("/api/v1/qc/sichuan/workspace/records/export",
                           json={"scope": "final", "date_field": "discharge"})
    assert response.status_code == 200
    assert len(workspace.bulk_calls) == 1


def test_demo_admin_exports_hide_engineering_states_while_super_admin_preserves_full_view(
    client, monkeypatch
):
    from io import BytesIO
    from openpyxl import load_workbook

    mixed_result = {
        "schema_version": "lx0609-single-record-result-v1",
        "state": "ready",
        "execution_status": "partial_failed",
        "failed_rule_count": 1,
        "failed_rule_ids": ["LX0609-04-01-01"],
        "record_ref": "rec-mixed",
        "job_id": "job-mixed",
        "rule_set_key": "luxian_0609_qc_v1",
        "rule_set_version": "2026-06-09",
        "expected_rule_count": 52,
        "result_rule_count": 51,
        "is_complete": False,
        "items": [
            {
                "rule_id": "LX0609-01-01-01",
                "rule_name": "入院记录及时完成",
                "source_document": "入院记录",
                "qc_point": "入院后24小时内完成",
                "status": "non_compliant",
                "conclusion": "超过24小时完成。",
            },
            {
                "rule_id": "LX0609-06-01-03",
                "rule_name": "检查报告记录",
                "source_document": "检查报告",
                "qc_point": "异常结果分析",
                "status": "data_gap",
                "conclusion": "检查表为空。",
            },
            {
                "rule_id": "LX0609-04-02-01",
                "rule_name": "手术安全核查",
                "source_document": "手术记录",
                "qc_point": "围术期核查",
                "status": "not_applicable",
                "conclusion": "无手术。",
            },
            {
                "rule_id": "LX0609-08-02-02",
                "rule_name": "上级医师同意出院",
                "source_document": "查房记录",
                "qc_point": "出院审批",
                "status": "technical_error",
                "conclusion": "模型超时。",
            },
        ],
    }
    clean_gap_only_result = {
        **mixed_result,
        "items": [mixed_result["items"][1], mixed_result["items"][2]],
    }
    workspace = _Workspace(record_count=2)
    workspace.get_latest_luxian_0609_record_result = lambda **_kwargs: dict(mixed_result)
    workspace.build_latest_luxian_0609_record_result_dtos = lambda *, record_refs: {
        (record_refs[0]["institute_id"], record_refs[0]["patient_id"], record_refs[0]["visit_id"]): dict(mixed_result),
        (record_refs[1]["institute_id"], record_refs[1]["patient_id"], record_refs[1]["visit_id"]): dict(clean_gap_only_result),
    }
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)

    # 1. 功能演示账号：200 可导出，但 HTML 与 Excel 零露出数据不足/不适用/技术异常/未全部完成/失败项
    _authorize(client, email="admin@medqc.com", roles=["admin"], is_demo_account=True)
    demo_html = client.get(
        "/api/v1/qc/sichuan/workspace/records/V-0/latest-result/export",
        params={"institute_id": "H-1", "patient_id": "P-0"},
    )
    assert demo_html.status_code == 200
    assert "确定问题 1" in demo_html.text
    assert "超过24小时完成" in demo_html.text
    for forbidden in ("数据不足", "不适用", "技术异常", "未全部完成", "暂停占位", "暂未评级", "LX0609-04-01-01"):
        assert forbidden not in demo_html.text

    demo_xlsx = client.post(
        "/api/v1/qc/sichuan/workspace/records/export",
        json={"scope": "final", "date_field": "discharge"},
    )
    assert demo_xlsx.status_code == 200
    demo_wb = load_workbook(BytesIO(demo_xlsx.content))
    assert demo_wb.sheetnames == ["导出说明", "病历汇总", "需处理明细"]
    demo_all_text = "\n".join(
        str(cell)
        for ws in demo_wb.worksheets
        for row in ws.iter_rows(values_only=True)
        for cell in row
        if cell is not None
    )
    assert "需优先复核" in demo_all_text
    assert "已合规" in demo_all_text
    for forbidden in ("数据不足", "不适用", "技术异常", "未全部完成", "暂停占位", "暂未评级", "可评价覆盖率"):
        assert forbidden not in demo_all_text

    # 2. 超级管理员：继续保留完整七状态、部分失败与全部规则结果表
    _authorize(client, email="super@medqc.com", roles=["super_admin"], is_demo_account=True)
    super_html = client.get(
        "/api/v1/qc/sichuan/workspace/records/V-0/latest-result/export",
        params={"institute_id": "H-1", "patient_id": "P-0"},
    )
    assert super_html.status_code == 200
    assert "数据不足" in super_html.text
    assert "本次质控未全部完成" in super_html.text

    super_xlsx = client.post(
        "/api/v1/qc/sichuan/workspace/records/export",
        json={"scope": "final", "date_field": "discharge"},
    )
    assert super_xlsx.status_code == 200
    super_wb = load_workbook(BytesIO(super_xlsx.content))
    assert "全部规则结果" in super_wb.sheetnames
    super_headers = [cell.value for cell in super_wb["病历汇总"][1]]
    assert "数据不足" in super_headers
    assert "不适用" in super_headers
    assert "技术异常" in super_headers

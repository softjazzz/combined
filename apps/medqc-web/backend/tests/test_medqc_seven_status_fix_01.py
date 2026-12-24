"""MEDQC-SEVEN-STATUS-FIX-01 永久回归测试：七状态持久化、历史兼容、API、统计与导出全链路一致性。"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime

import openpyxl
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.routers import qc_analytics as qc_analytics_router
from app.routers import quality_reports as quality_reports_router
from app.routers import workstation as workstation_router
from app.services import custom_qc_workspace_service as workspace_service_module
from app.services import luxian_0609_result_export_service as single_export_service
from app.services import record_quality_report_service as report_service
from app.services.luxian_0609.customer_renderer import (
    SEVEN_STATE_FIELD_KEYS,
    SEVEN_STATE_ORDER,
    ensure_seven_state_fields,
    project_seven_state_status,
    summarize_seven_state_counts,
)
from app.services.luxian_0609_result_schema import CUSTOMER_SCHEMA_VERSION
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.qc_workspace.canonical_result_store import (
    CANONICAL_RESULT_DELIVERY_MODE,
    CanonicalResultStore,
    RECORD_RESULT_ENVELOPE_SCHEMA,
    envelope_item_from_rule_result,
)
from app.services.qc_workspace.export_service import (
    _seven_state_and_dedup_columns,
    render_customer_safe_csv,
    render_customer_safe_html,
    render_customer_safe_workbook,
)
from app.services.qc_workspace.result_role_projection import project_saved_result


def _sample_seven_state_items() -> list[dict]:
    """构造覆盖全部 S01-S07 七态的脱敏规则项（1 条/态），严格符合客户交付字段合同。"""
    items = [
        {
            "schema_version": CUSTOMER_SCHEMA_VERSION,
            "rule_id": "LX0609-01-01-02",
            "rule_name": "主诉能导出第一诊断",
            "source_document": "入院记录",
            "status": "compliant",
            "result_status": "compliant",
            "display_status": "compliant",
            "is_compliant": True,
            "reason_code": "requirement_satisfied",
            "conclusion": "主诉能导出第一诊断",
        },
        {
            "schema_version": CUSTOMER_SCHEMA_VERSION,
            "rule_id": "LX0609-01-02-02",
            "rule_name": "首次病程含鉴别诊断与诊疗计划",
            "source_document": "首次病程记录",
            "status": "non_compliant",
            "result_status": "non_compliant",
            "display_status": "non_compliant",
            "is_compliant": False,
            "reason_code": "requirement_violated",
            "conclusion": "首次病程缺少明确鉴别诊断依据",
            "criterion_results": [
                {
                    "criterion_id": "requirement_check",
                    "kind": "semantic_relation",
                    "status": "failed",
                    "reason_code": "requirement_violated",
                }
            ],
            "evidence": [{"source_type": "first_course_record", "source_ref": "src_" + "a" * 24}],
        },
        {
            "schema_version": CUSTOMER_SCHEMA_VERSION,
            "rule_id": "LX0609-04-01-01",
            "rule_name": "术前小结",
            "source_document": "术前小结",
            "status": "not_applicable",
            "result_status": "not_applicable",
            "display_status": "not_applicable",
            "is_compliant": None,
            "reason_code": "no_surgery_event",
            "conclusion": "非手术患者不适用",
        },
        {
            "schema_version": CUSTOMER_SCHEMA_VERSION,
            "rule_id": "LX0609-03-01-05",
            "rule_name": "会诊意见记录",
            "source_document": "会诊记录",
            "status": "data_gap",
            "result_status": "data_gap",
            "display_status": "data_gap",
            "is_compliant": None,
            "reason_code": "source_empty",
            "conclusion": "未取得有效会诊记录",
        },
        {
            "schema_version": CUSTOMER_SCHEMA_VERSION,
            "rule_id": "LX0609-08-01-04",
            "rule_name": "恶性肿瘤后续治疗计划",
            "source_document": "出院记录",
            "status": "data_gap",
            "result_status": "data_gap",
            "display_status": "data_gap",
            "is_compliant": None,
            "reason_code": "manual_review_required",
            "conclusion": "恶性肿瘤诊断存在冲突，需人工复核",
        },
        {
            "schema_version": CUSTOMER_SCHEMA_VERSION,
            "rule_id": "LX0609-06-02-01",
            "rule_name": "病理报告完整性",
            "source_document": "病理报告",
            "status": "data_gap",
            "result_status": "data_gap",
            "display_status": "data_gap",
            "is_compliant": None,
            "reason_code": "evaluation_window_not_mature",
            "conclusion": "病理报告尚未到期",
        },
        {
            "schema_version": CUSTOMER_SCHEMA_VERSION,
            "rule_id": "LX0609-08-02-02",
            "rule_name": "上级医师同意出院",
            "source_document": "病程记录",
            "status": "technical_error",
            "result_status": "technical_error",
            "display_status": "technical_error",
            "is_compliant": None,
            "reason_code": "evidence_grounding_failed",
            "conclusion": "模型证据引用校验失败",
        },
    ]
    for item in items:
        rule_def = get_luxian_0609_rule(item["rule_id"]) or {}
        if rule_def.get("rule_version"):
            item["rule_version"] = str(rule_def["rule_version"])
    return items


def _with_seven_state(item: dict) -> dict:
    return {**item, **ensure_seven_state_fields(item)}


def _create_envelope_table(engine):
    metadata = sa.MetaData()
    table = sa.Table(
        "luxian_0609_record_result_envelopes",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("root_job_id", sa.String(36), nullable=False),
        sa.Column("created_by", sa.String(64)),
        sa.Column("record_id", sa.String(64), nullable=False),
        sa.Column("institute_id", sa.String(64), nullable=False),
        sa.Column("patient_id", sa.String(64), nullable=False),
        sa.Column("visit_id", sa.String(64), nullable=False),
        sa.Column("rule_set_key", sa.String(64), nullable=False),
        sa.Column("rule_set_version", sa.String(64), nullable=False),
        sa.Column("envelope_json", sa.Text, nullable=False),
        sa.Column("result_count", sa.Integer, nullable=False, default=0),
        sa.Column("created_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime),
    )
    metadata.create_all(engine)
    return table


def test_canonical_store_persists_seven_state_fields_and_reconstructs_historical_without_mutation():
    """验证 envelope_json 持久化保留全部 6 个七态字段，且历史缺失记录读取时安全重建不改写原库。"""
    engine = create_engine("sqlite:///:memory:")
    table = _create_envelope_table(engine)
    factory = sessionmaker(bind=engine)
    store = CanonicalResultStore(table)

    raw_items = _sample_seven_state_items()
    # 1) 验证持久化白名单保留全部 6 个七态字段（含全部 S01-S07）
    persisted_items = [envelope_item_from_rule_result(item) for item in raw_items]
    for item in persisted_items:
        for field in SEVEN_STATE_FIELD_KEYS:
            assert field in item, f"持久化白名单漏掉七态字段: {field}"
    assert summarize_seven_state_counts(persisted_items) == {code: 1 for code in SEVEN_STATE_ORDER}

    # 2) 验证真实数据库写入 + 历史遗留 envelope（不含 business_status*）只读重建不改写原库
    now = datetime(2026, 12, 20, 10, 0, 0)
    with factory() as session:
        new_envelope_payload = json.dumps(
            {
                "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
                "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
                "record_id": "V1",
                "record_ref": "rec_" + "1" * 24,
                "job_id": "job-new-001",
                "root_job_id": "job-new-001",
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": "v1",
                "items": persisted_items,
            },
            ensure_ascii=False,
        )
        legacy_items = [
            {k: v for k, v in item.items() if k not in SEVEN_STATE_FIELD_KEYS}
            for item in persisted_items
        ]
        legacy_payload = json.dumps(
            {
                "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
                "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
                "record_id": "V2",
                "record_ref": "rec_" + "2" * 24,
                "job_id": "job-legacy-001",
                "root_job_id": "job-legacy-001",
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": "v1",
                "items": legacy_items,
            },
            ensure_ascii=False,
        )
        session.execute(
            table.insert(),
            [
                {
                    "id": "env-new-1",
                    "job_id": "job-new-001",
                    "root_job_id": "job-new-001",
                    "created_by": "tester",
                    "record_id": "V1",
                    "institute_id": "H1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "rule_set_key": "luxian_0609_qc_v1",
                    "rule_set_version": "v1",
                    "envelope_json": new_envelope_payload,
                    "result_count": len(persisted_items),
                    "created_at": now,
                    "updated_at": now,
                },
                {
                    "id": "env-legacy-1",
                    "job_id": "job-legacy-001",
                    "root_job_id": "job-legacy-001",
                    "created_by": "tester",
                    "record_id": "V2",
                    "institute_id": "H1",
                    "patient_id": "P2",
                    "visit_id": "V2",
                    "rule_set_key": "luxian_0609_qc_v1",
                    "rule_set_version": "v1",
                    "envelope_json": legacy_payload,
                    "result_count": len(legacy_items),
                    "created_at": now,
                    "updated_at": now,
                },
            ],
        )
        session.commit()

        new_env = store.load_selected(
            session,
            root_job_id="job-new-001",
            institute_id="H1",
            patient_id="P1",
            visit_id="V1",
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="v1",
        )
        legacy_env = store.load_selected(
            session,
            root_job_id="job-legacy-001",
            institute_id="H1",
            patient_id="P2",
            visit_id="V2",
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="v1",
        )

        assert summarize_seven_state_counts(new_env["items"]) == {code: 1 for code in SEVEN_STATE_ORDER}
        assert summarize_seven_state_counts(legacy_env["items"]) == {code: 1 for code in SEVEN_STATE_ORDER}
        for item in legacy_env["items"]:
            assert item["business_status_code"] in SEVEN_STATE_ORDER
            assert "待核实" not in str(item["business_reason_summary"])

        # 断言历史数据库记录原样未改写
        raw_legacy_after = session.execute(
            sa.select(table.c.envelope_json).where(table.c.root_job_id == "job-legacy-001")
        ).scalar_one()
        assert raw_legacy_after == legacy_payload
        assert "business_status_code" not in raw_legacy_after


def test_role_projection_and_workspace_projections_preserve_seven_state_and_demo_boundary():
    """验证普通管理账号看到完整七态，受限医生/演示账号仅保留 S02 且不泄露 S04-S07。"""
    items = [_with_seven_state(item) for item in _sample_seven_state_items()]
    payload = {
        "id": "job-role-001",
        "items": items,
        "summary": {
            "total_records": 1,
            "completed_records": 1,
            "seven_state_counts": summarize_seven_state_counts(items),
        },
    }

    admin_projected = project_saved_result(payload, restricted=False)
    assert summarize_seven_state_counts(admin_projected["items"]) == {code: 1 for code in SEVEN_STATE_ORDER}
    assert admin_projected["summary"]["seven_state_counts"] == {code: 1 for code in SEVEN_STATE_ORDER}

    demo_projected = project_saved_result(payload, restricted=True)
    assert len(demo_projected["items"]) == 1
    assert demo_projected["items"][0]["business_status_code"] == "S02"
    assert demo_projected["items"][0].get("data_gap_subcode") is None
    assert demo_projected["summary"]["seven_state_counts"] == {"S02": 1}

    # 批量任务摘要包含 seven_state_counts
    job_payload = {
        "id": "job-batch-001",
        "status": "completed",
        "items": items,
        "summary": {"total_records": 1, "completed_records": 1},
    }
    safe_job = workspace_service_module.project_customer_safe_batch_job(
        job_payload, hmac_key=b"seven-status-test-hmac"
    )
    assert safe_job["summary"]["seven_state_counts"] == {code: 1 for code in SEVEN_STATE_ORDER}


def test_batch_csv_xlsx_html_and_single_record_exports_are_seven_state_consistent():
    """验证批量 CSV 透传 items、判定结果与业务七态一致、XLSX/HTML/单病历导出无待核实混叠。"""
    items = [
        {
            **_with_seven_state(item),
            "record_ref": "rec_test_001",
            "patient_name": "测试患者",
            "department": "呼吸内科",
        }
        for item in _sample_seven_state_items()
    ]
    job = {
        "id": "job-export-001",
        "rule_name": "泸县0609终末质控",
        "status": "completed",
        "scene": "final",
        "summary": {
            "total_records": 1,
            "completed_records": 1,
            "seven_state_counts": summarize_seven_state_counts(items),
        },
        "items": items,
    }

    # 1) CSV 导出（通过模块级 _export_customer_safe_csv）
    csv_buf = workspace_service_module._export_customer_safe_csv(
        job, hmac_key=b"seven-status-test-hmac"
    )
    csv_text = csv_buf.getvalue()
    assert "业务七态-S01 合规" in csv_text
    assert "业务七态-S05 需人工复核" in csv_text
    assert "业务七态-S06 暂未到评价时点" in csv_text
    assert "业务七态-S07 技术异常" in csv_text
    rows = list(csv.reader(io.StringIO(csv_text)))
    header_idx = next(i for i, row in enumerate(rows) if row and row[0] == "病历引用")
    headers = rows[header_idx]
    status_idx = headers.index("判定结果")
    seven_idx = headers.index("业务七态")
    detail_rows = [row for row in rows[header_idx + 1 :] if row and row[0].startswith("rec_")]
    assert len(detail_rows) == 7
    for row in detail_rows:
        seven_label = row[seven_idx].split(" ", 1)[1]
        assert row[status_idx] == seven_label

    # 2) XLSX 导出
    export_items, detail_rows_xlsx, export_summary = workspace_service_module._customer_export_rows(
        job, hmac_key=b"seven-status-test-hmac"
    )
    wb_bytes = render_customer_safe_workbook(
        items=export_items,
        rows=detail_rows_xlsx,
        summary=export_summary,
    )
    wb = openpyxl.load_workbook(wb_bytes)
    ws_summary = wb.active
    summary_map = {row[0]: row[1] for row in ws_summary.iter_rows(values_only=True) if row[0]}
    assert summary_map["业务七态-S01 合规"] == 1
    assert summary_map["业务七态-S05 需人工复核"] == 1
    assert summary_map["业务七态-S06 暂未到评价时点"] == 1
    assert summary_map["业务七态-S07 技术异常"] == 1

    # 3) HTML 导出（S05/S06 不得被折叠为数据不足）
    html_text = render_customer_safe_html(
        items=export_items,
        rows=detail_rows_xlsx,
        summary=export_summary,
    )
    assert "需人工复核 1" in html_text
    assert "暂未到评价时点 1" in html_text
    assert "技术异常 1" in html_text
    assert "数据不足 1" in html_text
    assert "待核实" not in html_text

    # 4) 单病历导出摘要（按七态优先级返回标签且零“资料待核实”）
    label_all, _ = single_export_service._result_summary({"state": "ready", "items": items})
    assert label_all == "需优先复核"
    label_s07, _ = single_export_service._result_summary(
        {"state": "ready", "items": [it for it in items if it["business_status_code"] == "S07"]}
    )
    assert label_s07 == "存在技术异常"
    label_s05, _ = single_export_service._result_summary(
        {"state": "ready", "items": [it for it in items if it["business_status_code"] == "S05"]}
    )
    assert label_s05 == "需人工复核"
    label_s06, _ = single_export_service._result_summary(
        {"state": "ready", "items": [it for it in items if it["business_status_code"] == "S06"]}
    )
    assert label_s06 == "暂未到评价时点"
    label_s04, _ = single_export_service._result_summary(
        {"state": "ready", "items": [it for it in items if it["business_status_code"] == "S04"]}
    )
    assert label_s04 == "存在数据不足" and "资料待核实" not in label_s04


def test_quality_report_and_demo_trimming_cover_seven_states():
    """验证质量报表汇总、行项、CSV 导出透出七态且受限演示账号正确裁剪 S04-S07。"""
    seven_counts = {code: 1 for code in SEVEN_STATE_ORDER}
    row = report_service.CaseRow(
        identity=("H1", "P1", "V1"),
        patient_name="测试患者",
        department="呼吸内科",
        doctor="张医生",
        completed_at="2026-12-20T10:00:00+08:00",
        auto_defect_rule_ids=["LX0609-01-02-01"],
        seven_state_counts=dict(seven_counts),
        score_status="no_standard",
        review_state="approved",
    )
    ctx = report_service.ReportContext(
        scene="final",
        scope={"scene": "final", "defect_source": "all"},
        record_total=1,
        unavailable_total=0,
        rows=[row],
        standard=None,
        score_status="no_standard",
        review_status="available",
        manual_status="available",
        rule_meta={},
        department_record_totals={"呼吸内科": 1},
        doctor_record_totals={"张医生": 1},
    )
    summary = report_service.summarize(ctx)
    assert summary["kpis"]["seven_state_counts"] == seven_counts
    assert summary["department_rows"][0]["seven_state_counts"] == seven_counts

    # CSV 导出含七态列
    dept_csv = report_service.export_csv(ctx, sheet="departments").decode("utf-8-sig")
    assert "合规(S01)" in dept_csv
    assert "暂未到评价时点(S06)" in dept_csv
    assert "技术异常(S07)" in dept_csv

    # 受限演示账号裁剪
    trimmed_summary = quality_reports_router._trim_record_quality_summary_for_demo(summary)
    assert trimmed_summary["kpis"]["seven_state_counts"]["S04"] == 0
    assert trimmed_summary["kpis"]["seven_state_counts"]["S05"] == 0
    assert trimmed_summary["kpis"]["seven_state_counts"]["S06"] == 0
    assert trimmed_summary["kpis"]["seven_state_counts"]["S07"] == 0
    assert trimmed_summary["kpis"]["s04_count"] == 0
    assert trimmed_summary["kpis"]["s07_count"] == 0

    trimmed_csv = quality_reports_router._trim_csv_bytes_for_demo(
        dept_csv.encode("utf-8-sig"),
        drop_headers=frozenset({"数据不足(S04)", "需人工复核(S05)", "暂未到评价时点(S06)", "技术异常(S07)"}),
    ).decode("utf-8-sig")
    assert "数据不足(S04)" not in trimmed_csv
    assert "技术异常(S07)" not in trimmed_csv
    assert "不合规(S02)" in trimmed_csv


def test_qc_analytics_evaluation_items_and_workstation_demo_trimming():
    """验证 qc_analytics 索引查询与 workstation 统计接口透出七态，且演示账号不泄露 S04-S07。"""
    row = {
        "id": "ev-1",
        "job_id": "job-1",
        "institute_id": "H1",
        "patient_id": "P1",
        "visit_id": "V1",
        "department": "呼吸内科",
        "scene": "final",
        "rule_set_key": "luxian_0609_qc_v1",
        "rule_set_version": "v1",
        "rule_id": "LX0609-06-02-01",
        "rule_name": "病理报告完整性",
        "status": "data_gap",
        "reason_code": "evaluation_window_not_mature",
        "defect_level": "major",
        "score_deduct": 0.0,
        "executor_type": "native",
        "tokens_total": 0,
        "duration_seconds": 0.1,
        "evaluated_at": datetime(2026, 12, 20, 10, 0, 0),
        "facts_json": {},
    }
    projected = qc_analytics_router._project_safe_evaluation_item(row, restricted=False)
    assert projected["business_status_code"] == "S06"
    assert projected["business_status_label"] == "暂未到评价时点"
    assert "facts_json" not in projected

    # workstation demo 裁剪验证
    raw_analytics = {
        "kpis": {"records_with_data_gap": 5},
        "status_distribution": [{"status": "non_compliant", "count": 2}, {"status": "data_gap", "count": 5}],
        "seven_state_counts": {"S01": 10, "S02": 2, "S03": 3, "S04": 5, "S05": 1, "S06": 1, "S07": 1},
        "seven_state_distribution": [
            {"code": "S01", "status": "compliant", "label": "合规", "count": 10},
            {"code": "S02", "status": "non_compliant", "label": "不合规", "count": 2},
            {"code": "S04", "status": "data_gap", "label": "数据不足", "count": 5},
            {"code": "S07", "status": "technical_error", "label": "技术异常", "count": 1},
        ],
    }
    trimmed_ws = workstation_router._trim_luxian_analytics_for_demo(raw_analytics)
    assert trimmed_ws["seven_state_counts"]["S04"] == 0
    assert trimmed_ws["seven_state_counts"]["S07"] == 0
    assert trimmed_ws["seven_state_counts"]["S02"] == 2
    dist_by_code = {entry["code"]: entry["count"] for entry in trimmed_ws["seven_state_distribution"]}
    assert dist_by_code["S01"] == 10
    assert dist_by_code["S02"] == 2
    assert dist_by_code["S04"] == 0
    assert dist_by_code["S07"] == 0


def test_r2_codex_stale_compliant_counterexamples_rejected_across_projection_store_and_exports():
    """R2 永久回归：Codex 三项独立反例（残留 S01 合规 + 状态已变）在投影、持久化读取与全量导出中均不得误显合规。"""
    stale_s01 = project_seven_state_status(
        {"status": "compliant", "reason_code": "requirement_satisfied"}
    )
    assert stale_s01["business_status_code"] == "S01"

    cases = [
        ("data_gap", "source_empty", "S04", "数据不足", "D08"),
        ("technical_failure", "model_invalid_output", "S07", "技术异常", None),
        ("data_gap", "evaluation_window_not_mature", "S06", "暂未到评价时点", None),
    ]
    stale_items: list[dict] = []
    for idx, (st, reason, expected_code, expected_label, expected_subcode) in enumerate(cases, start=1):
        item = {
            "schema_version": CUSTOMER_SCHEMA_VERSION,
            "rule_id": f"LX0609-01-01-0{idx}",
            "rule_name": f"一致性反例规则{idx}",
            "record_ref": "rec_r2_stale_001",
            "status": st,
            "result_status": st,
            "display_status": st,
            "reason_code": reason,
            "conclusion": "测试结论",
            **stale_s01,
        }
        ensured = ensure_seven_state_fields(item)
        projected = project_seven_state_status(item)
        exported = _seven_state_and_dedup_columns([item])

        assert ensured["business_status_code"] == expected_code
        assert ensured["business_status_label"] == expected_label
        assert ensured["data_gap_subcode"] == expected_subcode
        assert projected["business_status_code"] == expected_code
        assert exported[0][0] == f"{expected_code} {expected_label}"
        assert exported[0][3] == expected_label
        assert "合规" not in exported[0][0]
        assert "待核实" not in exported[0][1]
        stale_items.append(item)

    # 1) CanonicalResultStore 读取含残留 S01 的历史 envelope 时必须自动纠偏
    engine = create_engine("sqlite:///:memory:")
    table = _create_envelope_table(engine)
    factory = sessionmaker(bind=engine)
    store = CanonicalResultStore(table)
    with factory() as session:
        session.execute(
            table.insert(),
            {
                "id": "env-stale-r2-1",
                "job_id": "job-stale-r2",
                "root_job_id": "job-stale-r2",
                "created_by": "tester",
                "record_id": "V_STALE",
                "institute_id": "H1",
                "patient_id": "P_STALE",
                "visit_id": "V_STALE",
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": "v1",
                "envelope_json": json.dumps(
                    {
                        "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
                        "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
                        "record_id": "V_STALE",
                        "record_ref": "rec_r2_stale_001",
                        "job_id": "job-stale-r2",
                        "root_job_id": "job-stale-r2",
                        "rule_set_key": "luxian_0609_qc_v1",
                        "rule_set_version": "v1",
                        "items": stale_items,
                    },
                    ensure_ascii=False,
                ),
                "result_count": len(stale_items),
                "created_at": datetime(2026, 12, 24, 12, 0, 0),
                "updated_at": datetime(2026, 12, 24, 12, 0, 0),
            },
        )
        session.commit()
        loaded = store.load_selected(
            session,
            root_job_id="job-stale-r2",
            institute_id="H1",
            patient_id="P_STALE",
            visit_id="V_STALE",
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="v1",
        )
        assert [row["business_status_code"] for row in loaded["items"]] == ["S04", "S07", "S06"]

    # 2) CSV / XLSX / HTML 导出均以权威重建结果为准，且覆盖摘要中的残留 S01 计数
    rows = [
        [item["record_ref"], item["rule_id"], item["rule_name"], "合规", item["reason_code"], "测试结论", "", ""]
        for item in stale_items
    ]
    stale_summary = {
        "operation_ref": "op_stale_r2",
        "record_count": 1,
        "result_count": len(stale_items),
        "issue_records": 0,
        "status_counts": {"data_gap": 2, "technical_failure": 1},
        "seven_state_counts": {"S01": 3, "S02": 0, "S03": 0, "S04": 0, "S05": 0, "S06": 0, "S07": 0},
    }
    csv_buf = render_customer_safe_csv(rows=rows, summary=stale_summary, items=stale_items)
    csv_rows = list(csv.reader(io.StringIO(csv_buf.getvalue().lstrip("\ufeff"))))
    header_idx = next(i for i, r in enumerate(csv_rows) if r and "业务七态" in r)
    seven_col = csv_rows[header_idx].index("业务七态")
    detail_rows = [r for r in csv_rows[header_idx + 1 :] if r]
    assert [r[seven_col] for r in detail_rows] == ["S04 数据不足", "S07 技术异常", "S06 暂未到评价时点"]
    assert all(r[3] != "合规" for r in detail_rows)
    csv_summary_map = {r[0]: r[1] for r in csv_rows[:header_idx] if len(r) >= 2}
    assert csv_summary_map["业务七态-S01 合规"] == "0"
    assert csv_summary_map["业务七态-S04 数据不足"] == "1"
    assert csv_summary_map["业务七态-S06 暂未到评价时点"] == "1"
    assert csv_summary_map["业务七态-S07 技术异常"] == "1"

    wb = openpyxl.load_workbook(
        render_customer_safe_workbook(items=stale_items, rows=rows, summary=stale_summary)
    )
    summary_map = {row[0]: row[1] for row in wb["管理摘要"].iter_rows(values_only=True) if row[0]}
    assert summary_map["业务七态-S01 合规"] == 0
    assert summary_map["业务七态-S04 数据不足"] == 1
    assert summary_map["业务七态-S06 暂未到评价时点"] == 1
    assert summary_map["业务七态-S07 技术异常"] == 1

    html_doc = render_customer_safe_html(items=stale_items, rows=rows, summary=stale_summary)
    assert "S01 合规" not in html_doc
    assert "数据不足·" in html_doc
    assert "技术异常·" in html_doc
    assert "暂未到评价时点·" in html_doc


def test_r2_cross_state_s04_s05_s06_s07_conflicts_and_unknown_malformed_protection():
    """R2 永久回归：防 S04/S05/S06/S07 跨态残留复用、technical_failure 裸状态、未知/残缺字段绝不误显 S01-S03，并保留合法持久化证据。"""
    stale_s04 = project_seven_state_status(
        {"rule_id": "LX0609-01-01-01", "status": "data_gap", "reason_code": "source_empty"}
    )
    stale_s05 = project_seven_state_status(
        {"rule_id": "LX0609-08-01-04", "status": "data_gap", "reason_code": "manual_review_required"}
    )
    stale_s06 = project_seven_state_status(
        {"rule_id": "LX0609-06-02-01", "status": "data_gap", "reason_code": "evaluation_window_not_mature"}
    )

    # S04/S05/S06 跨态冲突全部拒绝残留并重建
    assert ensure_seven_state_fields(
        {"rule_id": "LX0609-06-02-01", "status": "data_gap", "reason_code": "evaluation_window_not_mature", **stale_s04}
    )["business_status_code"] == "S06"
    assert ensure_seven_state_fields(
        {"rule_id": "LX0609-08-01-04", "status": "data_gap", "reason_code": "manual_review_required", **stale_s04}
    )["business_status_code"] == "S05"
    assert ensure_seven_state_fields(
        {"rule_id": "LX0609-03-01-05", "status": "data_gap", "reason_code": "source_empty", **stale_s05}
    )["business_status_code"] == "S04"
    assert ensure_seven_state_fields(
        {"rule_id": "LX0609-03-01-05", "status": "data_gap", "reason_code": "source_empty", **stale_s06}
    )["business_status_code"] == "S04"

    # 诊断码触发 S07 时不得复用残留 S04/S05/S06
    diag_s07 = ensure_seven_state_fields(
        {
            "rule_id": "LX0609-08-02-02",
            "status": "data_gap",
            "reason_code": "source_empty",
            "metadata": {"delivery_contract_diagnostics": {"validation_codes": ["evidence_grounding_failed"]}},
            **stale_s04,
        }
    )
    assert diag_s07["business_status_code"] == "S07"
    assert diag_s07["data_gap_subcode"] is None

    # technical_failure 即使无 reason_code 也必须为 S07
    bare_tf = ensure_seven_state_fields({"status": "technical_failure", "reason_code": "", **stale_s04})
    assert bare_tf["business_status_code"] == "S07"
    assert bare_tf["business_status_label"] == "技术异常"

    # S04 子码冲突与异常摘要（含"待核实"/错前缀/无具体原因）必须安全重建
    wrong_subcode = ensure_seven_state_fields(
        {
            "rule_id": "LX0609-02-01-01",
            "status": "data_gap",
            "reason_code": "document_completion_time_missing",
            "business_status_code": "S04",
            "business_status": "insufficient_data",
            "business_status_label": "数据不足",
            "business_reason_summary": "数据不足·旧原因",
            "business_dimension": "system_material",
            "data_gap_subcode": "D01",
        }
    )
    assert wrong_subcode["data_gap_subcode"] == "D05"

    vague_summary = ensure_seven_state_fields(
        {
            "rule_id": "LX0609-03-01-05",
            "status": "data_gap",
            "reason_code": "source_empty",
            "business_status_code": "S04",
            "business_status": "insufficient_data",
            "business_status_label": "数据不足",
            "business_reason_summary": "数据不足·待核实",
            "business_dimension": "system_material",
            "data_gap_subcode": "D03",
        }
    )
    assert "待核实" not in vague_summary["business_reason_summary"]

    # 未知状态、空状态、异常类型与不完整字段绝不得误显 S01/S02/S03
    for stale_claim in ("S01", "S02", "S03"):
        stale_meta = project_seven_state_status(
            {"status": {"S01": "compliant", "S02": "non_compliant", "S03": "not_applicable"}[stale_claim]}
        )
        for bad_status in ("weird_unknown_status", "", None, 123, ["compliant"]):
            res = ensure_seven_state_fields({"status": bad_status, **stale_meta})
            assert res["business_status_code"] not in {"S01", "S02", "S03"}
            assert res["business_status_code"] == "S04"

    # 不完整/异常类型持久化字段（如 S01 挂着 D01 或 business_status_code 为数字）安全重建
    malformed_s01 = ensure_seven_state_fields(
        {
            "status": "compliant",
            "reason_code": "requirement_satisfied",
            "business_status_code": "S01",
            "business_status": "compliant",
            "business_status_label": "合规",
            "business_reason_summary": "数据不足·残留文案",
            "business_dimension": "clinical",
            "data_gap_subcode": "D01",
        }
    )
    assert malformed_s01["business_status_code"] == "S01"
    assert malformed_s01["business_reason_summary"] == "合规"
    assert malformed_s01["data_gap_subcode"] is None

    # 合法且一致的已持久化七态证据与历史记录继续完整保留
    valid_persisted = ensure_seven_state_fields(
        {
            "rule_id": "LX0609-03-01-05",
            "status": "data_gap",
            "reason_code": "source_empty",
            "business_status_code": "S04",
            "business_status": "insufficient_data",
            "business_status_label": "数据不足",
            "business_reason_summary": "数据不足·经核实未取得会诊记录",
            "business_dimension": "system_material",
            "data_gap_subcode": "D03",
        }
    )
    assert valid_persisted["business_status_code"] == "S04"
    assert valid_persisted["business_reason_summary"] == "数据不足·经核实未取得会诊记录"
    assert valid_persisted["data_gap_subcode"] == "D03"

    # 历史记录无 reason_code 但具备合法持久化的 D05 与具体原因摘要时予以保留
    historical_valid = ensure_seven_state_fields(
        {
            "status": "data_gap",
            "reason_code": "",
            "business_status_code": "S04",
            "business_status": "insufficient_data",
            "business_status_label": "数据不足",
            "business_reason_summary": "数据不足·缺少查房时间",
            "business_dimension": "system_material",
            "data_gap_subcode": "D05",
        }
    )
    assert historical_valid["business_status_code"] == "S04"
    assert historical_valid["business_reason_summary"] == "数据不足·缺少查房时间"
    assert historical_valid["data_gap_subcode"] == "D05"


def test_r3_mixed_s04_s05_s06_s07_worklist_aggregation_and_historical_compat():
    """R3 永久回归：首页/科室/医生统计不得将 S05 需人工复核、S06 暂未到评价时点、S07 技术异常混计入 S04 数据不足，并兼容历史五态摘要。"""
    from app.services.workstation.worklist_service import WorkstationAggregationService

    # 1) 单病历权威信封摘要应带出精确 seven_state_counts（区分同为 status=data_gap 的 S04/S05/S06/S07）
    raw_envelope_items = [
        {
            "rule_id": "LX0609-03-01-05",
            "rule_name": "会诊意见记录",
            "status": "data_gap",
            "result_status": "data_gap",
            "display_status": "data_gap",
            "is_compliant": None,
            "reason_code": "source_empty",
            "conclusion": "未取得会诊记录",
            "schema_version": CUSTOMER_SCHEMA_VERSION,
        },
        {
            "rule_id": "LX0609-08-01-04",
            "rule_name": "肿瘤后续治疗计划",
            "status": "data_gap",
            "result_status": "data_gap",
            "display_status": "data_gap",
            "is_compliant": None,
            "reason_code": "manual_review_required",
            "conclusion": "恶性肿瘤诊断存在冲突",
            "schema_version": CUSTOMER_SCHEMA_VERSION,
        },
        {
            "rule_id": "LX0609-06-02-01",
            "rule_name": "病理报告完整性",
            "status": "data_gap",
            "result_status": "data_gap",
            "display_status": "data_gap",
            "is_compliant": None,
            "reason_code": "evaluation_window_not_mature",
            "conclusion": "病理观察窗尚未届满",
            "schema_version": CUSTOMER_SCHEMA_VERSION,
        },
        {
            "rule_id": "LX0609-08-02-02",
            "rule_name": "上级医师同意出院",
            "status": "data_gap",
            "result_status": "data_gap",
            "display_status": "data_gap",
            "is_compliant": None,
            "reason_code": "model_invalid_output",
            "conclusion": "模型输出格式异常",
            "schema_version": CUSTOMER_SCHEMA_VERSION,
        },
    ]
    envelope_items = []
    for env_item in raw_envelope_items:
        rule_def = get_luxian_0609_rule(env_item["rule_id"]) or {}
        if rule_def.get("rule_version"):
            env_item["rule_version"] = str(rule_def["rule_version"])
        envelope_items.append(envelope_item_from_rule_result(env_item))
    envelope_row = {
        "envelope_json": json.dumps(
            {
                "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
                "delivery_mode": CANONICAL_RESULT_DELIVERY_MODE,
                "record_ref": "rec_mixed_001",
                "items": envelope_items,
            },
            ensure_ascii=False,
        )
    }
    record_summary = workspace_service_module.CustomQCWorkspaceService._summarize_completed_record_result_envelope(
        envelope_row=envelope_row,
        completed_at="2026-12-24T10:00:00+08:00",
    )
    assert record_summary["status"] == "ready"
    assert record_summary["seven_state_counts"] == {
        "S01": 0,
        "S02": 0,
        "S03": 0,
        "S04": 1,
        "S05": 1,
        "S06": 1,
        "S07": 1,
    }

    # 2) _aggregate_luxian_0609_summary_records：各病例分别只有 S04 / S05 / S06 / S07 / 历史五态
    svc = WorkstationAggregationService.__new__(WorkstationAggregationService)
    records = [
        {"institute_id": "H1", "patient_id": "P1", "visit_id": "V_S04", "department": "呼吸内科", "attending_physician": "王医师"},
        {"institute_id": "H1", "patient_id": "P2", "visit_id": "V_S05", "department": "呼吸内科", "attending_physician": "王医师"},
        {"institute_id": "H1", "patient_id": "P3", "visit_id": "V_S06", "department": "呼吸内科", "attending_physician": "王医师"},
        {"institute_id": "H1", "patient_id": "P4", "visit_id": "V_S07", "department": "呼吸内科", "attending_physician": "王医师"},
        {"institute_id": "H1", "patient_id": "P5", "visit_id": "V_LEGACY", "department": "神经外科", "attending_physician": "李医师"},
    ]
    summaries = {
        ("H1", "P1", "V_S04"): {
            "status": "ready",
            "status_counts": {"data_gap": 1},
            "seven_state_counts": {"S01": 0, "S02": 0, "S03": 0, "S04": 1, "S05": 0, "S06": 0, "S07": 0},
        },
        ("H1", "P2", "V_S05"): {
            "status": "ready",
            "status_counts": {"data_gap": 1},
            "seven_state_counts": {"S01": 0, "S02": 0, "S03": 0, "S04": 0, "S05": 1, "S06": 0, "S07": 0},
        },
        ("H1", "P3", "V_S06"): {
            "status": "ready",
            "status_counts": {"data_gap": 1},
            "seven_state_counts": {"S01": 0, "S02": 0, "S03": 0, "S04": 0, "S05": 0, "S06": 1, "S07": 0},
        },
        ("H1", "P4", "V_S07"): {
            "status": "ready",
            "status_counts": {"data_gap": 1},
            "seven_state_counts": {"S01": 0, "S02": 0, "S03": 0, "S04": 0, "S05": 0, "S06": 0, "S07": 1},
        },
        # 历史五态摘要（无 seven_state_counts）：兼容既有口径
        ("H1", "P5", "V_LEGACY"): {
            "status": "ready",
            "status_counts": {"data_gap": 2, "compliant": 10},
        },
    }
    agg = svc._aggregate_luxian_0609_summary_records(records, summaries, priority_limit=10)
    resp_dept = agg["department_distribution"]["呼吸内科"]
    resp_doc = agg["physician_distribution"]["王医师"]
    legacy_dept = agg["department_distribution"]["神经外科"]

    # 呼吸内科 4 例中仅 V_S04 计入 data_gap_record_total；V_S05 计入 uncertain_record_total；V_S06/V_S07 均不混入 S04/S05/高风险
    assert resp_dept["data_gap_record_total"] == 1
    assert resp_dept["uncertain_record_total"] == 1
    assert resp_dept["high_risk_review_total"] == 0
    assert resp_doc["data_gap_record_total"] == 1
    assert resp_doc["uncertain_record_total"] == 1
    assert agg["seven_state_counts"] == {
        "S01": 0,
        "S02": 0,
        "S03": 0,
        "S04": 1,
        "S05": 1,
        "S06": 1,
        "S07": 1,
    }
    # 历史五态摘要兼容
    assert legacy_dept["data_gap_record_total"] == 1


def test_r3_doctor_role_projection_preserves_none_subcode_parity_and_never_leaks_subcodes():
    """R3 永久回归：受限角色 S02 确认缺陷保留 data_gap_subcode=None 与 admin 结构一致，且绝不泄露任何 D01-D10 子码。"""
    s02_clean = {
        "rule_id": "LX0609-06-01-01",
        "status": "non_compliant",
        "result_status": "non_compliant",
        "is_compliant": False,
        "reason_code": "requirement_violated",
        "business_status_code": "S02",
        "business_status": "non_compliant",
        "business_status_label": "不合规",
        "business_reason_summary": "不合规",
        "business_dimension": "clinical",
        "data_gap_subcode": None,
    }
    s02_dirty_subcode = {**s02_clean, "data_gap_subcode": "D05"}
    s04_item = {
        "rule_id": "LX0609-03-01-05",
        "status": "data_gap",
        "result_status": "data_gap",
        "reason_code": "source_empty",
        "business_status_code": "S04",
        "data_gap_subcode": "D03",
    }

    admin_view = project_saved_result({"items": [s02_clean]}, restricted=False)
    doctor_view = project_saved_result({"items": [s02_clean, s04_item]}, restricted=True)
    assert doctor_view["items"] == admin_view["items"]
    assert "data_gap_subcode" in doctor_view["items"][0]
    assert doctor_view["items"][0]["data_gap_subcode"] is None

    # 即使输入脏数据在 S02 上误挂了 D05，受限角色必须清零/剔除，绝不暴露子码
    doctor_dirty = project_saved_result({"items": [s02_dirty_subcode]}, restricted=True)
    assert doctor_dirty["items"][0].get("data_gap_subcode") is None
    assert "D05" not in json.dumps(doctor_dirty, ensure_ascii=False)

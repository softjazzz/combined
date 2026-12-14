from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.services.qc_workspace.evaluation_items_store import (
    create_qc_evaluation_items_table,
    project_evaluation_item_rows,
    query_department_defect_summary,
    query_evaluation_items_page,
    query_job_rule_breakdown,
    sync_job_evaluation_items_if_ready,
)


def _sample_items():
    return [
        {
            "rule_id": "LX0609-08-01-05",
            "rule_name": "出院记录诊疗经过完整性",
            "institute_id": "HOSP1",
            "patient_id": "P001",
            "visit_id": "V001",
            "record_id": "V001",
            "department": "呼吸内科",
            "status": "non_compliant",
            "reason_code": "requirement_violated",
            "defect_level": "乙级",
            "score_deduct": 2.0,
            "customer_display_facts": {"missing_fields": ["treatment"]},
            "performance_profile": {
                "executor_type": "llm",
                "tokens_total": 1200,
                "duration_seconds": 1.4,
            },
        },
        {
            "rule_id": "LX0609-06-01-03",
            "rule_name": "CT/MRI检查报告单完整性",
            "institute_id": "HOSP1",
            "patient_id": "P001",
            "visit_id": "V001",
            "record_id": "V001",
            "department": "呼吸内科",
            "status": "compliant",
            "reason_code": "requirement_satisfied",
            "customer_display_facts": {"event_count": 2},
            "metadata": {"executor_type": "program", "tokens_used": 0, "api_time": 0.01},
        },
        {
            "rule_id": "LX0609-08-01-05",
            "rule_name": "出院记录诊疗经过完整性",
            "institute_id": "HOSP1",
            "patient_id": "P002",
            "visit_id": "V002",
            "record_id": "V002",
            "department": "骨科",
            "status": "compliant",
            "reason_code": "requirement_satisfied",
            "performance_profile": {
                "executor_type": "llm",
                "tokens_total": 900,
                "duration_seconds": 1.1,
            },
        },
        {
            "rule_id": "LX0609-06-03-02",
            "rule_name": "微生物培养报告单完整性",
            "institute_id": "HOSP1",
            "patient_id": "P002",
            "visit_id": "V002",
            "record_id": "V002",
            "department": "骨科",
            "status": "data_gap",
            "reason_code": "required_field_missing",
        },
    ]


def test_sync_is_noop_when_table_not_migrated_yet() -> None:
    engine = create_engine("sqlite:///:memory:")
    with Session(engine) as session:
        written = sync_job_evaluation_items_if_ready(
            session,
            job_id="job-unmigrated",
            root_job_id="job-unmigrated",
            scene="final",
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="v1",
            fallback_rule_code="CUSTOMER-RULE-LIBRARY",
            items=_sample_items(),
            evaluated_at=datetime.now(timezone.utc),
        )
        assert written == 0


def test_sync_idempotency_dedup_and_sql_analytics() -> None:
    engine = create_engine("sqlite:///:memory:")
    create_qc_evaluation_items_table(engine)
    now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)

    # Duplicate item on same (job, case, rule) keeps last status cleanly
    items_with_dup = [
        *_sample_items(),
        {**_sample_items()[0], "status": "confirmed_defect"},
    ]

    with Session(engine) as session:
        count1 = sync_job_evaluation_items_if_ready(
            session,
            job_id="job-1",
            root_job_id="root-1",
            scene="final",
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="v1",
            fallback_rule_code="CUSTOMER-RULE-LIBRARY",
            items=items_with_dup,
            evaluated_at=now,
        )
        session.commit()
        assert count1 == 4

        # Re-syncing the same job replaces rows idempotently
        count2 = sync_job_evaluation_items_if_ready(
            session,
            job_id="job-1",
            root_job_id="root-1",
            scene="final",
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="v1",
            fallback_rule_code="CUSTOMER-RULE-LIBRARY",
            items=_sample_items(),
            evaluated_at=now,
        )
        session.commit()
        assert count2 == 4

        breakdown = query_job_rule_breakdown(session, root_job_id="root-1")
        by_rule = {row["rule_id"]: row for row in breakdown}
        assert by_rule["LX0609-08-01-05"]["non_compliant"] == 1
        assert by_rule["LX0609-08-01-05"]["compliant"] == 1
        assert by_rule["LX0609-08-01-05"]["tokens_total"] == 2100
        assert by_rule["LX0609-06-01-03"]["compliant"] == 1
        assert by_rule["LX0609-06-03-02"]["data_gap"] == 1

        dept_summary = query_department_defect_summary(
            session, institute_id="HOSP1", rule_set_key="luxian_0609_qc_v1"
        )
        by_dept = {row["department"]: row for row in dept_summary}
        assert by_dept["呼吸内科"]["evaluated_items"] == 2
        assert by_dept["呼吸内科"]["defect_items"] == 1
        assert by_dept["呼吸内科"]["defect_rate"] == 0.5
        assert by_dept["骨科"]["evaluated_items"] == 1
        assert by_dept["骨科"]["defect_items"] == 0
        assert by_dept["骨科"]["data_gap_items"] == 1

        page = query_evaluation_items_page(
            session,
            root_job_id="root-1",
            department="呼吸内科",
            status="non_compliant",
            page=1,
            page_size=10,
        )
        assert page["total"] == 1
        assert page["items"][0]["rule_id"] == "LX0609-08-01-05"
        assert page["items"][0]["facts_json"] == {"missing_fields": ["treatment"]}


def test_project_evaluation_item_rows_strips_oversized_fields() -> None:
    rows = project_evaluation_item_rows(
        job_id="j1",
        root_job_id="j1",
        scene="final",
        rule_set_key="luxian_0609_qc_v1",
        rule_set_version="v1",
        fallback_rule_code="R",
        items=[
            {
                **_sample_items()[0],
                "luxian_0609_input_profile": {"huge": "x" * 50000},
                "diagnostic_trace": {"huge": "y" * 10000},
            }
        ],
        evaluated_at=datetime.now(timezone.utc),
    )
    assert len(rows) == 1
    assert "luxian_0609_input_profile" not in rows[0]
    assert "diagnostic_trace" not in rows[0]


def test_sync_preserves_inflight_transaction_on_sqlite_singleton_pool() -> None:
    import sqlalchemy as sa

    engine = create_engine("sqlite://")
    md = sa.MetaData()
    dummy = sa.Table("dummy_tx_check", md, sa.Column("id", sa.String(32), primary_key=True))
    md.create_all(engine)

    with Session(engine) as session:
        session.execute(dummy.insert().values(id="alive"))
        written = sync_job_evaluation_items_if_ready(
            session,
            job_id="job-tx",
            root_job_id="job-tx",
            scene="final",
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="v1",
            fallback_rule_code="R",
            items=_sample_items(),
            evaluated_at=datetime.now(timezone.utc),
        )
        assert written == 0
        session.commit()

    with engine.connect() as conn:
        ids = [r[0] for r in conn.execute(sa.select(dummy.c.id)).all()]
    assert ids == ["alive"]


def test_complete_batch_job_atomically_syncs_evaluation_items(
    monkeypatch, workspace_tables_without_database
) -> None:
    import json
    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker
    from app.services import custom_qc_workspace_service as workspace

    service = workspace.CustomQCWorkspaceService()
    md = sa.MetaData()
    job_table = service._batch_job_table.to_metadata(md, schema=None)
    env_table = service._record_result_envelope_table.to_metadata(md, schema=None)
    engine = create_engine("sqlite://")
    md.create_all(engine)
    create_qc_evaluation_items_table(engine)
    service._batch_job_table = job_table
    service._record_result_envelope_table = env_table
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(workspace, "_session", factory)

    now = datetime(2026, 12, 6, 10, 0, 0)
    with engine.begin() as conn:
        conn.execute(
            job_table.insert().values(
                id="job-atomic-1",
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="running",
                rule_code="CUSTOMER-RULE-LIBRARY",
                rule_name="综合测试",
                scene="final",
                scope="final",
                total_records=2,
                created_at=now,
                updated_at=now,
                filters_json=json.dumps({"rule_set_key": "generic_qc_v1"}),
            )
        )

    service.complete_batch_job(
        job_id="job-atomic-1",
        summary={"total_records": 2, "success_count": 2, "failed_count": 0},
        items=_sample_items(),
        failed_records=[],
        persist_record_envelopes=False,
    )

    with factory() as session:
        breakdown = query_job_rule_breakdown(session, root_job_id="job-atomic-1")
    by_rule = {row["rule_id"]: row for row in breakdown}
    assert by_rule["LX0609-08-01-05"]["non_compliant"] == 1
    assert by_rule["LX0609-08-01-05"]["compliant"] == 1
    assert by_rule["LX0609-06-03-02"]["data_gap"] == 1
    engine.dispose()


def test_m2_ai_suggested_excluded_rules_severity_dedup_and_cross_job_latest() -> None:
    from app.services.sample_validation_rule_sets import (
        LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS,
        LUXIAN_0609_QC_RULE_SET_KEY as LUXIAN_0609_RULE_SET_KEY,
    )

    excluded_rule = sorted(LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS)[0]
    engine = create_engine("sqlite:///:memory:")
    create_qc_evaluation_items_table(engine)
    t1 = datetime(2026, 12, 6, 8, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 6, 9, 0, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)

    with Session(engine) as session:
        # Job 1: ai_suggested_non_compliant followed by compliant on same case+rule (must keep non_compliant),
        # plus an excluded LX0609 rule (must be filtered out), plus an ai_suggested_compliant item.
        written1 = sync_job_evaluation_items_if_ready(
            session,
            job_id="job-m2-1",
            root_job_id="job-m2-1",
            scene="final",
            rule_set_key=LUXIAN_0609_RULE_SET_KEY,
            rule_set_version="v1",
            fallback_rule_code="CUSTOMER-RULE-LIBRARY",
            items=[
                {
                    "rule_id": "LX0609-08-01-05",
                    "institute_id": "HOSP1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "record_id": "DOC1",
                    "department": "呼吸内科",
                    "status": "ai_suggested_non_compliant",
                },
                {
                    "rule_id": "LX0609-08-01-05",
                    "institute_id": "HOSP1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "record_id": "DOC2",
                    "department": "呼吸内科",
                    "status": "compliant",
                },
                {
                    "rule_id": excluded_rule,
                    "institute_id": "HOSP1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "department": "呼吸内科",
                    "status": "non_compliant",
                },
                {
                    "rule_id": "LX0609-06-01-03",
                    "institute_id": "HOSP1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "department": "呼吸内科",
                    "status": "ai_suggested_compliant",
                },
            ],
            evaluated_at=t1,
        )
        assert written1 == 2
        session.commit()

        # 第 1 轮后：ai_suggested_* 不升级为确定评价，科室汇总为 total=2 / evaluated=0 / technical_error=0
        summary1 = query_department_defect_summary(
            session, institute_id="HOSP1", rule_set_key=LUXIAN_0609_RULE_SET_KEY
        )
        assert len(summary1) == 1
        assert summary1[0]["department"] == "呼吸内科"
        assert (
            summary1[0]["total_items"],
            summary1[0]["evaluated_items"],
            summary1[0]["technical_error_items"],
            summary1[0]["defect_items"],
        ) == (2, 0, 0, 0)

        # Job 2: 同一病例 (P1, V1) 的新独立任务仅评价 LX0609-08-01-05=compliant（t2）
        sync_job_evaluation_items_if_ready(
            session,
            job_id="job-m2-2",
            root_job_id="job-m2-2",
            scene="final",
            rule_set_key=LUXIAN_0609_RULE_SET_KEY,
            rule_set_version="v1",
            fallback_rule_code="CUSTOMER-RULE-LIBRARY",
            items=[
                {
                    "rule_id": "LX0609-08-01-05",
                    "institute_id": "HOSP1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "department": "呼吸内科",
                    "status": "compliant",
                }
            ],
            evaluated_at=t2,
        )
        session.commit()

        # 第 2 轮后：按病例取最新合法独立任务 job-m2-2，不跨轮借用第 1 轮的 LX0609-06-01-03，
        # 科室汇总为 total=1 / evaluated=1 / technical_error=0
        summary2 = query_department_defect_summary(
            session, institute_id="HOSP1", rule_set_key=LUXIAN_0609_RULE_SET_KEY
        )
        assert len(summary2) == 1
        assert summary2[0]["department"] == "呼吸内科"
        assert (
            summary2[0]["total_items"],
            summary2[0]["evaluated_items"],
            summary2[0]["technical_error_items"],
            summary2[0]["defect_items"],
        ) == (1, 1, 0, 0)
        assert summary2[0]["defect_rate"] == 0.0

        # Job 3: 更新的独立任务发生 technical_error（t3），另写一条非终末场景 in_progress 验证场景隔离
        sync_job_evaluation_items_if_ready(
            session,
            job_id="job-m2-3",
            root_job_id="job-m2-3",
            scene="final",
            rule_set_key=LUXIAN_0609_RULE_SET_KEY,
            rule_set_version="v1",
            fallback_rule_code="CUSTOMER-RULE-LIBRARY",
            items=[
                {
                    "rule_id": "LX0609-08-01-05",
                    "institute_id": "HOSP1",
                    "patient_id": "P1",
                    "visit_id": "V1",
                    "department": "呼吸内科",
                    "status": "technical_error",
                }
            ],
            evaluated_at=t3,
        )
        sync_job_evaluation_items_if_ready(
            session,
            job_id="job-m2-inprogress",
            root_job_id="job-m2-inprogress",
            scene="in_progress",
            rule_set_key=LUXIAN_0609_RULE_SET_KEY,
            rule_set_version="v1",
            fallback_rule_code="CUSTOMER-RULE-LIBRARY",
            items=[
                {
                    "rule_id": "LX0609-08-01-05",
                    "institute_id": "HOSP1",
                    "patient_id": "P9",
                    "visit_id": "V9",
                    "department": "呼吸内科",
                    "status": "non_compliant",
                }
            ],
            evaluated_at=t3,
        )
        session.commit()

        # Job 1 breakdown preserves severity dedup (uncertain > compliant, ai_suggested_* 不升级确定结论)
        # & excluded rule omission
        b1 = {r["rule_id"]: r for r in query_job_rule_breakdown(session, root_job_id="job-m2-1")}
        assert excluded_rule not in b1
        assert b1["LX0609-08-01-05"]["non_compliant"] == 0
        assert b1["LX0609-08-01-05"]["uncertain"] == 1
        assert b1["LX0609-06-01-03"]["compliant"] == 0
        assert b1["LX0609-06-01-03"]["uncertain"] == 1

        # 第 3 轮后：按病例取最新独立任务 job-m2-3（total=1 / evaluated=0 / technical_error=1），
        # 技术失败不计入临床有效评价或确定缺陷，且排除 in_progress 场景；第 2 轮有效结果仍可按原任务读回
        summary3 = query_department_defect_summary(
            session, institute_id="HOSP1", rule_set_key=LUXIAN_0609_RULE_SET_KEY
        )
        assert len(summary3) == 1
        assert summary3[0]["department"] == "呼吸内科"
        assert (
            summary3[0]["total_items"],
            summary3[0]["evaluated_items"],
            summary3[0]["technical_error_items"],
            summary3[0]["defect_items"],
        ) == (1, 0, 1, 0)
        assert summary3[0]["defect_rate"] == 0.0

        b2 = {r["rule_id"]: r for r in query_job_rule_breakdown(session, root_job_id="job-m2-2")}
        assert b2["LX0609-08-01-05"]["compliant"] == 1
        assert b2["LX0609-08-01-05"]["non_compliant"] == 0
        page2 = query_evaluation_items_page(session, root_job_id="job-m2-2", page=1, page_size=10)
        assert page2["total"] == 1
        assert page2["items"][0]["job_id"] == "job-m2-2"
        assert page2["items"][0]["status"] == "compliant"
    engine.dispose()


def test_m3_facts_sanitization_savepoint_isolation_and_skip_sample_validation(
    monkeypatch, workspace_tables_without_database
) -> None:
    import json
    import sqlalchemy as sa
    from sqlalchemy.orm import sessionmaker
    from app.services import custom_qc_workspace_service as workspace

    # 1. facts_json sanitization strips NUL bytes and coerces non-JSON objects safely
    sanitized = project_evaluation_item_rows(
        job_id="j-san",
        root_job_id="j-san",
        scene="final",
        rule_set_key="generic_qc_v1",
        rule_set_version="v1",
        fallback_rule_code="R",
        items=[
            {
                "rule_id": "R-01",
                "institute_id": "H1",
                "patient_id": "P1\x00",
                "visit_id": "V1",
                "department": "内科\x00",
                "status": "non_compliant",
                "customer_display_facts": {
                    "ts": datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
                    "bad": "hello\x00world",
                    "tags": {"a"},
                },
            }
        ],
        evaluated_at=datetime.now(timezone.utc),
    )
    assert len(sanitized) == 1
    assert "\x00" not in sanitized[0]["patient_id"]
    assert "\x00" not in sanitized[0]["department"]
    assert sanitized[0]["facts_json"]["bad"] == "helloworld"
    assert isinstance(sanitized[0]["facts_json"]["ts"], str)

    # 2. Projection exception inside complete_batch_job is isolated by SAVEPOINT; job still completes!
    service = workspace.CustomQCWorkspaceService()
    md = sa.MetaData()
    job_table = service._batch_job_table.to_metadata(md, schema=None)
    env_table = service._record_result_envelope_table.to_metadata(md, schema=None)
    engine = create_engine("sqlite://")
    md.create_all(engine)
    create_qc_evaluation_items_table(engine)
    service._batch_job_table = job_table
    service._record_result_envelope_table = env_table
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(workspace, "_session", factory)

    now = datetime(2026, 12, 6, 10, 0, 0)
    with engine.begin() as conn:
        conn.execute(
            job_table.insert().values(
                id="job-m3-savepoint",
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="running",
                rule_code="CUSTOMER-RULE-LIBRARY",
                rule_name="综合测试",
                scene="final",
                scope="final",
                total_records=1,
                created_at=now,
                updated_at=now,
                filters_json=json.dumps({"rule_set_key": "generic_qc_v1"}),
            )
        )
        conn.execute(
            job_table.insert().values(
                id="job-m2-sample-val",
                draft_id="sichuan-rule-library",
                created_by="tester",
                status="running",
                rule_code="CUSTOMER-RULE-LIBRARY",
                rule_name="样本验证",
                scene="final",
                scope="final",
                total_records=1,
                created_at=now,
                updated_at=now,
                filters_json=json.dumps(
                    {"rule_set_key": "generic_qc_v1", "sample_pool_id": "pool-1"}
                ),
            )
        )

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated evaluation_items DB write failure")

    monkeypatch.setattr(workspace, "sync_job_evaluation_items_if_ready", _boom)

    # Must NOT raise and must commit status='completed'
    service.complete_batch_job(
        job_id="job-m3-savepoint",
        summary={"total_records": 1, "success_count": 1, "failed_count": 0},
        items=_sample_items()[:1],
        failed_records=[],
        persist_record_envelopes=False,
    )
    with engine.connect() as conn:
        status_val = conn.execute(
            sa.select(job_table.c.status).where(job_table.c.id == "job-m3-savepoint")
        ).scalar_one()
    assert status_val == "completed"

    # 3. Sample-validation job skips evaluation_items sync completely
    monkeypatch.setattr(
        workspace, "sync_job_evaluation_items_if_ready", sync_job_evaluation_items_if_ready
    )
    service.complete_batch_job(
        job_id="job-m2-sample-val",
        summary={"total_records": 1, "success_count": 1, "failed_count": 0},
        items=_sample_items()[:1],
        failed_records=[],
        persist_record_envelopes=False,
    )
    with factory() as session:
        assert query_job_rule_breakdown(session, root_job_id="job-m2-sample-val") == []
    engine.dispose()

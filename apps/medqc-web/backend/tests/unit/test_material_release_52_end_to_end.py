"""从物理 CDM 冻结到 52 条规则执行、结果落库、两个角色读回。只用隔离合成数据。"""
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.database import clinical_connection as clinical
from app.routers import qc_sichuan
from app.services import case_material_capture, case_material_snapshot, clinical_source_contract
from app.services.bundles import assembly
from app.services.sichuan_qc_service import SichuanQCService
from app.services.luxian_0609.phase_scope import partition_luxian_0609_rule_scope
from tests.unit.test_luxian_0609_task_plan_freeze_probe import _NoModel, _settings
from tests.unit import test_pr187_real_db_dual_role_end_to_end as store

IDENTITY = ("TEST-INST", "TEST-PATIENT", "TEST-VISIT")
FIRST = "LX0609-01-02-01"


def _capture(monkeypatch, record_datetime):
    """只替换 PostgreSQL 连接和系统目录合同，业务查询使用实际 SQL。"""
    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.connect() as conn, monkeypatch.context() as patch:
            conn.exec_driver_sql("CREATE TABLE pg_namespace (nspname TEXT)")
            conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS cdm")
            conn.exec_driver_sql(
                "CREATE TABLE cdm.inpat_registration (institute_id TEXT, patient_id TEXT, "
                "visit_id TEXT, admission_datetime TEXT)"
            )
            conn.exec_driver_sql(
                "CREATE TABLE cdm.first_course_record (institute_id TEXT, patient_id TEXT, "
                "visit_id TEXT, document_id TEXT, document_title TEXT, record_content TEXT, "
                "record_datetime TEXT, submit_datetime TEXT)"
            )
            for table in ("admission_record", "discharge_record"):
                conn.exec_driver_sql(f"CREATE TABLE cdm.{table} AS SELECT * FROM cdm.first_course_record")
            conn.exec_driver_sql(
                "INSERT INTO cdm.inpat_registration VALUES (?, ?, ?, '2026-06-01 00:00:00')",
                IDENTITY,
            )
            # 同患者另一住院的按时首程不得被用于本次住院。
            for visit, clock in (("OTHER", "01:00:00"), (IDENTITY[2], record_datetime)):
                if clock:
                    conn.exec_driver_sql(
                        "INSERT INTO cdm.first_course_record VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (*IDENTITY[:2], visit, "FIRST", "首次病程记录", "已完成病史采集、体格检查、诊断分析和治疗计划。",
                         f"2026-06-01 {clock}", "2026-06-01 10:00:00"),
                    )
            conn.commit()
            inspector = sa.inspect(conn)
            names = inspector.get_table_names(schema="cdm")
            columns = {t: [c["name"] for c in inspector.get_columns(t, schema="cdm")] for t in names}
            # SQLite 不支持 PG 的连接属性、只读事务设置，读操作本身保留。
            execute = conn.exec_driver_sql
            patch.setattr(conn, "execution_options", lambda **_: conn)
            patch.setattr(conn, "exec_driver_sql", lambda sql, *a, **kw: (
                None if sql.startswith("SET ") else execute(sql, *a, **kw)
            ))
            patch.setattr(engine, "connect", lambda: conn)
            patch.setattr(assembly, "_source_engine", lambda _: engine)
            patch.setattr(assembly, "_get_table_columns", lambda schema, t: columns.get(t, []))
            patch.setattr(case_material_capture, "_select_capture_submitter", lambda _: None)
            patch.setattr(clinical_source_contract, "inspect_source", lambda *a, **kw: {
                "read_only": True, "account_read_only": True,
                "dependencies": [{"table": t, "status": "structure_ready"} for t in names],
            })
            patch.setenv("QC_PRIMARY_FOUR_MATERIAL_ENABLED", "false")
            patch.setenv("QC_DAILY_MATERIAL_ENABLED", "false")
            conn.commit()
            return case_material_capture.capture(identity=IDENTITY)
    finally:
        engine.dispose()


async def _evaluate(state, rules):
    service = object.__new__(SichuanQCService)
    service.client = service.adjudicator_client = _NoModel()
    bundle = dict(
        scene="running", source_schema="cdm",
        institute_id=IDENTITY[0], patient_id=IDENTITY[1], visit_id=IDENTITY[2],
    )
    with case_material_snapshot.activate(state):
        data = await service.evaluate_running_final_bundle_input(
            bundle, rule_set_key="luxian_0609_qc_v1", rule_ids=list(rules),
            evaluation_as_of_date="2026-06-05", evaluation_horizon_policy="frozen_task_date",
            task_settings=_settings(basic_timeliness=True), use_execution_cache=False,
        )
    return data["parsed_evaluation_results"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("clock", "expected"), [
    (None, "data_gap"), ("08:00:00", "compliant"), ("09:00:00", "non_compliant"),
])
async def test_all_active_rules_one_capture_store_and_readback(monkeypatch, tmp_path, clock, expected):
    requested = (
        set(qc_sichuan.get_luxian_0609_customer_delivery_rule_ids())
        - qc_sichuan.get_luxian_0609_acceptance_only_rule_ids()
        - set(qc_sichuan.LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS)
    )
    rules, paused = partition_luxian_0609_rule_scope(requested)
    assert (len(rules), len(paused)) == (52, 31)
    monkeypatch.setattr(clinical, "configured", lambda: True)
    with clinical.selected({"id": "independent_cdm", "binding": "synthetic"}):
        state = _capture(monkeypatch, clock)
        assert state["automatic_material"]["protocol"] == "cdm-auto-v1"
        assert len(state["tables"]["first_course_record"]) == int(clock is not None)
        results = await _evaluate(state, rules)
    actual = {r["rule_id"]: r["status"] for r in results}
    assert len(results) == len(rules) and set(actual) == set(rules)
    # 观察期只有四天，远未达到阶段小结的三十天门槛。
    targets = dict.fromkeys(rules, "data_gap")
    targets[FIRST] = expected
    targets["LX0609-10-04-01"] = "not_applicable"
    assert actual == targets
    ref = store.CaseRef(*IDENTITY)
    items = [{**r, **ref.as_dict(), "record_id": ref.visit_id} for r in results]
    engine, _, service, table, _ = store._build_isolated_workspace(monkeypatch, tmp_path, "matrix.db")
    try:
        store._seed_job_and_complete(
            engine=engine, service=service, batch_table=table, job_id="matrix",
            selected_rule_ids=list(rules), refs=[ref], items=items, failed_records=[],
            rule_results=[{"rule_code": r["rule_id"], "items": [r]} for r in items],
        )
        key = store.keyed_ref("rec", ref.as_key(), hmac_key=store.SYNTHETIC_KEY)
        for role, user, scope, restricted in store._roles_fixture([ref]):
            request = SimpleNamespace(state=SimpleNamespace(trace_id=role, doctor_case_scope=scope))
            record = (await qc_sichuan.get_workspace_batch_job_record_result(
                request=request, job_id="matrix", record_ref=key, current_user=user,
            ))["data"]
            visible = {r["rule_id"]: r["status"] for r in record["items"]}
            assert visible == {k: v for k, v in actual.items() if not restricted or v == "non_compliant"}
            assert len(visible) == len(record["items"])
            assert record["confirmed_issue_count"] == int(expected == "non_compliant")
    finally:
        engine.dispose()

"""8 条规则的业务验收。使用同一冻结读数器、生产执行器与保存信封，不访问临床库。"""
from contextlib import nullcontext
import json
import re

import pytest

from antimicrobial_effect_test_support import FrozenAntimicrobialEffectClient, MANUAL_EFFECT_FACTS
from test_luxian_0609_068_role_evidence import _Client, _item
from test_lx0609_evidence_first_060401 import (
    _fake_generate_response, _llm_json_doc, _ScriptedFakeLlmClient, _unknown_scope,
)
from app.services import case_material_snapshot
from app.services.material_review import material_review
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows, SourceEvidenceQueryError, build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_basic_timeliness import execute_luxian_0609_native_basic_timeliness
from app.services.luxian_0609.native_exam_lab_execution import execute_luxian_0609_native_exam_lab_rules
from app.services.luxian_0609.native_extended_document_execution import execute_luxian_0609_native_extended_document_rules
from app.services.luxian_0609.native_tumor_pathology_execution import execute_luxian_0609_native_tumor_pathology_rules
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609_result_aggregator import CANONICAL_RESULT_DELIVERY_MODE, aggregate_luxian_0609_results
from app.services.qc_workspace.canonical_result_store import envelope_item_from_rule_result

ADM, FIRST, TIME, HAS, EFFECT, APPROVE, CT, COURSE = (
    "LX0609-" + code for code in (
        "01-01-01", "01-02-01", "06-04-01", "06-04-02", "05-01-03", "08-02-02", "06-01-03", "06-01-01"
    )
)
EXAM_RULES = (CT, COURSE, *(f"LX0609-06-{code}" for code in (
    "01-02", "01-04", "01-05", "03-02", "03-03", "03-04", "03-05", "03-06",
)))
PATH_RULES = tuple(f"LX0609-06-02-0{i}" for i in range(1, 4))
ORDER = "inpat_nondrug_order.exam_lab_order"
OK, BAD, GAP, ERR = "compliant", "non_compliant", "data_gap", "technical_error"
pytestmark = pytest.mark.asyncio


async def exercise(ids, rows, client=None, *, protocol=True, errors=(), truncated=(), unused=False):
    scopes = {}

    def read(**params):
        k = params["source_key"]
        if k in errors:
            raise SourceEvidenceQueryError(k)
        docs = rows.get(k, [])
        scopes[k] = _unknown_scope(status="available" if docs else "empty_unconfirmed", row_count=len(docs))
        return SnapshotSourceRows.create(
            source_key=k, rows=tuple(docs), truncated=k in truncated, limit_rows=200,
            material_scope=scopes[k] if protocol else None,
        )

    if unused:
        scopes["consultation_record"] = _unknown_scope(status="empty_unconfirmed", row_count=0)
    ctx = {"automatic_material": {"protocol": "cdm-auto-v1", "sources": scopes}}
    activation = case_material_snapshot.activate(ctx) if protocol else nullcontext()
    with material_review(), activation:
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=ids, institute_id="I", patient_id="P", visit_id="V",
            source_schema="cdm", created_at="2026-06-05T12:00:00+08:00",
            evaluation_as_of_date="2026-06-05", evaluation_horizon_policy="frozen_task_date",
            row_reader=read,
        )
        shared = dict(evidence_snapshot=session.snapshot, evidence_materials=session.materials)
        outputs = []
        for family in ((ADM, FIRST), EXAM_RULES, PATH_RULES, (TIME, HAS, EFFECT, APPROVE, "LX0609-10-01-01")):
            chosen = tuple(k for k in ids if k in family)
            if not chosen:
                continue
            args = dict(rule_ids=chosen, decision_rule_ids=chosen, **shared)
            if ADM in family:
                output = execute_luxian_0609_native_basic_timeliness(**args, evidence_payload=None)
            elif family == PATH_RULES:
                output = await execute_luxian_0609_native_tumor_pathology_rules(
                    **args, wrapper_rules=(), evidence_payload={}, institute_id="I", patient_id="P",
                    visit_id="V", source_schema="cdm", llm_client=client,
                )
            elif CT in family:
                output = await execute_luxian_0609_native_exam_lab_rules(
                    **args, wrapper_rules=(), evidence_payload={}, llm_client=client,
                )
            else:
                output = await execute_luxian_0609_native_extended_document_rules(**args, llm_client=client)
            outputs.append(output)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=tuple(d for o in outputs for d in o.decisions), expected_rule_ids=ids,
            snapshot=session.snapshot, evidence_materials=session.materials,
        )
        results = aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": k, "rule_code": k, "name": k} for k in ids],
            execution_results=[], reduced_decisions=reduced, delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=tuple(f for o in outputs for f in o.customer_display_facts),
            audit_context=shared,
        )
    by_id = {r["rule_id"]: r for r in results}
    assert set(by_id) == set(ids) and len(results) == len(ids)
    for r in results:
        if r["status"] != ERR:
            saved = envelope_item_from_rule_result(r, hmac_key="offline-only")
            assert saved["status"] == r["status"]
    return by_id


def at(hour, day=1):
    return f"2026-06-{day:02d} {hour:02d}:00:00"


@pytest.mark.parametrize("case,rule,field,hour,expected", [
    ("A01", ADM, "record_time", 12, OK), ("A02", ADM, "record_time", 24, OK),
    ("A03", ADM, "record_time", 25, BAD), ("A04", FIRST, "record_time", 7, OK),
    ("A05", FIRST, "record_time", 8, OK), ("A06", FIRST, "record_time", 9, BAD),
    # WP-A 方案 B（MEDQC-611）：文书完成类规则缺失 record_time 时采用有效 submit_datetime 对称判定合规与超时。
    ("A07", FIRST, "submit_datetime", 9, BAD), ("A08", FIRST, None, 0, GAP),
    ("A09", FIRST, "record_time", -1, GAP),
])
async def test_time(case, rule, field, hour, expected):
    rows = {"inpat_registration": [{"admission_datetime": at(0)}]}
    if field:
        doc = {"document_id": "A", field: at(hour % 24, 1 + hour // 24) if hour >= 0 else "invalid",
               "record_content": "已完成病史采集、体格检查、诊断分析和治疗计划。"}
        if rule == ADM:
            doc.update(chief_complaint="腹痛3天", document_title="入院记录")
            rows["admission_record"] = [doc]
        else:
            rows["first_course_record"] = [dict(doc, document_title="首次病程记录")]
    for protocol in (True, False):
        r = (await exercise((rule,), rows, protocol=protocol))[rule]
        assert r["status"] == expected, (case, protocol, r["status"], r["reason_code"])


LAB = dict(document_id="L1", test_id="T1", item_name="血钾", abnormal_indicator="PL", report_time=at(10))
L2 = dict(LAB, document_id="L2", test_id="T2", item_name="血钠")


def treatment(hour, *, first=False):
    return {"document_id": f"D{hour}", "test_id": "T1", "record_time": at(hour),
            "first_disposition_time" if first else "disposition_time": at(hour)}


@pytest.mark.parametrize("case,docs,labs,expected", [
    ("B01", [treatment(12)], [LAB], OK), ("B02", [treatment(16)], [LAB], OK),
    ("B03", [treatment(18, first=True)], [LAB], BAD),
    ("B04", [treatment(18)], [LAB], GAP),
    ("B05", [treatment(18), treatment(12)], [LAB], OK),
    ("B06", [dict(document_id="D", test_id="T1", record_time=at(18),
                  record_content="已完成首次有效处置，现补记。")], [LAB], GAP),
    ("B07", [dict(document_id="D", test_id="T1", record_time=at(12), record_content="")], [LAB], GAP),
    ("B08", [treatment(18, first=True)], [LAB, L2], BAD),
    ("B09", [treatment(18, first=True), dict(treatment(14), document_id="D2", test_id="T2")], [LAB, L2], BAD),
    ("B10", [dict(treatment(12), test_id=None)], [LAB, L2], GAP),
])
async def test_critical(case, docs, labs, expected):
    rows = {"labtest_item_report": labs, "crisis_value_record": docs}
    for protocol in (True, False):
        client = _ScriptedFakeLlmClient([TimeoutError("offline")] if case == "B09" else [
            _fake_generate_response(json.dumps({
                "results": [{
                    "event_id": "E1",
                    "status": "matched",
                    "doc_id": "D1",
                    "evidence_quote": "已完成首次有效处置，现补记。",
                }]
            }, ensure_ascii=False))
        ])
        result = await exercise((TIME, HAS), rows, client, protocol=protocol)
        r = result[TIME]
        assert r["status"] == expected, (case, r["status"], r["reason_code"])
        if case in {"B01", "B02", "B03", "B04", "B05"}:
            assert result[HAS]["status"] == OK
        if case in {"B08", "B09"}:
            events = r["customer_display_facts"]["event_results"]
            assert [e["event_status"] for e in events] == [BAD, OK if case == "B09" else GAP]
            assert result[HAS]["status"] == (OK if case == "B09" else GAP)
            assert not client.calls
        if case in {"B07", "B10"}:
            assert result[HAS]["status"] == GAP


EFFECT_TEXT = "美罗培南疗效评价：有效；安全性评价：未见药物不良反应。"
APPROVAL = "主任医师指示：患者病情稳定，批准办理出院。"


class SemanticDouble:
    def __init__(self, mode):
        self.mode = mode
        self.prompts = []

    async def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        if "requested_pairs" in prompt:
            if self.mode == "C05":
                raise TimeoutError("offline")
            if self.mode == "C06":
                return {"content": "{bad json"}
            body = json.loads(prompt.split("INPUT_JSON=")[1])["documents"][0]["content"]
            assert EFFECT_TEXT in body
            return await FrozenAntimicrobialEffectClient(
                {body: MANUAL_EFFECT_FACTS[EFFECT_TEXT]}
            ).generate(prompt, **kwargs)
        if "unmatched_current_clause_ids" in prompt:
            clause = re.search(r'"clause_id":\s*"(C\d+)","text":\s*"胸部CT提示右肺上叶结节', prompt)
            assert clause
            return {"content": json.dumps({
                "schema_version": "ct-order-course-facts-v3",
                "events": [{"event_position": 1, "order_position": 1,
                            "record_state": "consistent_description", "clause_ids": [clause.group(1)]}],
                "unmatched_current_clause_ids": [],
            }), "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        quote = "拟请示上级医师是否同意出院。" if self.mode == "C03" else APPROVAL
        return await _Client(_item(
            "doc_01", opinion="conditional" if self.mode == "C03" else "approved", quote=quote
        )).generate(prompt, **kwargs)


def course_rows(case):
    body = EFFECT_TEXT + APPROVAL
    if case == "C03":
        body = "拟请示上级医师是否同意出院。"
    if case == "C09":
        body = "患者生命体征平稳，今日继续观察病情。"
    return {
        "inpat_registration": [{"patient_status": "出院", "admission_datetime": at(0),
                                "discharge_datetime": at(12, 3)}],
        "discharge_record": [{"document_id": "OUT", "record_time": at(12, 3)}],
        "inpat_drug_order": [{"order_id": "O1", "generic_name": "美罗培南",
                              "planned_start_datetime": at(10)}],
        "senior_course_record" if case == "C08" else "daily_course_record":
            [] if case == "C07" else [{"document_id": "DAILY", "record_time": at(10, 3),
                                       "record_content": body}],
    }


@pytest.mark.parametrize("case", [f"C{i:02}" for i in range(1, 10)])
async def test_semantic(case):
    ids = (EFFECT,) if case == "C01" else (
        (EFFECT, APPROVE) if case in {"C04", "C05", "C06"} else (APPROVE,)
    )
    client = SemanticDouble(case)
    result = await exercise(ids, course_rows(case), client)
    legacy = await exercise(ids, course_rows(case), SemanticDouble(case), protocol=False)
    assert {k: v["status"] for k, v in legacy.items()} == {k: v["status"] for k, v in result.items()}
    actual = {k: (v["status"], v["reason_code"]) for k, v in result.items()}
    if EFFECT in ids:
        assert result[EFFECT]["status"] == (ERR if case in {"C05", "C06"} else OK), actual
    if APPROVE in ids:
        states = {"C03": {GAP}, "C07": {GAP}, "C09": {ERR}}
        assert result[APPROVE]["status"] in states.get(case, {OK}), actual
    if case == "C03":
        # cdm-auto-v1 模式下模型已确定性判为 conditional（非 unknown），但病程来源覆盖未获证明，
        # 按 R4/R4.1 正式优先级归因为 source_readiness_unproven；非自动取材无副本对照保持 positive_assertion_not_explicit。
        assert result[APPROVE]["reason_code"] == "source_readiness_unproven", actual
        assert legacy[APPROVE]["reason_code"] == "positive_assertion_not_explicit", legacy[APPROVE]
    if case == "C04":
        assert len(client.prompts) >= 2


async def test_068_reason_code_distinguishes_semantic_insufficiency_from_unproven_coverage():
    """显式区分两类 068 待核原因：来源完整但语义证据不足 vs 来源完整性不足无法安全判断缺失。"""
    # 1) 来源完整（cdm-auto-v1 正向发布覆盖完整）但模型返回 unknown（语义证据不足）-> positive_assertion_not_explicit
    rows_complete = course_rows("C03")
    rows_complete["senior_course_record"] = []
    complete_scopes = {
        "daily_course_record": {
            "protocol": "cdm-auto-v1", "status": "available", "coverage": "complete",
            "can_judge_clinical_absence": True, "publication": "verified",
            "publication_metadata_status": "metadata_available", "row_count": 1,
        },
        "senior_course_record": {
            "protocol": "cdm-auto-v1", "status": "empty", "coverage": "complete",
            "can_judge_clinical_absence": True, "publication": "verified",
            "publication_metadata_status": "metadata_available", "row_count": 0,
        },
    }

    def read_complete(**params):
        k = params["source_key"]
        docs = rows_complete.get(k, [])
        scope = complete_scopes.get(k, _unknown_scope(status="available" if docs else "empty_unconfirmed", row_count=len(docs)))
        return SnapshotSourceRows.create(
            source_key=k, rows=tuple(docs), truncated=False, limit_rows=200, material_scope=scope,
        )

    ctx_complete = {
        "tables": {
            "daily_course_record": list(rows_complete["daily_course_record"]),
            "senior_course_record": [],
        },
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "publication": {"status": "metadata_available", "rows": {}},
            "sources": complete_scopes,
        },
    }
    unknown_client = _Client(_item("doc_01", opinion="unknown", quote=""))
    with material_review(), case_material_snapshot.activate(ctx_complete):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(APPROVE,), institute_id="I", patient_id="P", visit_id="V",
            source_schema="cdm", created_at="2026-06-05T12:00:00+08:00",
            evaluation_as_of_date="2026-06-05", evaluation_horizon_policy="frozen_task_date",
            row_reader=read_complete,
        )
        output = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(APPROVE,), decision_rule_ids=(APPROVE,),
            evidence_snapshot=session.snapshot, evidence_materials=session.materials,
            llm_client=unknown_client,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=output.decisions, expected_rule_ids=(APPROVE,),
            snapshot=session.snapshot, evidence_materials=session.materials,
        )
        res_complete = aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": APPROVE, "rule_code": APPROVE, "name": APPROVE}],
            execution_results=[], reduced_decisions=reduced, delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=output.customer_display_facts,
            audit_context={"evidence_snapshot": session.snapshot, "evidence_materials": session.materials},
        )[0]
    assert (res_complete["status"], res_complete["reason_code"]) == (GAP, "positive_assertion_not_explicit")

    # 2) 来源完整性不足（cdm-auto-v1 覆盖未知）且模型已确定性排除批准（not_found）-> source_readiness_unproven
    not_found_client = _Client(_item("doc_01", opinion="not_found", quote=""))
    res_unproven = (await exercise((APPROVE,), course_rows("C03"), not_found_client))[APPROVE]
    assert (res_unproven["status"], res_unproven["reason_code"]) == (GAP, "source_readiness_unproven")


def imaging_rows():
    base = dict(exam_id="E1", exam_name="胸部CT", modality="CT")
    return {
        ORDER: [dict(order_id="O1", order_name="胸部CT", order_status="已完成")],
        "exam_master": [dict(base, order_id="O1", exam_time=at(9), exam_result_status="已完成")],
        "exam_item_report": [dict(base, document_id="R1", report_time=at(10),
                                  document_status="已发布", exam_conclusion="右肺上叶结节。")],
        "daily_course_record": [dict(document_id="DAILY", record_time=at(13),
            record_content="胸部CT提示右肺上叶结节，结合持续咳嗽考虑感染，予抗感染治疗。")],
    }


@pytest.mark.parametrize("case", [f"D{i:02}" for i in range(1, 11)])
async def test_imaging(case):
    rows = imaging_rows()
    reports, masters = rows["exam_item_report"], rows["exam_master"]
    if case == "D01":
        masters.clear()
    if case == "D02":
        masters.clear()
        rows[ORDER][0].update(order_name="腰椎MRI", order_status="执行")
        reports[0].update(exam_name="肌骨彩超", modality="US", exam_conclusion="彩超所见。")
    if case in {"D03", "D04", "D06"}:
        masters.append(dict(masters[0], order_id="O2", exam_id="E2"))
        rows[ORDER].append(dict(rows[ORDER][0], order_id="O2"))
        if case == "D03":
            masters[1].update(exam_name="腰椎MRI", modality="MRI")
            rows[ORDER][1].update(order_name="腰椎MRI")
        if case == "D04":
            reports.append(dict(reports[0], exam_id="E2", document_id="R2"))
    if case == "D07":
        reports[0]["item_id"] = "I1"
        reports.append(dict(reports[0], item_id="I2", document_id="R2"))
    if case == "D08":
        masters[0]["exam_time"] = at(11)
    ids = (CT, COURSE) if case in {"D09", "D10"} else (CT,)
    for status in (["草稿", "待发布", "未发布", "已撤回"] if case == "D05" else ["已发布"]):
        reports[0]["document_status"] = status
        errors = ("daily_course_record",) if case == "D10" else ()
        result = await exercise(ids, rows, SemanticDouble(case), errors=errors)
        legacy = await exercise(ids, rows, SemanticDouble(case), errors=errors, protocol=False)
        if case in {"D03", "D06"}:
            # B3（X07）：完整来源（legacy）在出院时缺正式报告判不合规；覆盖未证（protocol=True）保持 data_gap。
            assert legacy[CT]["status"] == BAD
        else:
            assert {k: v["status"] for k, v in legacy.items()} == {k: v["status"] for k, v in result.items()}
        r = result[CT]
        assert r["status"] == (OK if case in {"D04", "D07", "D09", "D10"} else GAP), (
            case, status, r["status"], r["reason_code"])
        facts = r["customer_display_facts"]
        events = facts["event_results"]
        if case in {"D03", "D04", "D06"}:
            assert len(events) == 2
        if case == "D01":
            assert "report_present" in str(events)
        if case == "D02":
            assert "肌骨彩超" in str(facts) and "腰椎MRI" in str(events)
        if case == "D07":
            assert len(events) == 1
        if COURSE in ids:
            assert result[COURSE]["status"] == (OK if case == "D09" else ERR), result[COURSE]["reason_code"]


def combined_material():
    rows = {**course_rows("C04"), **imaging_rows()}
    rows["daily_course_record"][0]["record_content"] += EFFECT_TEXT + APPROVAL
    rows["daily_course_record"][0]["record_time"] = at(10, 3)
    rows["exam_master"][0]["exam_time"] = at(8, 3)
    rows["exam_item_report"][0]["report_time"] = at(9, 3)
    rows["admission_record"] = [dict(document_id="AD", record_time=at(1, 2),
                                      document_title="入院记录", chief_complaint="腹痛3天",
                                      record_content="已完成病史采集、体格检查、诊断分析和治疗计划。")]
    rows["first_course_record"] = [dict(document_id="FC", submit_datetime=at(9),
                                         document_title="首次病程记录", record_content="病史特点及治疗计划。")]
    rows["labtest_item_report"] = [LAB, L2]
    rows["crisis_value_record"] = [treatment(18, first=True), dict(treatment(19), test_id="T2")]
    return rows


async def test_eight_rules_one_snapshot_and_persisted_role_views(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import test_pr187_real_db_dual_role_end_to_end as store

    ids = (ADM, FIRST, CT, COURSE, HAS, TIME, EFFECT, APPROVE)
    ref = store.CaseRef("I", "P", "V")
    client = SemanticDouble("C05")
    actual = await exercise(ids, combined_material(), client)
    def signature(results):
        return {k: (r["status"], r["reason_code"], r.get("customer_display_facts")) for k, r in results.items()}

    for kwargs in ({"protocol": False}, {"unused": True}):
        control = await exercise(ids, combined_material(), SemanticDouble("C05"), **kwargs)
        assert signature(control) == signature(actual)
    states = {k: (r["status"], r["reason_code"]) for k, r in actual.items()}
    # WP-A 方案 B（MEDQC-611）：首次病程缺失 record_time 时采用有效 submit_datetime（9h > 8h）判不合规。
    assert {k: s for k, (s, _) in states.items()} == {
        ADM: BAD, FIRST: BAD, CT: OK, COURSE: OK, HAS: OK, TIME: BAD, EFFECT: ERR, APPROVE: OK,
    }, states
    job = "qc-synthetic-eight"
    items = [{**r, **ref.as_dict(), "record_id": ref.visit_id}
             for r in actual.values() if r["status"] != ERR]
    failed = store._build_luxian_execution_failure_record(
        rule_job_id=job, rule_id=EFFECT, rule_code=EFFECT, rule_name="抗菌药物疗效及安全性评价",
        record_id=ref.visit_id, record_key=ref.as_key(), **ref.as_dict(),
        raw_status=ERR, eval_item=actual[EFFECT], metadata={},
    )
    engine, _, service, table, _ = store._build_isolated_workspace(monkeypatch, tmp_path, "eight.db")
    try:
        store._seed_job_and_complete(
            engine=engine, service=service, batch_table=table, job_id=job, selected_rule_ids=list(ids),
            refs=[ref], items=items, failed_records=[failed],
            rule_results=[{"rule_code": item["rule_id"], "items": [item]} for item in items],
        )
        key = store.keyed_ref("rec", ref.as_key(), hmac_key=store.SYNTHETIC_KEY)
        for role, user, scope, restricted in store._roles_fixture([ref]):
            request = SimpleNamespace(state=SimpleNamespace(trace_id=role, doctor_case_scope=scope))
            args = dict(request=request, job_id=job, record_ref=key, current_user=user)
            read = store.qc_sichuan.get_workspace_batch_job_record_result
            record = (await read(**args))["data"]
            assert record == (await read(**args))["data"]
            assert record["confirmed_issue_count"] == 3
            saved = {item["rule_id"]: item["status"] for item in record["items"]}
            assert saved == {k: s for k, (s, _) in states.items() if s != ERR and (not restricted or s == BAD)}
            if restricted:
                assert record["failed_rules"] == []
                suggestions = {item["rule_id"]: item["suggestion"] for item in record["items"]}
                assert "超时原因" in suggestions[ADM] and "请补充入院记录" not in suggestions[ADM]
                assert "首次有效处置" in suggestions[TIME]
                assert "血钠" not in json.dumps(record["items"], ensure_ascii=False)
                cv = next(item for item in record["items"] if item["rule_id"] == TIME)
                assert sorted(e["record_time"] for e in cv["evidence"]) == [
                    "2026-06-01 10:00:00", "2026-06-01 18:00:00",
                ]
            else:
                assert len(record["failed_rules"]) == 1
                assert "血钠" in json.dumps(record["items"], ensure_ascii=False)
    finally:
        engine.dispose()

@pytest.mark.parametrize("hour,first", [(12, False), (18, False), (18, True)])
async def test_action_quote_is_not_written_time(hour, first):
    # 仅正文提供处置时刻，记录时间恒为 19:00。这里固定关联号以隔离时间变量。
    stamp = f"{hour}:00"
    text = f"{stamp}已予补钾处置。" if not first else f"{stamp}首次有效处置，已予补钾。"
    client = _ScriptedFakeLlmClient([_fake_generate_response(json.dumps({
        "results": [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": text}]
    }, ensure_ascii=False))], model=f"poc-{hour}-{first}")
    rows = {"labtest_item_report": [LAB], "crisis_value_record": [
        {"document_id": "DA", "test_id": "T1", "record_content": text, "record_time": at(19)}
    ]}
    result = await exercise((TIME, HAS), rows, client)
    assert result[TIME]["status"] == GAP and len(client.calls) == 1
    assert result[TIME]["customer_display_facts"]["event_results"][0]["record_time"] == at(19)


async def test_missing_query_error_truncation_and_legacy_isolation():
    rows = {"labtest_item_report": [LAB], "crisis_value_record": [treatment(12)]}
    for kwargs, status, reason in [
        ({"truncated": ("labtest_item_report",)}, GAP, "source_truncated"),
        ({"errors": ("labtest_item_report",)}, ERR, "source_query_error"),
    ]:
        r = (await exercise((TIME,), rows, **kwargs))[TIME]
        assert (r["status"], r["reason_code"]) == (status, reason)
    from app.services.material_review import reviewing_material
    assert not reviewing_material(TIME)
    with pytest.raises(ValueError), material_review():
        assert reviewing_material(TIME) and not reviewing_material("LX0609-06-04-03")
        raise ValueError("模拟任务异常退出")
    assert not reviewing_material(TIME)


@pytest.mark.parametrize("flag", [0, "0", False])
async def test_first_time_and_negative_flag_conflict_is_not_overdue(flag):
    docs = [dict(treatment(18, first=True), is_first_disposition=flag)]
    results = await exercise((TIME, HAS), {"labtest_item_report": [LAB], "crisis_value_record": docs})
    assert results[TIME]["status"] == GAP


async def test_plan_and_time_conflict_cannot_prove_action():
    quote = "尚未处置，计划于18:00补钾。"
    rows = {"labtest_item_report": [LAB], "crisis_value_record": [
        dict(treatment(18, first=True), record_content=quote),
    ]}
    client = _ScriptedFakeLlmClient([_fake_generate_response(json.dumps({
        "results": [{"event_id": "E1", "status": "not_found", "doc_id": "", "evidence_quote": ""}]
    }, ensure_ascii=False))], model="poc-negated")
    for extractor in (client, None):
        results = await exercise((TIME, HAS), rows, extractor)
        assert results[TIME]["status"] == results[HAS]["status"] == GAP


async def test_failed_sodium_course_keeps_independent_potassium_event():
    rows = {"labtest_item_report": [LAB, L2], "crisis_value_record": [treatment(18, first=True)],
            "daily_course_record": [{"document_id": "D2", "record_time": at(14),
                                     "record_content": "血钠危急值，已予处置。"}]}
    client = _ScriptedFakeLlmClient([TimeoutError("offline")], model="poc-course-failure")
    results = await exercise((TIME, HAS), rows, client)
    # A02 P0：血钾独立确定超时（non_compliant）保留，血钠模型超时单事件隔离为 technical_error，06-04-02 整体 technical_error。
    assert results[TIME]["status"] == BAD
    events = results[TIME]["customer_display_facts"]["event_results"]
    assert [(e["critical_item_names"], e["event_status"]) for e in events] == [
        (["血钾"], BAD), (["血钠"], ERR),
    ]
    assert results[HAS]["status"] == ERR

async def test_cache_reuses_only_semantics_and_rechecks_current_first_flag():
    text = "18:00首次有效处置，已予补钾。"
    match_resp = _fake_generate_response(json.dumps({
        "results": [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": text}]
    }, ensure_ascii=False))
    client = _ScriptedFakeLlmClient([match_resp, match_resp, match_resp], model="poc-cache-conflict")
    doc = dict(document_id="DX", test_id="T1", record_content=text, record_time=at(19))
    for flag, expected in [(True, BAD), (False, GAP), (0, GAP)]:
        rows = {"labtest_item_report": [LAB], "crisis_value_record": [dict(doc, is_first_disposition=flag)]}
        assert (await exercise((TIME,), rows, client))[TIME]["status"] == expected
    assert len(client.calls) == 3


async def test_long_document_does_not_erase_independent_action():
    rows = {"labtest_item_report": [LAB, L2], "crisis_value_record": [
        treatment(18, first=True),
        {"document_id": "D2", "test_id": "T2", "is_first_disposition": False,
         "record_content": "血钠危急值" + "长" * 6001, "record_time": at(12)},
    ]}
    client = _ScriptedFakeLlmClient([_fake_generate_response(json.dumps({
        "results": [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钠危急值长长长长"}]
    }, ensure_ascii=False))])
    results = await exercise((TIME, HAS), rows, client)
    assert results[TIME]["status"] == BAD
    events = results[TIME]["customer_display_facts"]["event_results"]
    assert [e["event_status"] for e in events] == [BAD, OK]


@pytest.mark.parametrize("rule", [ADM, FIRST, TIME, HAS, CT, COURSE, APPROVE, EFFECT])
async def test_empty_material_is_not_a_clinical_absence(rule):
    # 入院登记只能辅助定位，不足以证明本次没有任何目标事件。
    rows = {"inpat_registration": [{"admission_datetime": at(0)}]}
    for protocol in (True, False):
        result = (await exercise((rule,), rows, protocol=protocol))[rule]
        assert (result["status"], result["reason_code"]) == (GAP, "source_empty")


@pytest.mark.parametrize("rule", [TIME, HAS, CT, COURSE])
async def test_observed_non_target_survives_save_without_pilot_context(rule):
    # 无关病程不能替代检验或检查来源，真实可读的非目标记录则可以区分。
    rows = {"daily_course_record": [
        {"document_id": "D", "record_content": "患者病情平稳。", "record_time": at(10)}
    ]}
    for protocol in (True, False):
        result = (await exercise((rule,), rows, protocol=protocol))[rule]
        assert (result["status"], result["reason_code"]) == (GAP, "source_empty")
    rows["labtest_item_report"] = [dict(LAB, abnormal_indicator="N")]
    rows["exam_item_report"] = [dict(exam_id="R", exam_name="心脏彩超", document_id="R", report_time=at(10))]
    for protocol in (True, False):
        result = (await exercise((rule,), rows, protocol=protocol))[rule]
        assert result["status"] == "not_applicable"


@pytest.mark.parametrize("ids,rows,label", [
    (PATH_RULES, {}, "未见可核对的病理检查及报告"),
    ((TIME, HAS), {}, "未见检验结果明细"),
    ((TIME, HAS), {"labtest_item_report": [dict(LAB, abnormal_indicator="UNK")]}, "危急值标志"),
])
async def test_trigger_material_gap_is_not_a_missing_disposition(ids, rows, label):
    for r in (await exercise(ids, rows)).values():
        assert r["status"] == GAP
        assert label in r["data_gap_details"]["reason_label"]
        assert "未见对应处置" not in str(r)


async def test_confirmed_critical_event_without_disposition_stays_distinct():
    for r in (await exercise((TIME, HAS), {"labtest_item_report": [LAB]})).values():
        assert r["status"] == GAP
        assert "未见检验结果明细" not in str(r)

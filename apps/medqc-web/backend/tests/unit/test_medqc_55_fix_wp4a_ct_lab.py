"""MEDQC-55-RULES-BUSINESS-FIX-01 WP4-A 永久回归测试。

覆盖 CT/MRI 专项（X01–X04、X07–X12）+ 检验/培养专项（L01–L02、L04、L07–L08、L11）+ 用户确认口径 B3。
全量离线合成快照与模拟语义客户端，不调用真实模型。
"""

from __future__ import annotations

from datetime import timedelta
import json
from typing import Any

import pytest

from app.services.custom_qc_workspace_service import project_customer_safe_result_item
from app.services.material_review import material_review
from app.services.scoring_service import project_customer_items, score_result
from app.services.luxian_0609 import exam_finding_relevance, exam_reason_check
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.routine_lab_presence import ITEM_SOURCE
from app.services.luxian_0609_result_aggregator import aggregate_luxian_0609_results
from test_luxian_0609_native_exam_lab_execution import _fact_response
from test_luxian_0609_routine_lab_presence import BLOOD, START, URINE, sources as routine_sources
from test_medqc_ctmri_fix_01 import (
    ALL_FIVE_RULES,
    ORDER_SOURCE,
    _DispatchLlmClient,
    _protocol_kind,
    _run_five_rules,
    ct_consistency,
    fact_ext,
    finding_analysis,
    result_check,
)

R1, R2, R3, R4, R5 = ALL_FIVE_RULES
CULTURE_REPORT, CULTURE_RECORD, CULTURE_ANALYSIS = (
    "LX0609-06-03-02",
    "LX0609-06-03-03",
    "LX0609-06-03-04",
)
M, R, D = "exam_master", "exam_item_report", "daily_course_record"
LAB, ITEM = "labtest_master", "labtest_item_report"

NAME = "左膝关节MRI平扫"
FINDING = "左膝关节内侧半月板撕裂"
LONG = "左膝关节内侧半月板后角明显撕裂"
TIME = "2026-06-04 10:00:00"
PRE = "2026-06-03 09:00:00"
POST = "2026-06-04 16:00:00"
REASON = "左膝疼痛活动受限，拟行左膝关节MRI平扫明确半月板损伤情况。"
RECORDED = "今日左膝关节MRI平扫回报" + FINDING + "。"
CONFLICT = "今日已完成右膝关节MRI检查，提示半月板撕裂。"
SILENT = "一般情况可，继续观察。"
ANALYSIS = "结合左膝压痛及旋转碾压试验阳性，考虑本次疼痛由半月板撕裂所致，拟行关节镜修复。"


def _course(when: str, text: str, doc: str = "D1") -> dict[str, Any]:
    return {"document_id": doc, "record_time": when, "record_content": text}


def _ct_case(
    text: str = SILENT,
    when: str = POST,
    *,
    name: str = NAME,
    finding: str = FINDING,
) -> dict[str, tuple[dict[str, Any], ...]]:
    info = {
        "order_id": "O1",
        "exam_id": "X1",
        "exam_name": name,
        "modality": "MRI" if "MRI" in name else "CT",
    }
    return {
        "inpat_registration": (
            {
                "admission_datetime": "2026-06-01 08:00:00",
                "discharge_datetime": "2026-06-09 12:00:00",
            },
        ),
        "inpat_registration.discharge_horizon": (
            {"discharge_datetime": "2026-06-09 12:00:00"},
        ),
        ORDER_SOURCE: (
            {
                "order_id": "O1",
                "order_name": name,
                "order_status": "已执行",
                "prescribed_datetime": TIME,
            },
        ),
        M: ({**info, "exam_time": "2026-06-04 12:00:00"},),
        R: (
            {
                **info,
                "document_id": "R1",
                "report_time": "2026-06-04 14:00:00",
                "exam_impression": finding + "。",
            },
        ),
        D: (_course(when, text),) if text else (),
    }


def _protocol(prompt: str) -> str:
    if exam_reason_check.SCHEMA_VERSION in prompt:
        return "reason_02"
    if exam_finding_relevance.SCHEMA_VERSION in prompt:
        return "relevance_05"
    return _protocol_kind(prompt)


def _payload(prompt: str, anchor: str = "EVENTS_JSON=") -> Any:
    return json.JSONDecoder().raw_decode(prompt.split(anchor, 1)[1])[0]


def _make_ct_client(
    *,
    reason: bool = False,
    recorded: bool = False,
    conflicting: bool = False,
    analyzed: bool = False,
    recorded_position: int = 1,
) -> _DispatchLlmClient:
    def _respond(prompt: str, _idx: int) -> dict[str, Any]:
        kind = _protocol(prompt)
        if kind == "ct_01":
            return {
                "schema_version": ct_consistency.SCHEMA_VERSION,
                "events": [
                    {
                        "event_position": 1,
                        "order_position": 1,
                        "record_state": (
                            "contradictory_description" if conflicting else "consistent_description"
                        ),
                        "clause_ids": ["C1"],
                    }
                ],
                "unmatched_current_clause_ids": [],
            }
        if kind == "main_fact":
            catalog = _payload(prompt, "逐规则事件目录=")
            multi = fact_ext.MULTI_EVENT_SCHEMA_VERSION in prompt
            facts = []
            for rid, events in catalog.items():
                for event in events:
                    pos = event["event_position"]
                    present = {R2: reason, R4: recorded, R5: analyzed}[rid] and pos == recorded_position
                    if rid == R2 and NAME not in prompt:
                        present = False
                    ref = event["course_doc_positions"][-1:] if present else []
                    if present and rid == R4:
                        ref = event["course_doc_positions"][:1]
                    item: dict[str, Any] = {
                        "rule_id": rid,
                        "applicability": "applicable",
                        "semantic_state": "present" if present else "absent",
                        "positive_state": "positive" if rid == R5 else "not_relevant",
                        "course_doc_positions": list(ref) if present else [],
                    }
                    if multi:
                        item["event_position"] = pos
                    facts.append(item)
            return {
                "schema_version": (
                    fact_ext.MULTI_EVENT_SCHEMA_VERSION if multi else fact_ext.SCHEMA_VERSION
                ),
                "facts": facts,
            }
        if kind == "relevance_05":
            return {
                "schema_version": exam_finding_relevance.SCHEMA_VERSION,
                "events": [
                    {"event_position": ev["event_position"], "relevance": "related_abnormal"}
                    for ev in _payload(prompt, "REPORTS_JSON=")
                ],
            }
        if kind in ("reason_02", "result_04", "analysis_05"):
            data = _payload(prompt)
            docs = []
            versions = {
                "reason_02": exam_reason_check.SCHEMA_VERSION,
                "result_04": result_check.SCHEMA_VERSION,
                "analysis_05": finding_analysis.SCHEMA_VERSION,
            }
            byref = {doc["course_doc_ref"]: doc for doc in data["course_docs"]}
            for ev in data["events"]:
                pos = ev["event_position"]
                for ref in ev["course_doc_refs"]:
                    doc = byref[ref]
                    entry: dict[str, Any] = {
                        "course_doc_ref": ref,
                        "event_position": pos,
                        "quote_type": "none",
                    }
                    if kind == "reason_02":
                        yes = reason and REASON in doc["text"] and (
                            NAME in str(ev["orders"]) or FINDING in ev["report_hint"]
                        )
                        entry.update(
                            quote_type="reason_stated" if yes else "none",
                            quote=REASON if yes else "",
                        )
                    elif kind == "result_04":
                        yes = recorded and RECORDED in doc["text"] and FINDING in ev["report"]
                        category = (
                            "other_exam"
                            if "院外" in doc["text"]
                            else "result_conflicting"
                            if "未见" in doc["text"]
                            else "none"
                        )
                        entry.update(
                            quote_type="result_recorded" if yes else category,
                            quote=(
                                RECORDED
                                if yes
                                else (doc["text"] if category == "result_conflicting" else "")
                            ),
                            report_span=(
                                FINDING
                                if yes
                                else (LONG if category == "result_conflicting" else "")
                            ),
                        )
                    else:
                        parts = doc["fragments"]
                        yes = recorded and FINDING in str(parts) and FINDING in str(ev["report_fragments"])
                        linked = analyzed and "旋转碾压" in str(parts)
                        entry.update(
                            quote_type=("finding_linked" if linked else "listing_only") if yes else "none",
                            course_fragment_ids=[f["id"] for f in parts] if yes else [],
                            report_fragment_id=ev["report_fragments"][0]["id"] if yes else "",
                            basis_fragment_ids=(
                                [f["id"] for f in parts if "旋转碾压" in f["text"]]
                                if yes and linked
                                else []
                            ),
                            basis_relation="same_finding" if yes and linked else "none",
                        )
                    docs.append(entry)
            return {"schema_version": versions[kind], "docs": docs}
        raise AssertionError(f"unexpected protocol: {kind}")

    return _DispatchLlmClient(_respond)


async def _run_ct(
    rows: dict[str, Any],
    rule_ids: tuple[str, ...],
    *,
    scope: str = "complete",
    missing: tuple[str, ...] = (),
    running: bool = False,
    **llm_opts: Any,
):
    client = _make_ct_client(**llm_opts)
    results, execution = await _run_five_rules(
        rows_by_source=rows,
        llm_client=client,
        coverage=scope,
        rule_ids=rule_ids,
        unavailable_sources=frozenset(missing),
        discharge_date=None if running else "2026-06-09",
        evaluation_as_of_date="2026-06-05" if running else "2026-06-10",
    )
    safe = project_customer_items(results.values())
    standard = {
        "base_score": 100,
        "items": [
            {"rule_id": rid, "deduction": 1, "group_name": "模拟组", "enabled": True}
            for rid in rule_ids
        ],
    }
    scored = score_result(safe, standard, included_rule_ids=rule_ids)
    return results, scored, client


class _LabSimClient:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kw: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        assert self.payload is not None
        answer = self.payload(prompt) if callable(self.payload) else self.payload
        content = json.dumps(answer, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "content": content,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }


async def _run_lab(
    rule_ids: tuple[str, ...],
    rows: dict[str, Any],
    *,
    answer: Any = None,
    covered: bool = True,
    running: str | None = None,
    hours: int = 72,
):
    base = {"inpat_registration": [{"admission_datetime": START}], **rows}
    if not running:
        base["inpat_registration.discharge_horizon"] = [
            {"discharge_datetime": START + timedelta(hours=hours)}
        ]

    def _read(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        records = base.get(key, ())
        known = covered or key not in (LAB, ITEM, ITEM_SOURCE)
        scope = {
            "status": "available" if records else "empty",
            "coverage": "complete" if known else "partial",
            "publication": "verified",
            "can_judge_clinical_absence": known,
        }
        return SnapshotSourceRows.create(
            source_key=key,
            rows=records,
            limit_rows=5000,
            truncated=False,
            material_scope=scope,
        )

    params = (
        {"evaluation_horizon_policy": "frozen_task_date", "evaluation_as_of_date": running}
        if running
        else {"evaluation_horizon_policy": "authoritative_discharge"}
    )
    with material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=rule_ids,
            institute_id="SYN",
            patient_id="SIM",
            visit_id="WP4A",
            source_schema=None,
            created_at="2026-01-06T12:00:00+08:00",
            row_reader=_read,
            **params,
        )
        client = _LabSimClient(answer)
        wrappers = [{"rule_id": r} for r in rule_ids]
        execution = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=rule_ids,
            decision_rule_ids=rule_ids,
            wrapper_rules=wrappers,
            evidence_payload=None,
            llm_client=client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=rule_ids,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        results = aggregate_luxian_0609_results(
            wrapper_rules=wrappers,
            execution_results=list(execution.results),
            reduced_decisions=reduced,
            customer_display_facts=execution.customer_display_facts,
            audit_context={
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
        )
        visible = [
            project_customer_safe_result_item(item, hmac_key="wp4a-test")
            for item in results
        ]
    return {item["rule_id"]: item for item in results}, {item["rule_id"]: item for item in visible}, client


def _lab_panel(rule: str) -> dict[str, Any]:
    raw = routine_sources(rule, report_hours=60)
    groups = [dict(row) for _, row in raw[ITEM_SOURCE]]
    main = [dict(raw[LAB][0][1])]
    synthetic = (
        [
            "6.5", "60", "30", "7", "2", "1", "3.9", "1.95", "0.455", "0.13", "0.065", "4.55",
            "135", "0.41", "90.1", "29.7", "329", "43", "13", "240", "10", "0.24", "12", "26",
        ]
        if rule == BLOOD
        else ["-", "-", "-", "Normal", "-", "-", "1.018", "-", "-", "6.5"]
    )
    for idx, row in enumerate(groups):
        row["result"] = synthetic[idx]
        row["report_id"] = "REPORT-A"
    return {LAB: main, ITEM: groups, ITEM_SOURCE: groups}


def _culture_rows(text: str | None = None, *, with_item: bool = True) -> dict[str, Any]:
    moment = START + timedelta(hours=24)
    data: dict[str, Any] = {
        ORDER_SOURCE: [
            {
                "order_id": "SIM-O",
                "order_name": "尿细菌培养",
                "prescribed_datetime": START,
                "order_status": "已执行",
            }
        ],
        LAB: [
            {
                "test_id": "SIM-T",
                "order_id": "SIM-O",
                "labtest_subject": "尿细菌培养",
                "specimen": "尿液",
                "sample_datetime": START + timedelta(hours=1),
                "request_datetime": START,
            }
        ],
    }
    if with_item:
        data[LAB][0]["report_datetime"] = moment
        data[ITEM] = [
            {
                "document_id": "SIM-REP",
                "test_id": "SIM-T",
                "item_name": "尿细菌培养",
                "result": "大肠埃希菌阳性，对头孢曲松敏感",
                "abnormal_indicator": "阳性",
                "report_time": moment,
            }
        ]
    if text:
        data["daily_course_record"] = [
            {
                "document_id": "SIM-DOC",
                "record_time": START + timedelta(hours=28),
                "record_content": text,
                "document_status": "已签名",
            }
        ]
    return data


# --- CT/MRI X01–X04, X07–X12 ---


@pytest.mark.asyncio
async def test_x01_confirmed_performed_ct_without_report_checks_order_course_conflict():
    rows_conflict = _ct_case(CONFLICT)
    rows_conflict[R] = ()
    res, scored, _ = await _run_ct(rows_conflict, (R1,), conflicting=True)
    assert (res[R1]["status"], res[R1]["reason_code"]) == ("non_compliant", "requirement_violated")
    assert scored["score"] == 99.0

    rows_same = _ct_case(RECORDED)
    rows_same[R] = ()
    res_ok, scored_ok, _ = await _run_ct(rows_same, (R1,), conflicting=False)
    assert (res_ok[R1]["status"], res_ok[R1]["reason_code"]) == ("compliant", "requirement_satisfied")
    assert scored_ok["score"] == 100.0


@pytest.mark.asyncio
async def test_x02_extra_unlinked_order_not_dropped_when_exam_master_present():
    rows = _ct_case(REASON, PRE)
    rows[ORDER_SOURCE] += (
        {
            "order_id": "O2",
            "order_name": "头颅CT平扫",
            "order_status": "已执行",
            "prescribed_datetime": "2026-06-05 10:00:00",
        },
    )
    res, scored, client = await _run_ct(rows, (R2,), reason=True)
    assert (res[R2]["status"], res[R2]["reason_code"]) == ("non_compliant", "requirement_violated")
    assert res[R2]["customer_display_facts"]["event_count"] == 2
    assert any("头颅CT平扫" in c["prompt"] for c in client.calls)
    assert scored["score"] == 99.0


@pytest.mark.asyncio
async def test_x03_unlinked_exam_master_anchors_on_order_prescribed_time_not_exam_time():
    rows = _ct_case(REASON, "2026-06-04 11:00:00")
    rows[R][0].pop("order_id")
    rows[M][0].pop("order_id")
    res, scored, _ = await _run_ct(rows, (R2,), reason=True)
    assert (res[R2]["status"], res[R2]["reason_code"]) == ("non_compliant", "requirement_violated")
    assert res[R2]["customer_display_facts"]["order_time"] == TIME
    assert scored["score"] == 99.0


@pytest.mark.asyncio
async def test_x04_long_course_tail_reason_not_truncated_at_6000_chars():
    body = "".join(
        f"合成复查第{i}项，患者一般情况平稳，体温正常，未见特殊变化，继续观察。" for i in range(185)
    )
    assert len(body) > 6000
    res, scored, client = await _run_ct(_ct_case(body + REASON, PRE), (R2,), reason=True)
    assert (res[R2]["status"], res[R2]["reason_code"]) == ("compliant", "requirement_satisfied")
    assert any(_protocol(c["prompt"]) == "reason_02" and REASON in c["prompt"] for c in client.calls)
    assert scored["score"] == 100.0


@pytest.mark.asyncio
async def test_x07_b3_ct_missing_formal_report_requires_all_four_conditions():
    # 4 条件均满足：已执行（exam_master）、唯一、已到期、来源覆盖完整 -> S02 报告完整性缺陷并标注归档/出具属性
    rows_missing = _ct_case()
    rows_missing[R] = ()
    res_nc, scored_nc, _ = await _run_ct(rows_missing, (R3,), scope="complete")
    assert (res_nc[R3]["status"], res_nc[R3]["reason_code"]) == ("non_compliant", "requirement_violated")
    assert (
        res_nc[R3]["customer_display_facts"]["report_missing_attribution"]
        == "report_issuance_or_archiving_gap"
    )
    assert scored_nc["score"] == 99.0

    # 覆盖未知 -> 保持 S04 保护
    res_unk, scored_unk, _ = await _run_ct(rows_missing, (R3,), scope="unknown")
    assert (res_unk[R3]["status"], res_unk[R3]["reason_code"]) == ("data_gap", "target_report_missing")
    assert scored_unk["score"] == 100.0

    # 无检查主表（仅医嘱）-> 保持 S04 执行未确认保护
    rows_order_only = _ct_case()
    rows_order_only[R] = ()
    rows_order_only[M] = ()
    res_ord, scored_ord, _ = await _run_ct(rows_order_only, (R3,), scope="complete")
    assert (res_ord[R3]["status"], res_ord[R3]["reason_code"]) == ("data_gap", "required_field_missing")
    assert scored_ord["score"] == 100.0

    # 报告完整 -> S01
    res_ok, scored_ok, _ = await _run_ct(_ct_case(), (R3,), scope="complete")
    assert (res_ok[R3]["status"], res_ok[R3]["reason_code"]) == ("compliant", "requirement_satisfied")
    assert scored_ok["score"] == 100.0


@pytest.mark.asyncio
async def test_x08_distinct_unbound_ct_report_does_not_block_independent_mri_event():
    unbound_ct = {
        "document_id": "R2",
        "exam_name": "头颅CT平扫",
        "modality": "CT",
        "report_time": "2026-06-06 14:00:00",
        "exam_impression": "左侧额叶脑出血。",
    }
    rows_silent = _ct_case(SILENT)
    rows_silent[R] += (dict(unbound_ct),)
    res_s, scored_s, _ = await _run_ct(rows_silent, (R4, R5), recorded=False)
    assert (res_s[R4]["status"], res_s[R4]["reason_code"]) == ("non_compliant", "requirement_violated")
    assert res_s[R4]["customer_display_facts"]["event_key"] == "exam:X1"
    assert res_s[R5]["status"] == "data_gap"
    assert scored_s["score"] == 99.0

    rows_result = _ct_case(RECORDED)
    rows_result[R] += (dict(unbound_ct),)
    res_r, scored_r, _ = await _run_ct(rows_result, (R4, R5), recorded=True)
    assert res_r[R4]["status"] == "data_gap"
    assert (res_r[R5]["status"], res_r[R5]["reason_code"]) == ("non_compliant", "requirement_violated")
    assert res_r[R5]["customer_display_facts"]["event_key"] == "exam:X1"
    assert scored_r["score"] == 99.0


@pytest.mark.asyncio
async def test_x09_verbatim_match_blocks_history_and_negation_while_keeping_valid_restatement():
    res_hist, _, _ = await _run_ct(
        _ct_case("既往院外左膝MRI提示" + LONG + "。本次左膝MRI报告尚未查看。", finding=LONG),
        (R4,),
        recorded=False,
    )
    assert (res_hist[R4]["status"], res_hist[R4]["reason_code"]) == (
        "non_compliant",
        "requirement_violated",
    )

    res_neg, _, _ = await _run_ct(
        _ct_case("今日左膝MRI未见" + LONG + "。", finding=LONG),
        (R4,),
        recorded=False,
    )
    assert (res_neg[R4]["status"], res_neg[R4]["reason_code"]) == (
        "non_compliant",
        "requirement_violated",
    )

    res_ok, _, _ = await _run_ct(
        _ct_case("今日左膝MRI提示" + LONG + "。", finding=LONG),
        (R4,),
        recorded=True,
    )
    assert (res_ok[R4]["status"], res_ok[R4]["reason_code"]) == (
        "compliant",
        "requirement_satisfied",
    )


@pytest.mark.asyncio
async def test_x10_in_window_listing_only_cannot_satisfy_late_analysis():
    rows = _ct_case(RECORDED)
    rows[D] += (_course("2026-06-05 20:00:00", RECORDED + ANALYSIS, "D2"),)
    res, scored, _ = await _run_ct(rows, (R4, R5), recorded=True, analyzed=True)
    assert (res[R4]["status"], res[R4]["reason_code"]) == ("compliant", "requirement_satisfied")
    assert (res[R5]["status"], res[R5]["reason_code"]) == ("non_compliant", "requirement_violated")
    assert scored["score"] == 99.0


@pytest.mark.asyncio
async def test_x11_multi_event_dedup_event_keys_preserve_independent_analysis_defect():
    rows = _ct_case(RECORDED)
    rows[R] += (
        {
            "document_id": "R2",
            "exam_id": "X2",
            "exam_name": "头颅CT平扫",
            "modality": "CT",
            "report_time": "2026-06-02 14:00:00",
            "exam_impression": "左侧额叶脑出血。",
        },
    )
    res, scored, _ = await _run_ct(rows, (R4, R5), recorded=True, recorded_position=2)
    assert res[R4]["customer_display_facts"]["event_key"] == "exam:X2"
    assert res[R4]["customer_display_facts"]["dedup_event_keys"] == ["exam:X2"]
    assert res[R5]["customer_display_facts"]["event_key"] == "exam:X1"
    assert set(res[R5]["customer_display_facts"]["dedup_event_keys"]) == {"exam:X1", "exam:X2"}
    assert scored["score"] == 98.0
    assert {d["rule_id"] for d in scored["deductions"]} == {R4, R5}


@pytest.mark.asyncio
async def test_x12_running_immature_24h_preserves_evaluation_window_not_mature():
    rows = _ct_case()
    rows.pop("inpat_registration.discharge_horizon")
    rows["inpat_registration"][0].pop("discharge_datetime")
    res, _, _ = await _run_ct(rows, (R4, R5), running=True)
    assert res[R4]["reason_code"] == "evaluation_window_not_mature"
    assert res[R5]["reason_code"] == "evaluation_window_not_mature"


# --- Lab / Culture L01, L02, L04, L07, L08, L11 ---


@pytest.mark.asyncio
async def test_l01_partial_lab_coverage_with_unrelated_lab_stays_s04_protected():
    unrelated = {
        LAB: [{"test_id": "BIO", "labtest_subject": "肝功能"}],
        ITEM: [
            {
                "test_id": "BIO",
                "document_id": "BIO-1",
                "item_code": "BIO",
                "item_name": "总胆红素",
                "result": "10",
                "report_time": START + timedelta(hours=60),
            }
        ],
    }
    unrelated[ITEM_SOURCE] = unrelated[ITEM]
    res_partial, _, _ = await _run_lab((BLOOD, URINE), unrelated, covered=False)
    for rid in (BLOOD, URINE):
        assert (res_partial[rid]["status"], res_partial[rid]["reason_code"]) == (
            "data_gap",
            "source_readiness_unproven",
        )

    res_verified, _, _ = await _run_lab((BLOOD, URINE), unrelated, covered=True)
    for rid in (BLOOD, URINE):
        assert (res_verified[rid]["status"], res_verified[rid]["reason_code"]) == (
            "non_compliant",
            "required_document_missing",
        )


@pytest.mark.asyncio
async def test_l02_blood_pressure_text_not_misread_as_blood_culture_specimen():
    both = (CULTURE_RECORD, CULTURE_ANALYSIS)
    text = (
        "本次细菌培养大肠埃希菌阳性，对头孢曲松敏感，结合临床认为存在感染，"
        "依据药敏调整抗感染用药。血压平稳。"
    )
    res, _, _ = await _run_lab(both, _culture_rows(text), answer=_fact_response(both))
    assert (res[CULTURE_RECORD]["status"], res[CULTURE_RECORD]["reason_code"]) == (
        "compliant",
        "requirement_satisfied",
    )
    assert (res[CULTURE_ANALYSIS]["status"], res[CULTURE_ANALYSIS]["reason_code"]) == (
        "compliant",
        "requirement_satisfied",
    )


@pytest.mark.asyncio
async def test_l04_other_panel_wbc_alias_does_not_turn_missing_routine_into_partial_gap():
    urine_panel = _lab_panel(URINE)
    res_blood, _, _ = await _run_lab((BLOOD,), urine_panel, covered=True)
    assert (res_blood[BLOOD]["status"], res_blood[BLOOD]["reason_code"]) == (
        "non_compliant",
        "required_document_missing",
    )

    blood_with_wbc = _lab_panel(BLOOD)
    blood_with_wbc[ITEM][0]["item_abbreviation"] = "WBC"
    res_urine, _, _ = await _run_lab((URINE,), blood_with_wbc, covered=True)
    assert (res_urine[URINE]["status"], res_urine[URINE]["reason_code"]) == (
        "non_compliant",
        "required_document_missing",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", [BLOOD, URINE])
async def test_l07_multiline_outpatient_transcription_preserves_date_and_source_in_prompt(rule):
    target = (
        "血常规白细胞5.2、血红蛋白130。"
        if rule == BLOOD
        else "尿常规尿糖阴性、尿蛋白阴性。"
    )
    text = "2025-12-27门诊化验结果：\n" + target

    def _answer(prompt: str) -> dict[str, Any]:
        assert "2025-12-27" in prompt and "门诊化验结果" in prompt
        return {
            "status": "found",
            "doc_id": "D1",
            "transcription_kind": "outpatient",
            "report_date": "2025-12-27",
            "evidence_quote": target,
            "matched_item_count": 2,
        }

    res, _, client = await _run_lab(
        (rule,),
        {
            "admission_record": [
                {
                    "document_id": "ADM-1",
                    "record_time": START + timedelta(hours=1),
                    "record_content": text,
                    "document_status": "已签名",
                }
            ]
        },
        answer=_answer,
    )
    assert len(client.prompts) == 1
    assert (res[rule]["status"], res[rule]["reason_code"]) == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_l08_running_culture_report_not_yet_and_pending_24h_preserve_not_mature():
    res_rep, _, _ = await _run_lab(
        (CULTURE_REPORT,),
        _culture_rows(with_item=False),
        running="2026-01-01",
    )
    assert res_rep[CULTURE_REPORT]["reason_code"] == "evaluation_window_not_mature"

    both = (CULTURE_RECORD, CULTURE_ANALYSIS)
    res_24h, _, _ = await _run_lab(
        both,
        _culture_rows("今日一般情况稳定，嘱继续监测体温。"),
        answer=_fact_response(both, semantic_state="absent"),
        running="2026-01-02",
    )
    assert res_24h[CULTURE_RECORD]["reason_code"] == "evaluation_window_not_mature"
    assert res_24h[CULTURE_ANALYSIS]["reason_code"] == "evaluation_window_not_mature"


@pytest.mark.asyncio
async def test_l11_b3_culture_missing_report_at_discharge_confirmed_vs_unproven():
    res_nc, _, _ = await _run_lab(
        (CULTURE_REPORT,),
        _culture_rows(with_item=False),
        covered=True,
    )
    assert (res_nc[CULTURE_REPORT]["status"], res_nc[CULTURE_REPORT]["reason_code"]) == (
        "non_compliant",
        "requirement_violated",
    )
    assert (
        res_nc[CULTURE_REPORT]["customer_display_facts"]["report_missing_attribution"]
        == "report_issuance_or_archiving_gap"
    )

    res_gap, _, _ = await _run_lab(
        (CULTURE_REPORT,),
        _culture_rows(with_item=False),
        covered=False,
    )
    assert (res_gap[CULTURE_REPORT]["status"], res_gap[CULTURE_REPORT]["reason_code"]) == (
        "data_gap",
        "target_report_missing",
    )


@pytest.mark.asyncio
async def test_r2_b3_culture_unlinked_report_never_marks_missing_or_contradicts():
    """R2 保护 1：报告明明存在但 test_id 为空（正式或待出）时，严禁判缺失扣分或同时输出矛盾事件。"""
    # 正式报告缺 test_id
    data_formal = _culture_rows(with_item=True)
    data_formal[ITEM][0]["test_id"] = ""
    res_formal, vis_formal, _ = await _run_lab((CULTURE_REPORT,), data_formal, covered=True, hours=72)
    item = res_formal[CULTURE_REPORT]
    facts = item["customer_display_facts"]
    assert (item["status"], item["reason_code"]) == ("data_gap", "association_failed")
    assert vis_formal[CULTURE_REPORT]["business_status_code"] == "S04"
    assert facts["review_scope_complete"] is False
    assert all(ev["issue_kind"] == "association_unresolved" for ev in facts["event_results"])
    assert not any(ev["event_status"] == "non_compliant" for ev in facts["event_results"])

    # 待出培养报告缺 test_id 同样不得判报告缺失
    data_pending = _culture_rows(with_item=True)
    data_pending[ITEM][0]["test_id"] = ""
    data_pending[ITEM][0]["labtest_result_status"] = "培养中"
    data_pending[ITEM][0]["result"] = "培养中"
    res_pending, vis_pending, _ = await _run_lab((CULTURE_REPORT,), data_pending, covered=True, hours=72)
    assert (res_pending[CULTURE_REPORT]["status"], res_pending[CULTURE_REPORT]["reason_code"]) == (
        "data_gap",
        "association_failed",
    )
    assert vis_pending[CULTURE_REPORT]["business_status_code"] == "S04"

    # 正常关联正例保持合规
    res_ok, vis_ok, _ = await _run_lab((CULTURE_REPORT,), _culture_rows(with_item=True), covered=True, hours=72)
    assert (res_ok[CULTURE_REPORT]["status"], res_ok[CULTURE_REPORT]["reason_code"]) == (
        "compliant",
        "requirement_satisfied",
    )
    assert vis_ok[CULTURE_REPORT]["business_status_code"] == "S01"


@pytest.mark.asyncio
async def test_r2_b3_culture_discharge_maturity_requires_sample_time_and_rejects_immature_or_conflict():
    """R2 保护 2：不得仅凭出院推定培养报告到期；临出院采样投 S06、采样晚于出院或无采样时间均不得扣分。"""
    # 出院前 1 小时采集（距出院 < 48h）-> 未到期 S06，不扣分
    data_1h = _culture_rows(with_item=False)
    data_1h[LAB][0]["sample_datetime"] = START + timedelta(hours=71)
    res_1h, vis_1h, _ = await _run_lab((CULTURE_REPORT,), data_1h, covered=True, hours=72)
    assert (res_1h[CULTURE_REPORT]["status"], res_1h[CULTURE_REPORT]["reason_code"]) == (
        "not_applicable",
        "evaluation_window_not_mature",
    )
    assert vis_1h[CULTURE_REPORT]["business_status_code"] == "S06"

    # 采样时间晚于出院时间 -> 时间冲突 data_gap / S04，不扣分
    data_after = _culture_rows(with_item=False)
    data_after[LAB][0]["sample_datetime"] = START + timedelta(hours=90)
    res_after, vis_after, _ = await _run_lab((CULTURE_REPORT,), data_after, covered=True, hours=72)
    assert (res_after[CULTURE_REPORT]["status"], res_after[CULTURE_REPORT]["reason_code"]) == (
        "data_gap",
        "authoritative_time_conflict",
    )
    assert vis_after[CULTURE_REPORT]["business_status_code"] == "S04"

    # 缺失可靠采样/检验时间 -> 无法证实到期 data_gap / S04，不扣分
    data_notime = _culture_rows(with_item=False)
    data_notime[LAB][0].pop("sample_datetime", None)
    res_notime, vis_notime, _ = await _run_lab((CULTURE_REPORT,), data_notime, covered=True, hours=72)
    assert (res_notime[CULTURE_REPORT]["status"], res_notime[CULTURE_REPORT]["reason_code"]) == (
        "data_gap",
        "target_report_missing",
    )
    assert vis_notime[CULTURE_REPORT]["business_status_code"] == "S04"

    # 采样距出院 71h (>= 48h) 且完整覆盖无报告 -> 正对照仍正确判 S02
    res_ctrl, vis_ctrl, _ = await _run_lab((CULTURE_REPORT,), _culture_rows(with_item=False), covered=True, hours=72)
    assert (res_ctrl[CULTURE_REPORT]["status"], res_ctrl[CULTURE_REPORT]["reason_code"]) == (
        "non_compliant",
        "requirement_violated",
    )
    assert vis_ctrl[CULTURE_REPORT]["business_status_code"] == "S02"

"""用真实检查检验入口、保存信封和合成材料校验事件归属。"""

import pytest

from app.services.material_review import material_review

from test_qc_poc_material_to_verdict import CT, GAP, OK, ORDER, at, exercise, imaging_rows

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("protocol", [False, True])
async def test_composite_exam_key_does_not_hide_mri_order(protocol):
    rows = imaging_rows()
    for source in ("exam_master", "exam_item_report"):
        rows[source][0]["exam_id"] = "O1^O2"
    rows[ORDER].append(dict(order_id="O2", order_name="腰椎MRI", order_status="已完成"))
    result = (await exercise((CT,), rows, protocol=protocol))[CT]
    assert result["status"] == GAP
    events = result["customer_display_facts"]["event_results"]
    assert any(e.get("report_result") and e.get("event_name") == "胸部CT" for e in events)
    assert any(e.get("event_name") == "腰椎MRI" and not e.get("report_result") for e in events)


@pytest.mark.parametrize("number", ["R2", ""])
async def test_independent_reports_sharing_exam_id_do_not_mix_findings(number):
    rows = imaging_rows()
    reports = rows["exam_item_report"]
    reports.append(dict(reports[0], exam_name="头颅CT", exam_no=number, document_id="R2", exam_conclusion="头颅异常"))
    result = (await exercise((CT,), rows))[CT]
    assert result["status"] == GAP
    events = result["customer_display_facts"]["event_results"]
    assert len(events) == 2
    assert all(e["issue_kind"] == "association_unresolved" for e in events)
    assert {e["event_name"]: e["report_result"].rstrip("。") for e in events} == {
        "胸部CT": "右肺上叶结节", "头颅CT": "头颅异常",
    }


async def test_pct_and_film_are_not_imaging_orders():
    rows = imaging_rows()
    rows[ORDER].extend(dict(order_id=k, order_name=name, order_status="执行")
                       for k, name in (("P", "降钙素原（PCT）测定"), ("F", "CT胶片/介入胶片")))
    result = (await exercise((CT,), rows))[CT]
    assert result["status"] == OK
    assert len(result["customer_display_facts"]["event_results"]) == 1


@pytest.mark.parametrize("name", ["头颈CTA", "颅脑MR平扫", "头颈MRA", "(含胶片)MRI弥散加权成像(DWI)"])
async def test_imaging_alias_keeps_order_without_report(name):
    rows = {ORDER: [dict(order_id="O1", order_name=name, order_status="执行")]}
    result = (await exercise((CT,), rows))[CT]
    assert result["status"] == GAP
    events = result["customer_display_facts"]["event_results"]
    assert [(e["event_name"], e["issue_kind"]) for e in events] == [(name, "execution_unconfirmed")]


async def test_conflicting_master_site_cannot_be_confirmed_by_modality_only():
    rows = imaging_rows()
    rows["exam_item_report"][0].update(exam_name="头颅CT", exam_conclusion="头颅异常")
    result = (await exercise((CT,), rows))[CT]
    assert (result["status"], result["reason_code"]) == (GAP, "association_failed")


async def test_report_summary_redacts_identity_before_rendering():
    rows = imaging_rows()
    rows["exam_item_report"][0]["exam_conclusion"] = "患者姓名：张测试，手机：13800138000，右肺结节。"
    result = (await exercise((CT,), rows))[CT]
    for text in (str(result["customer_display_facts"]), result["findings"]):
        assert "张测试" not in text and "13800138000" not in text
        assert "右肺结节" in text


@pytest.mark.parametrize("status", ["已撤回", "草稿", "未发布", "待报"])
async def test_nonfinal_exam_result_cannot_be_overridden_by_published_document(status):
    rows = imaging_rows()
    rows["exam_item_report"][0]["exam_result_status"] = status
    result = (await exercise((CT,), rows))[CT]
    assert result["status"] == GAP
    assert "report_present" not in str(result["customer_display_facts"])


async def test_course_event_is_evaluated_once_before_display(monkeypatch):
    from app.services.luxian_0609 import native_exam_lab_execution as executor
    from test_luxian_0609_exam_lab_event_order_contract import _display
    original = executor._single_text_fact_outcome
    calls = []

    def count(**kwargs):
        calls.append(kwargs["fact"].event_position)
        return original(**kwargs)

    monkeypatch.setattr(executor, "_single_text_fact_outcome", count)
    with material_review():
        shown = _display(positions=(2, 1))
    assert calls == [1, 2]
    assert [e["event_position"] for e in shown["event_results"]] == calls


async def test_seen_culture_report_survives_unknown_scope():
    from test_lx0609_handbook_truncation_reason_code import _culture_rows, _run_rule_end_to_end
    with material_review():
        _, result = await _run_rule_end_to_end(
            "LX0609-06-03-02", rows_by_source=_culture_rows(1), can_judge=False,
        )
    assert result["status"] == OK, result["reason_code"]
    assert result["customer_display_facts"]["event_count"] == 1


@pytest.mark.parametrize("rule", ["LX0609-06-03-05", "LX0609-06-03-06"])
async def test_routine_lab_direct_panel_and_no_panel(rule):
    from test_luxian_0609_routine_lab_presence import START, final_result, timedelta
    from test_luxian_0609_death_record_timeliness import saved_roundtrip

    with material_review():
        present = await final_result(rule)
        missing = await final_result(rule, data={
            "inpat_registration": [{"admission_datetime": START}],
            "inpat_registration.discharge_horizon": [{"discharge_datetime": START + timedelta(hours=72)}],
        })
    assert saved_roundtrip(present)["status"] == OK
    assert saved_roundtrip(missing)["status"] == GAP
    assert missing["reason_code"] == "source_empty"


@pytest.mark.parametrize("code", ["01-02", "01-04", "01-05", "03-03", "03-04"])
@pytest.mark.parametrize("kind", ["senior", "late", "no_course", "empty"])
async def test_course_evidence_is_reviewed_per_event_without_assuming_absence(code, kind):
    from test_luxian_0609_native_exam_lab_execution import _Client, _fact_response
    from test_lx0609_handbook_truncation_reason_code import _culture_rows

    rule = "LX0609-06-" + code
    if code.startswith("03"):
        rows = _culture_rows(1)
        rows["labtest_master"][0].update(specimen_collection_datetime=at(9), report_time=at(10))
        rows["labtest_item_report"][0].update(report_time=at(10), result="血培养阳性：检出大肠埃希菌。")
        body = "血培养阳性：检出大肠埃希菌。考虑感染，抗生素治疗。"
    else:
        rows = imaging_rows()
        rows.pop("daily_course_record")
        rows["exam_item_report"][0]["exam_conclusion"] = "右肺上叶见不规则形结节伴周围毛刺征"
        body = "胸部CT提示右肺上叶见不规则形结节伴周围毛刺征，考虑肿瘤，建议进一步检查。"
        if code == "01-02":
            rows[ORDER][0].update(prescribed_datetime=at(8))
            body = "因咳嗽拟行胸部CT检查，排查肺炎。"
    if kind == "empty":
        rows.clear()
    elif kind != "no_course":
        stamp = at(21, 3) if kind == "late" else at(7 if code == "01-02" else 13)
        rows["senior_course_record"] = [dict(document_id="S1", record_time=stamp, record_content=body)]
    replies = [_fact_response((rule,))] * 4
    if code == "01-05":
        replies.insert(0, {
            "schema_version": "lx0609-exam-finding-relevance-v1",
            "events": [{"event_position": 1, "relevance": "related_abnormal"}],
        })
    for protocol in (False, True):
        saved = (await exercise((rule,), rows, _Client(replies), protocol=protocol))[rule]
        if kind == "senior":
            assert (saved["status"], saved["reason_code"]) == (OK, "requirement_satisfied")
        else:
            assert saved["status"] == GAP
            assert saved["reason_code"] == ("candidate_scope_incomplete" if kind == "late" else "source_empty")


@pytest.mark.parametrize("code", ["01-03", "01-04", "01-05", "03-02", "03-03", "03-04"])
async def test_draft_is_not_a_formal_report_in_any_report_consumer(code):
    from test_lx0609_handbook_truncation_reason_code import _culture_rows
    rule = "LX0609-06-" + code
    if code.startswith("03"):
        rows = _culture_rows(1)
        rows["labtest_master"][0].update(specimen_collection_datetime=at(9))
        rows["labtest_item_report"][0].update(report_time=at(10), report_status="草稿")
    else:
        rows = imaging_rows()
        rows["exam_item_report"][0]["report_status"] = "草稿"
    result = (await exercise((rule,), rows))[rule]
    assert result["status"] == GAP
    assert "report_present" not in str(result.get("customer_display_facts"))


@pytest.mark.parametrize("code", ["01-02", "01-04", "01-05"])
@pytest.mark.parametrize("variant", ["time", "site", "key"])
async def test_exam_course_rules_do_not_recombine_split_report_identities(code, variant):
    rows = imaging_rows()
    rule = "LX0609-06-" + code
    report = rows["exam_item_report"][0]
    if variant == "time":
        rows["exam_master"][0].update(exam_time=at(11))
    elif variant == "site":
        report.update(exam_name="头颅CT")
    else:
        rows["exam_item_report"].append(dict(report, exam_no="R2", document_id="R2"))
    result = (await exercise((rule,), rows))[rule]
    assert (result["status"], result["reason_code"]) == (GAP, "association_failed")


@pytest.mark.parametrize("with_master", [True, False])
async def test_ultrasound_remains_non_target_even_when_business_keys_collide(with_master):
    rows = imaging_rows()
    if not with_master:
        rows["exam_master"].clear()
    rows["exam_item_report"][0].update(
        exam_name="肌骨彩超", modality="US", order_id="O1", exam_conclusion="超声所见。",
    )
    result = (await exercise((CT,), rows))[CT]
    assert result["status"] == GAP
    facts = result["customer_display_facts"]
    assert facts["non_target_reports"][0]["exam_name"] == "肌骨彩超"
    assert facts["event_results"][0]["event_name"] == "胸部CT"
    assert "超声所见" not in str(facts["event_results"])


async def test_duplicate_item_id_with_conflicting_versions_keeps_results_separate():
    rows = imaging_rows()
    reports = rows["exam_item_report"]
    reports.append(dict(reports[0], exam_conclusion="另一版本所见。"))
    result = (await exercise((CT,), rows))[CT]
    assert (result["status"], result["reason_code"]) == (GAP, "association_failed")
    events = result["customer_display_facts"]["event_results"]
    assert {e["report_result"] for e in events} == {"右肺上叶结节。", "另一版本所见。"}


@pytest.mark.parametrize("order", ["腰椎CT", "腰椎MRI", "CT腰椎平扫"])
async def test_conflicting_order_does_not_disappear_into_a_different_report(order):
    rows = imaging_rows()
    rows[ORDER][0].update(order_name=order)
    result = (await exercise((CT,), rows))[CT]
    assert (result["status"], result["reason_code"]) == (GAP, "association_failed")
    events = result["customer_display_facts"]["event_results"]
    assert {e["event_name"] for e in events} == {"胸部CT", order}


@pytest.mark.parametrize("modality", ["CT", "MRI"])
@pytest.mark.parametrize("site", ["胸部", "腰椎"])
async def test_imaging_site_after_modality_keeps_the_order_when_link_conflicts(modality, site):
    rows = imaging_rows()
    order = f"{modality}{site}平扫"
    rows[ORDER][0]["order_name"] = order
    for source in ("exam_master", "exam_item_report"):
        rows[source][0].update(exam_name=f"胸部{modality}", modality=modality)
    result = (await exercise((CT,), rows))[CT]
    if site == "胸部":
        assert result["status"] == OK
    else:
        assert (result["status"], result["reason_code"]) == (GAP, "association_failed")
        events = result["customer_display_facts"]["event_results"]
        assert {e["event_name"] for e in events} == {f"胸部{modality}", order}


@pytest.mark.parametrize("sibling", ["unknown", "none"])
async def test_doctor_reads_only_references_bound_to_the_confirmed_order(sibling):
    from copy import deepcopy
    import json

    from app.services.qc_workspace.result_role_projection import project_saved_result
    from test_qc_poc_material_to_verdict import COURSE

    rows = imaging_rows()
    rows["daily_course_record"][0]["record_content"] = "O1医嘱为胸部CT，实际检查为左膝CT。"
    events = [dict(event_position=1, order_position=1,
                   record_state="contradictory_description", clause_ids=["C1"])]
    if sibling == "unknown":
        # 同时出具的两份不同报告，不能凭时间把另一份报告归为证据。
        rows[ORDER].append(dict(rows[ORDER][0], order_id="O2", order_name="腰椎MRI"))
        for key in ("exam_master", "exam_item_report"):
            rows[key].append(dict(rows[key][0], exam_id="E2", order_id="O2", exam_name="腰椎MRI",
                                  modality="MRI", document_id="R2", exam_conclusion="腰椎间盘突出。"))
        events.append(dict(event_position=2, order_position=1, record_state="unknown", clause_ids=[]))

    class Client:
        async def generate(self, *args, **kwargs):
            return {
                "content": json.dumps(dict(schema_version="ct-order-course-facts-v3", events=events,
                                           unmatched_current_clause_ids=[])),
                "usage": dict(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            }

    saved = (await exercise((COURSE,), rows, Client()))[COURSE]
    expected = deepcopy(saved)
    doctor = project_saved_result({"items": [saved]}, restricted=True)["items"][0]
    admin = project_saved_result({"items": [saved]}, restricted=False)["items"][0]
    assert admin == saved == expected
    assert doctor["status"] == "non_compliant"
    assert doctor["findings"] == "CT/MRI医嘱与同一检查的病程描述存在明确矛盾"
    if sibling == "none":
        assert doctor == admin
        return
    assert "semantic_fact_unknown" in str(admin) and "腰椎间盘突出" in str(admin)
    assert "semantic_fact_unknown" not in str(doctor) and "腰椎间盘突出" not in str(doctor)
    facts = doctor["customer_display_facts"]
    assert len(facts["event_results"]) == len(facts["order_results"]) == facts["event_count"] == 1
    assert {e["source_document_id"] for e in doctor["customer_evidence"]} == {"O1", "DAILY"}
    order = facts["order_results"][0]
    assert set(order["order_reference_positions"] + [c["reference_position"] for c in order["course_locations"]]) == {
        pos for e in doctor["customer_evidence"] for pos in e["decision_reference_positions"]
    }
    assert project_saved_result({"items": [doctor]}, restricted=True)["items"] == [doctor]


async def test_doctor_filters_pending_sibling_order_and_shared_excerpt_without_renumbering():
    from app.services.qc_workspace.result_role_projection import project_saved_result

    facts = {
        "verification_kind": "ct_order_course_review", "event_count": 1,
        "event_results": [{"event_position": 1, "event_status": "non_compliant", "issue_kind": "order_course_conflict"}],
        "order_results": [
            {"event_position": 1, "order_position": 1, "status": "data_gap", "order_reference_positions": [1],
             "course_locations": [{"reference_position": 3}]},
            {"event_position": 1, "order_position": 2, "status": "non_compliant", "order_reference_positions": [2],
             "course_locations": [{"reference_position": 3}]},
        ],
    }
    row = {
        "rule_id": "LX0609-06-01-01", "status": "non_compliant", "customer_display_facts": facts,
        "customer_evidence": [
            {"decision_reference_positions": [1]}, {"decision_reference_positions": [2]},
            {"decision_reference_positions": [3], "evidence_excerpt": "混合证据"},
            {"source_ref": "无明确去向"},
        ],
    }
    doctor = project_saved_result({"items": [row]}, restricted=True)["items"][0]
    assert doctor["customer_display_facts"]["order_results"] == facts["order_results"][1:]
    assert doctor["customer_evidence"] == [{"decision_reference_positions": [2]}]
    assert len(row["customer_evidence"]) == 4


@pytest.mark.parametrize("source", ["daily_course_record", "exam_item_report"])
@pytest.mark.parametrize("invalid", [
    {"document_status": "已撤回"},
    {"document_title": "记录（已撤回）"},
    {"document_status": "暂存"},
    {"content_truncated": True},
])
async def test_withdrawn_or_unfinished_imaging_material_never_reaches_semantic_judge(source, invalid):
    from test_qc_poc_material_to_verdict import COURSE, SemanticDouble

    rows = imaging_rows()
    rows[source][0].update(invalid)
    model = SemanticDouble("D09")
    result = await exercise((CT, COURSE), rows, model)
    assert result[CT]["status"] == (GAP if source == "exam_item_report" else OK)
    assert result[COURSE]["status"] == GAP
    assert not model.prompts


async def test_withdrawn_course_skipped_without_dropping_supported_observation():
    from test_qc_poc_material_to_verdict import COURSE, SemanticDouble

    rows = imaging_rows()
    rows["daily_course_record"].insert(0, dict(document_id="VOID", document_title="病程（撤回）",
        record_time=at(12), record_content="本次左膝CT，废弃旧文书。"))
    model = SemanticDouble("D09")
    result = await exercise((CT, COURSE), rows, model)
    assert result[CT]["status"] == result[COURSE]["status"] == OK
    assert len(model.prompts) == 1 and "废弃旧文书" not in model.prompts[0]
    assert "VOID" not in str(result[COURSE])

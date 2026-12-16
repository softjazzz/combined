"""离线合成查房病例，禁止外连。"""
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect

from app.services import ward_round_briefing as ward
from app.services.ward_round_briefing import sources
from app.services.ward_round_briefing.focus import focus_from_context
from app.services.ward_round_briefing.ranker import filter_clinical_orders, rank_local_focus
from app.services.ward_round_briefing.render import render_entry, render_fact

CASE = ("ORG-A", "P-case", "V-case")
NOW = datetime(2026, 4, 3, 8)


def record(day, text, **extra):
    time = f"2026-04-0{day}T07:00:00"
    return {"document_id": f"doc-{day}", "record_content": text, "record_datetime": time,
            "submit_datetime": time, "document_title": "主治医师查房记录", **extra}


def lab(day, value, **extra):
    return {"document_id": f"lab-{day}", "item_name": "血红蛋白", "item_code": "HB", "unit": "g/L",
            "report_time": f"2026-04-0{day}T06:00:00", "result": value, "specimen": "全血",
            "update_time": f"2026-04-0{day}T06:01:00", **extra}


@pytest.fixture
def rows(monkeypatch):
    data = {
        "inpat_registration": [{"admission_datetime": "2026-04-01T02:30:00", "name": "合成甲号"}],
        "senior_course_record": [record(2, "明日复查血红蛋白。观察活动情况。")],
        "daily_course_record": [],
        "labtest_item_report": [lab(2, "112"), lab(3, "98")],
        "nursing_record": [record(3, "合成甲号夜间有气促", document_title="护理记录")],
    }
    monkeypatch.setattr(ward, "load_rows", lambda case: (data, []))
    return data


def brief(window="round", target=""):
    return ward.build_brief(CASE, window, target, now=NOW), []


def brief_ctx(window="round", target=""):
    return ward.build_brief_context(CASE, window, target, now=NOW)


def ranked_rendered(window="round", target="", *, now=None):
    ctx = ward.build_brief_context(CASE, window, target, now=now or NOW)
    ranking = rank_local_focus(ctx.facts, ctx.tasks)
    return [render_entry(e) for e in ranking.all_eligible]


def test_window_and_plan_evidence(rows):
    data, _ = brief()
    assert data["start"] == "2026-04-02T07:00:00"
    assert data["day"] == 3
    assert len(data["reminders"]) == 1 and "72 小时" in data["reminders"][0]
    assert "关联待核实" in data["tasks"][0]["state"]
    assert len(data["tasks"][1]["sources"]) == 1
    lab_fact = data["facts"][1]
    assert lab_fact["delta"] == "-14"
    assert lab_fact["sources"][1]["document_id"] == "lab-2"
    fixed, _ = brief("24")
    assert fixed["start"] == "2026-04-02T08:00:00"
    assert fixed["tasks"] == data["tasks"]
    assert fixed["version"] != data["version"]


@pytest.mark.parametrize("field,value", [("unit", "g/dL"), ("specimen", "血清"), ("result", "<80")])
def test_not_comparable(rows, field, value):
    rows["labtest_item_report"][0][field] = value
    assert "delta" not in brief()[0]["facts"][1]


def test_replay_excludes_target_late_signature_updated_version_and_future(rows):
    rows["senior_course_record"].append(record(3, "目标答案"))
    rows["daily_course_record"] = [record(2, "补录", submit_datetime="2026-04-03T09:00:00",
                                          document_title="日常病程记录")]
    rows["labtest_item_report"].extend([
        lab(3, "晚到修订", update_time="2026-04-03T07:00:00"), lab(4, "未来报告"),
        lab(3, "时间不明", update_time=None),
    ])
    data, _ = brief(target="2026-04-03T07:00:00")
    assert data["start"] == "2026-04-02T07:00:00"
    assert data["round_times"] == []
    assert [f["text"] for f in data["facts"]] == ["血红蛋白 98 g/L"]
    assert not any(v in str(data) for v in ("目标答案", "未来报告", "晚到修订", "补录"))
    with pytest.raises(ward.MissingRound):
        brief(target="2026-04-04T07:00:00")


def test_receipt_requires_matching_request_and_visible_report(rows):
    rows["senior_course_record"] = [record(2, "复查血常规")]
    rows["labtest_master"] = [
        dict(test_id="T1", labtest_subject="血常规", request_datetime="2026-04-02T09:00:00"),
        dict(test_id="T2", labtest_subject="血常规", request_datetime="2026-04-03T09:00:00"),
    ]
    rows["labtest_item_report"][1]["test_id"] = "T2"
    assert "暂未匹配到报告" in brief()[0]["tasks"][0]["state"]
    rows["labtest_item_report"][1]["test_id"] = "T1"
    task = brief()[0]["tasks"][0]
    assert "已有报告" in task["state"] and task["sources"][1]["document_id"] == "lab-3"
    rows["labtest_master"][1]["request_datetime"] = "2026-04-02T10:00:00"
    assert "关联待核实" in brief()[0]["tasks"][0]["state"]


def test_no_round_no_admission_and_repeated_results(rows):
    rows["labtest_item_report"].append(lab(3, "100", document_id="lab-duplicate"))
    assert "同名记录 2 条" in brief()[0]["tasks"][0]["state"]
    rows["senior_course_record"] = []
    assert brief()[0]["start"] == "2026-04-01T02:30:00"
    rows.clear()
    data, _ = brief()
    assert data["start"] == "2026-04-02T08:00:00"
    assert data["gaps"] and not data["facts"]


def test_synthetic_cdm_reads_structured_rows_and_respects_identity(monkeypatch):
    # 用真实快照投影与 SQL 核对 CDM 物理字段，仅将连接指向进程内合成库。
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        common = "institute_id TEXT, patient_id TEXT, visit_id TEXT"
        conn.exec_driver_sql(f"CREATE TABLE inpat_registration ({common}, name TEXT, admission_datetime TEXT)")
        conn.exec_driver_sql("INSERT INTO inpat_registration VALUES ('ORG-A','P-case','V-case','合成甲号','2026-04-01 01:00:00')")
        conn.exec_driver_sql(f"CREATE TABLE senior_course_record ({common}, document_id TEXT, "
                             "document_title TEXT, submit_datetime TEXT, record_content TEXT)")
        conn.exec_driver_sql("INSERT INTO senior_course_record VALUES "
                             "('ORG-A','P-case','V-case','upper','主治医师查房记录','2026-04-02 08:00:00','复查血红蛋白')")
        conn.exec_driver_sql(f"CREATE TABLE labtest_master ({common}, test_id TEXT, specimen TEXT)")
        conn.exec_driver_sql(f"CREATE TABLE labtest_item_report ({common}, document_id TEXT, test_id TEXT, "
                             "item_name TEXT, result TEXT, unit TEXT, report_time TEXT)")
        for day, value in ((2, '112'), (3, '98')):
            conn.exec_driver_sql("INSERT INTO labtest_master VALUES ('ORG-A','P-case','V-case',?,'全血')", (str(day),))
            conn.exec_driver_sql("INSERT INTO labtest_item_report VALUES "
                                 "('ORG-A','P-case','V-case',?,?,'血红蛋白',?,'g/L',?)",
                                 (str(day), str(day), value, f'2026-04-0{day} 06:00:00'))
        conn.exec_driver_sql("INSERT INTO labtest_item_report VALUES "
                             "('ORG-B','P-case','V-case','other','3','血红蛋白','77','g/L','2026-04-03 07:00:00')")
    inspector = inspect(engine)
    tables = {t: [c["name"] for c in inspector.get_columns(t)] for t in inspector.get_table_names()}
    monkeypatch.setattr(sources.assembly, "_default_source_schema", lambda: "main")
    monkeypatch.setattr(sources.assembly, "_source_engine", lambda schema: engine)
    monkeypatch.setattr(sources.assembly, "_get_table_columns", lambda schema, table: tables.get(table, []))
    try:
        data, _ = brief()
        assert data["start"] == "2026-04-02T08:00:00"
        assert [fact["delta"] for fact in data["facts"]] == ["-14"]
        assert data["tasks"][0]["sources"][1]["document_id"] == "3"
    finally:
        engine.dispose()


def test_source_quarantines_partial_failure_and_wrong_visit(monkeypatch):
    monkeypatch.setattr(sources, "material_source_schema", lambda **kw: "cdm")
    monkeypatch.setattr(sources.assembly, "_build_material_snapshot", lambda **kw: SimpleNamespace(
        rows_by_table={"senior_course_record": [dict(institute_id=CASE[0], patient_id=CASE[1], visit_id="other")]},
        errors_by_table={"exam_item_report": RuntimeError()},
    ))
    result, gaps = sources.load_rows(CASE)
    assert "senior_course_record" not in result and "exam_item_report" not in result
    assert len(gaps) == 2


def test_local_deterministic_focus_returns_top3_and_overflow_counts(rows):
    rows["nursing_record"] = []
    rows["labtest_item_report"] = [
        lab(2, "112", document_id="hb-0", item_name="血红蛋白", item_code="HGB", abnormal_indicator="L"),
        lab(3, "74", document_id="hb-1", item_name="血红蛋白", item_code="HGB", abnormal_indicator="L"),
        lab(3, "5.8", document_id="k-1", item_name="血清钾", item_code="K", unit="mmol/L", abnormal_indicator="H"),
        lab(3, "210", document_id="cr-1", item_name="肌酐", item_code="CR", unit="μmol/L", abnormal_indicator="H"),
        lab(3, "27", document_id="alb-1", item_name="白蛋白", item_code="ALB", unit="g/L", abnormal_indicator="L"),
    ]
    ctx = brief_ctx()
    res = focus_from_context(ctx)
    assert res["status"] == "ready"
    assert res["selection"] == "local"
    assert res["cache_hit"] is False
    assert len(res["questions"]) == 3
    assert res["total_eligible"] == 5
    assert res["remaining_count"] == 2
    assert res["remaining_critical_count"] == 0


def test_late_sync_is_not_new_and_header_never_restores_text(rows):
    rows["senior_course_record"] = [
        record(2, "复查不能还原的正文", last_modified_datetime="2026-04-02T09:00:00",
               update_time="2026-04-03T08:00:00"),
        record(3, "目标查房"),
    ]
    rows["rescue_record"] = [record(1, "过去抢救", update_time="2026-04-03T06:00:00")]
    data, identities = brief(target="2026-04-03T07:00:00")
    assert data["start"] == "2026-04-02T07:00:00" and "仅时间" in data["anchor"]
    assert not data["tasks"] and "不能还原" not in str(identities)
    assert "过去抢救" not in str(data) and "较早资料" in str(data["gaps"])
    assert data["facts"][0]["previous"] == "112"
    rows["senior_course_record"][0]["submit_datetime"] = "2026-04-03T07:00:00"
    assert brief(target="2026-04-03T07:00:00")[0]["anchor"] == "入院以来"


def test_latest_even_when_normal_prior_source_available(rows):
    rows["labtest_item_report"][0]["abnormal_indicator"] = "L"
    data, _ = brief("48")
    labs = [x for x in data["facts"] if x["kind"] == "检验"]
    assert labs[0]["previous"] == "112" and labs[1]["superseded"]
    choices = ranked_rendered("48")
    assert labs[1] not in choices and labs[0] in choices


def test_problem_groups_note_exam_and_consultation(rows):
    rows["labtest_item_report"] = [
        lab(3, "查见异常细胞", item_name="备注", unit=""),
        lab(3, "阳性", item_name="定性结果", unit=""),
        lab(3, "80", item_name="氧分压", unit="mmHg", abnormal_indicator="L"),
        lab(3, "7.5", item_name="pH", unit="", abnormal_indicator="H", document_id="ph"),
        lab(3, "未检出", item_name="定性阴性", unit=""),
    ]
    rows["exam_item_report"] = [{"report_time": "2026-04-03T06:00:00", "summary_text": "复查结论"}]
    rows["consultation_record"] = [record(3, "建议完善腹部彩超。", document_id="consult")]
    choices = ranked_rendered()
    assert sum("建议完善腹部彩超" in f["text"] for f in choices) >= 1
    assert {f["text"] for f in choices if f.get("notable")} == {"备注 查见异常细胞", "定性结果 阳性"}
    assert any("复查结论" in f["text"] for f in choices)
    gas = [f for f in choices if "氧分压" in f["text"] or "pH" in f["text"]]
    assert len(gas) == 2 and all(len(item["sources"]) == 1 for item in gas)


def test_plan_progress_is_not_completion(rows):
    rows["senior_course_record"] = [record(2, "已完善肾功能。复查肌酐。监测体温。继续口服示例片。暂不复查血糖。")]
    rows["labtest_item_report"] = [lab(3, "100", item_name="*肌酐测定")]
    rows["nursing_record"] = [record(3, "测得体温正常", document_title="护理")]
    rows["inpat_drug_order"] = [dict(order_id="order", prescribed_datetime="2026-04-02T10:00:00",
                                     generic_name="示例片(5mg)", carried_datetime="2026-04-03T07:30:00")]
    tasks = brief()[0]["tasks"]
    assert len(tasks) == 3 and all(len(t["sources"]) == 2 for t in tasks)
    assert "同名报告" in tasks[0]["state"] and "后续记录" in tasks[1]["state"]
    assert "执行时间" in tasks[2]["state"]
    order = rows["inpat_drug_order"][0]
    order["carried_datetime"] = "2026-04-04T07:30:00"
    assert "执行待核实" in brief()[0]["tasks"][2]["state"]
    order["canceled_datetime"] = "2026-04-02T11:00:00"
    assert "取消" in brief()[0]["tasks"][2]["state"]

def test_completed_recheck_and_later_consult_do_not_close_plan(rows):
    rows["senior_course_record"] = [
        record(2, "复查血红蛋白较前下降。动态复查胃镜。评估留置胃管。暂不建议复查心电图。")
    ]
    rows["consultation_record"] = [
        record(3, "复查胃镜见病变。建议继续留置胃管。", document_id="review")
    ]
    plans = [t for t in brief()[0]["tasks"] if t["sources"][0]["document_id"] == "doc-2"]
    assert len(plans) == 2
    assert "后续记录" in plans[0]["state"] and "后续会诊" in plans[1]["state"]
    assert all(t["sources"][1]["document_id"] == "review" for t in plans)


def test_bedside_window_and_last_round_are_disjoint(rows):
    rows["senior_course_record"] = [record(2, "切口无渗血。双下肢活动受限。"), record(3, "目标切口")]
    rows["nursing_record"] = [
        record(2, "尿量100ml", record_time="2026-04-02T08:00:00", record_datetime="2026-04-02T08:00:00"),
        record(2, "尿量200ml。血压120/70mmHg", record_time="2026-04-02T09:00:00",
               record_datetime="2026-04-02T09:00:00"),
        record(2, "尿量300ml", nurse_sign_datetime="2026-04-03T07:00:00",
               record_time="2026-04-02T10:00:00", record_datetime="2026-04-02T10:00:00"),
    ]
    rows["postsurg_firstcourse_record"] = [
        record(2, "术区无渗液。", document_id="post", record_time="2026-04-02T12:00:00",
               record_datetime="2026-04-02T12:00:00")
    ]
    data, _ = brief(target="2026-04-03T07:00:00")
    assert {x["text"] for x in data["history"]} == {"切口无渗血", "双下肢活动受限"}
    assert {x["text"] for x in data["bedside"]} == {"尿量200ml", "血压120/70mmHg", "术区无渗液"}
    assert "目标切口" not in str(data) and "尿量300ml" not in str(data)
    assert "切口无渗血" not in str(ranked_rendered(target="2026-04-03T07:00:00"))
    assert "术区无渗液" not in str(ranked_rendered(target="2026-04-03T07:00:00"))
    rows["postsurg_firstcourse_record"][0]["record_content"] = "术区轻度红肿"
    assert brief(target="2026-04-03T07:00:00")[0]["version"] != data["version"]


def test_bedside_ignores_unsupported_pressure_and_late_history(rows):
    rows["senior_course_record"][0].update(record_content="伤口无异常", last_modified_datetime="2026-04-02T12:00:00",
                                          update_time="2026-04-04T09:00:00")
    rows["senior_course_record"].append(record(3, "目标"))
    rows["first_course_record"] = [record(2, "", case_characteristic="估测PASP约52mmHg。若有腹痛请联系。",
                                          record_datetime="2026-04-02T11:00:00")]
    data, _ = brief(target="2026-04-03T07:00:00")
    assert data["history"] == [] and data["bedside"] == []


def test_sparse_evidence_and_empty_selection_have_provenance(rows):
    ctx = brief_ctx()
    reduced = ward.BriefContext(**{**ctx.__dict__, "tasks": (), "facts": (ctx.facts[0],)})
    result = focus_from_context(reduced)
    assert result["selection"] == "local" and result["questions"][0]["evidence"] == render_fact(ctx.facts[0])
    empty = focus_from_context(ward.BriefContext(**{**reduced.__dict__, "facts": ()}))
    assert empty["status"] == "empty" and empty["questions"] == []

    rows["nursing_record"] = []
    rows["labtest_item_report"] = [
        lab(3, "74", document_id="hb-1", item_name="血红蛋白", item_code="HGB", abnormal_indicator="L"),
        lab(3, "5.8", document_id="k-1", item_name="血清钾", item_code="K", unit="mmol/L", abnormal_indicator="H"),
        lab(3, "210", document_id="cr-1", item_name="肌酐", item_code="CR", unit="μmol/L", abnormal_indicator="H"),
        lab(3, "27", document_id="alb-1", item_name="白蛋白", item_code="ALB", unit="g/L", abnormal_indicator="L"),
    ]
    ctx4 = brief_ctx()
    result = focus_from_context(ctx4)
    assert result["status"] == "ready" and result["selection"] == "local" and len(result["questions"]) == 3
    all_rendered = [render_entry(e) for e in rank_local_focus(ctx4.facts, ctx4.tasks).all_eligible]
    assert all(q["evidence"] in all_rendered for q in result["questions"])


def test_topic_profile_evidence_and_progress_are_source_linked(rows):
    rows["senior_course_record"] = [record(2, "术后第一天。切口干燥。复查血红蛋白。", dept_name="骨科")]
    rows["inpat_nondrug_order"] = [
        dict(order_id="hb-order", prescribed_datetime="2026-04-02T10:00:00", order_name="血红蛋白"),
        dict(order_id="gas-order", prescribed_datetime="2026-04-02T10:01:00", order_name="血气分析"),
    ]
    data, _ = brief()
    review = data["review"]
    assert (review["specialty"], review["stage"]) == ("骨科", "术后")
    topics = {t["name"]: t for t in review["topics"]}
    lab_topic = topics["血常规与贫血"]
    assert lab_topic["state"] == "current"
    assert lab_topic["evidence"]["previous"] == "112"
    assert lab_topic["order"]["sources"][0]["document_id"] == "hb-order"
    assert len(lab_topic["plan"]["sources"]) == 3
    assert topics["创面与切口"]["state"] == "history"
    assert topics["血气"]["state"] == "pending" and topics["血气"]["evidence"] is None
    assert "切口干燥" not in str(ranked_rendered())
    rows["senior_course_record"][0]["dept_name"] = "重症医学科"
    changed, _ = brief()
    assert changed["review"]["specialty"] == "重症" and changed["version"] != data["version"]


def test_replay_topics_ignore_future_context_and_late_versions(rows):
    rows["senior_course_record"] = [
        record(2, "复查血红蛋白。", dept_name="呼吸科"),
        record(3, "拟出院。术后第一天。", dept_name="神经外科"),
    ]
    rows["consultation_record"] = [record(2, "拟行手术", update_time="2026-04-04T08:00:00")]
    review = brief(target="2026-04-03T07:00:00")[0]["review"]
    assert review["specialty"] == "呼吸" and review["stage"] == "在院随访"
    assert "拟行手术" not in str(review) and "拟出院" not in str(review)


def test_long_fallback_keeps_old_reports_out_of_recent_candidates(rows):
    rows["senior_course_record"] = []
    rows["nursing_record"] = []
    data = ward.build_brief(CASE, "round", now=datetime(2026, 4, 13))
    assert data["facts"] and all(x["background_only"] for x in data["facts"])
    assert not ranked_rendered(now=datetime(2026, 4, 13))
    assert data["review"]["topics"][0]["state"] == "history"
    assert not brief("24")[0]["facts"][0].get("background_only")


def test_high_priority_order_beyond_initial_order_page_is_retrieved(rows):
    rows["inpat_nondrug_order"] = [
        dict(order_id=str(i), prescribed_datetime=f"2026-04-02T12:{i:02}:00",
             order_name=f"其他项目{i}" if i else "无创通气")
        for i in range(18)
    ]
    data, _ = brief()
    assert any("无创通气" in item.display_name for item in filter_clinical_orders(brief_ctx().facts))
    assert len(data["review"]["topics"]) <= 6


def test_late_daily_round_only_supplies_time_when_already_submitted(rows):
    daily = record(2, "查房内容：今日查房：患者腹痛缓解，拟完善胃镜。", document_title="日常病程记录",
                   record_datetime="2026-04-02T11:00:00", submit_datetime="2026-04-02T11:10:00",
                   last_modified_datetime="2026-04-02T11:10:00", update_time="2026-04-04T09:00:00")
    rows["daily_course_record"] = [daily]
    rows["senior_course_record"].append(record(3, "目标"))
    target = "2026-04-03T07:00:00"
    data, identities = brief(target=target)
    assert data["start"] == "2026-04-02T11:00:00" and "仅时间" in data["anchor"]
    assert "腹痛缓解" not in str((data, identities)) and not data["history"]
    daily["last_modified_datetime"] = target
    assert brief(target=target)[0]["start"] == "2026-04-02T07:00:00"
    daily.update(last_modified_datetime=daily["submit_datetime"], record_content="换药后伤口干燥。")
    assert brief(target=target)[0]["start"] == "2026-04-02T07:00:00"


def test_empty_signatures_and_generic_plans_do_not_replace_specific_checks(rows):
    rows["senior_course_record"] = [record(2, "术后第一天。伤口干燥。注意观察病情变化。", dept_name="外科")]
    rows["daily_course_record"] = [record(3, "医师签名：", document_title="日常病程记录")]
    rows["nursing_record"] = rows["labtest_item_report"] = []
    data, _ = brief()
    assert not data["tasks"] and not data["facts"] and not ranked_rendered()
    checks = data["review"]["checks"]
    assert 0 < len(checks) <= 4 and any("伤口" in c["question"] and c["reason"] == "历史线索" for c in checks)
    assert all(c["question"].endswith("？") for c in checks)
    assert sum(c["reason"] == "专科参考" for c in checks) <= 1
    rows["nursing_record"] = [record(3, "无腹痛。")]
    assert brief()[0]["facts"][0]["text"] == "无腹痛。"


def test_retrieve_full_visible_notes_without_promoting_history_or_sending_to_model(rows):
    rows["nursing_record"] = []
    rows["senior_course_record"] = [record(2, "复查血气。", dept_name="重症医学科"), record(3, "目标查房")]
    rows["first_course_record"] = [
        record(2, "患者诉腹痛。" + "一般情况可。" * 50 + "听力较前下降。建议复查胃镜。若有耳痛随诊。",
               record_datetime="2026-04-02T10:00:00", document_id="full"),
        record(2, "意识昏迷。", record_datetime="2026-04-02T11:00:00", update_time="2026-04-04T12:00:00"),
    ]
    data, _ = brief(target="2026-04-03T07:00:00")
    topics = {t["name"]: t for t in data["review"]["topics"]}
    item = topics["耳鼻喉症状"]["evidence"]
    assert item["text"] == "听力较前下降" and item["sources"][0]["document_id"] == "full"
    assert "听力" not in str(ranked_rendered())
    assert not any(x in str(data["review"]) for x in ("意识昏迷", "若有耳痛", "建议复查胃镜"))
    assert not topics["血气"]["evidence"]


def test_continuity_is_separate_from_recent_evidence_and_followup_is_not_closure(rows):
    rows["consultation_record"] = [record(1, "彩超提示双侧小腿肌间静脉血栓。", document_id="clot")]
    rows["senior_course_record"] += [record(3, "目标查房，已拔除胃管。")]
    rows["daily_course_record"] = [record(1, "胃管在位。", document_title="日常病程记录")]
    rows["nursing_record"] = [
        record(2, "拟拔除胃管。动态复查下肢静脉彩超。", record_datetime="2026-04-02T13:00:00"),
        record(2, "胃管已拔除。", update_time="2026-04-04T11:00:00"),
    ]
    data, _ = brief(target="2026-04-03T07:00:00")
    items = {t["name"]: t for t in data["review"]["continuing"]}
    assert set(items) == {"下肢静脉血栓", "胃管"}
    assert items["下肢静脉血栓"]["progress"]["text"] == "动态复查下肢静脉彩超"
    assert items["下肢静脉血栓"]["origin"]["sources"][0]["document_id"] == "clot"
    assert "肌间静脉血栓" not in str(ranked_rendered()) and "已拔除" not in str(items)
    rows["nursing_record"][0]["record_content"] = "胃管已拔除。"
    updated = brief(target="2026-04-03T07:00:00")[0]
    assert updated["version"] != data["version"]
    assert [x["name"] for x in updated["review"]["continuing"]] == ["下肢静脉血栓"]


def test_negations_conditional_procedures_and_unrelated_removal(rows):
    rows["consultation_record"] = [
        record(1, "完善下肢静脉彩超检查排除静脉血栓。未见脑出血。若同意可行胸腔穿刺引流。商量后决定是否行胸腔穿刺引流。胃管在位。")
    ]
    rows["nursing_record"] = [record(3, "胃管通畅，已拔除尿管。")]
    items = brief()[0]["review"]["continuing"]
    assert [x["name"] for x in items] == ["胃管"]
    assert items[0]["progress"]


def test_prior_plan_survives_rounds_but_explicit_cancellation_retires_it(rows):
    rows["senior_course_record"].insert(0, record(1, "明日复查肌酐。无需复查胃镜。"))
    rows["labtest_item_report"] = [lab(3, "98", item_name="*肌酐测定", unit="umol/L")]
    items = brief()[0]["review"]["continuing"]
    assert [x["name"] for x in items] == ["肌酐复查"]
    assert items[0]["progress"]["kind"] == "检验"
    rows["nursing_record"] = [record(3, "取消复查肌酐。")]
    assert not brief()[0]["review"]["continuing"]


def test_availability_separates_orders_and_history_from_reported_results(rows):
    rows["nursing_record"] = []
    rows["labtest_item_report"] = [lab(2, "100"), lab(3, "90", update_time="2026-04-04T08:00:00")]
    rows["senior_course_record"] = [record(2, "切口干燥。", dept_name="外科"), record(3, "目标")]
    rows["inpat_nondrug_order"] = [dict(order_id="gas", prescribed_datetime="2026-04-02T15:00:00",
                                        submit_datetime="2026-04-02T15:00:00", order_name="血气分析")]
    review = brief(target="2026-04-03T07:00:00")[0]["review"]
    assert review["availability"] == dict(history=2, notes=0, reports=0, orders=1, plans=0)
    assert all(t["state"] != "current" for t in review["topics"])
    assert {c["reason"] for c in review["checks"]} == {"历史线索", "相关医嘱"}
    assert all(c["reference"]["sources"] for c in review["checks"])
    assert not any("胃管" in c["question"] or "腹痛" in c["question"] for c in review["checks"])


def test_questions_stay_with_specific_patient_terms_and_nonidentifying_text(rows):
    rows["senior_course_record"] = [record(2, "患者合成甲号诉咽痛缓解。", dept_name="耳鼻喉科")]
    rows["labtest_item_report"] = rows["nursing_record"] = []
    review = brief()[0]["review"]
    checks = review["checks"]
    assert len(checks) == 1 and "咽痛" in checks[0]["question"]
    assert all(t not in checks[0]["question"] for t in ("听力", "扁桃体", "合成甲号"))
    assert all(t["history"] for t in review["topics"])


def test_older_context_scoped_to_specialty_and_not_in_focus_candidates(rows):
    rows["labtest_item_report"] = rows["nursing_record"] = []
    rows["senior_course_record"] = [
        record(1, "患者诉腹胀。拟行胃镜。"),
        record(2, "精神尚可。", dept_name="消化内科"),
        record(3, "目标内容"),
    ]
    data, _ = brief(target="2026-04-03T07:00:00")
    assert not ranked_rendered() and not data["facts"]
    assert any("胃镜" in x["question"] and x["reason"] == "历史线索" for x in data["review"]["checks"])
    assert "目标内容" not in str(data)
    rows["senior_course_record"][0]["update_time"] = "2026-04-03T08:00:00"
    assert not brief(target="2026-04-03T07:00:00")[0]["review"]["checks"]


def test_no_routine_normal_labs_or_multiple_order_only_questions(rows):
    rows["senior_course_record"] = rows["nursing_record"] = []
    rows["labtest_item_report"] = [lab(3, "130", abnormal_indicator="N")]
    rows["inpat_nondrug_order"] = [
        dict(order_id=str(i), order_name=name, prescribed_datetime="2026-04-02T10:00:00")
        for i, name in enumerate(("血糖", "无创通气", "血气分析"))
    ]
    checks = brief()[0]["review"]["checks"]
    assert len(checks) == 1 and checks[0]["reason"] == "相关医嘱"


def test_reported_result_and_conditional_review_do_not_create_open_plan(rows):
    rows["senior_course_record"].insert(0, record(
        1, "昨日复查胸部CT慢支炎。今日复查血常规、肾功能均正常。复查血常规：WBC 7.5。"
           "必要时复查头颅CT。建议明晨复查肠镜。"
    ))
    assert [item["name"] for item in brief()[0]["review"]["continuing"]] == ["肠镜复查"]


def test_replay_isolates_cross_table_same_id_duplicate_and_conflict_but_keeps_reused_prior_note(rows):
    target_time = "2026-04-03T07:00:00"
    copy_time = "2026-04-03T06:58:11"  # 仅早 109 秒的跨表同号近似副本
    target_body = "患者今晨诉胸闷较前减轻，双肺呼吸音粗，继续目前抗感染方案，明日复查血常规。"
    rows["senior_course_record"] = [
        record(2, "既往查房：患者诉胸闷，双肺呼吸音粗，继续目前抗感染方案。", document_id="doc-prior"),
        record(3, target_body, document_id="doc-target", record_datetime=target_time,
               submit_datetime=target_time, update_time=target_time),
    ]
    rows["daily_course_record"] = [
        # 1) 跨表同号近似副本 -> 必须隔离，不进展示、候选、身份、缓存
        record(3, target_body + "记录医师签名。", document_id="doc-target",
               document_title="日常病程记录", record_datetime=copy_time,
               submit_datetime=copy_time, update_time=copy_time),
        # 2) 不同号的正常复用既往病程 -> 必须保留，不能仅按相似度误删
        record(2, "患者诉胸闷较前减轻，双肺呼吸音粗，继续目前抗感染方案。", document_id="doc-reused",
               document_title="日常病程记录", record_datetime="2026-04-02T14:00:00",
               submit_datetime="2026-04-02T14:05:00", update_time="2026-04-02T14:05:00"),
    ]
    data, identities = brief(target=target_time)
    assert "今晨诉胸闷较前减轻" not in str(data)
    assert "今晨诉胸闷较前减轻" not in str(identities)
    assert not any(c["sources"][0]["document_id"] == "doc-target" for c in ranked_rendered(target="2026-04-03T07:00:00"))
    assert any(f["sources"][0]["document_id"] == "doc-reused" for f in data["facts"])

    # 3) 同号异文 -> 无法确认冲突，必须隔离并显式标记冲突，不得混入展示或候选
    rows["daily_course_record"][0]["record_content"] = "完全不同的另一段急诊评估记录，血压骤降。"
    conflict_data, conflict_identities = brief(target=target_time)
    assert "血压骤降" not in str(conflict_data)
    assert "血压骤降" not in str(conflict_identities)
    assert conflict_data.get("replay_conflicts")
    assert conflict_data["replay_conflicts"][0]["document_id"] == "doc-target"
    assert any("同号" in g and "隔离" in g for g in conflict_data["gaps"])

    # 4) 迟同步跨表同号副本不能污染上次查房时间锚点
    rows["daily_course_record"][0].update(
        record_content=target_body,
        document_title="主治医师查房记录",
        last_modified_datetime=copy_time,
        update_time="2026-04-03T11:00:00",
    )
    late_data, _ = brief(target=target_time)
    assert late_data["start"] == "2026-04-02T07:00:00"


def test_replay_masks_future_order_execution_status_but_preserves_prescribed_fact(rows):
    target_time = "2026-04-03T07:00:00"
    rows["senior_course_record"] = [
        record(2, "建议继续口服示例药。"),
        record(3, "目标查房", record_datetime=target_time, submit_datetime=target_time, update_time=target_time),
    ]
    rows["inpat_drug_order"] = [
        dict(
            order_id="ord-future-exec",
            generic_name="示例药",
            order_status="已执行",
            prescribed_datetime="2026-04-02T10:00:00",
            submit_datetime="2026-04-02T10:01:00",
            update_time="2026-04-02T10:05:00",
            carried_datetime="2026-04-03T07:00:00",  # 等于截点，属于未来执行
        ),
        dict(
            order_id="ord-future-stop",
            generic_name="辅助药",
            order_status="已停止",
            prescribed_datetime="2026-04-02T11:00:00",
            submit_datetime="2026-04-02T11:01:00",
            update_time="2026-04-02T11:05:00",
            stop_datetime="2026-04-03T09:00:00",  # 晚于截点，未来停药状态不得泄露
        ),
    ]
    data, _ = brief(target=target_time)
    order_facts = {f["sources"][0]["document_id"]: f for f in data["facts"] if f["kind"] == "药品医嘱"}
    assert "ord-future-exec" in order_facts and "ord-future-stop" in order_facts
    assert "已执行" not in order_facts["ord-future-exec"]["text"]
    assert "已停止" not in order_facts["ord-future-stop"]["text"]
    assert "示例药" in order_facts["ord-future-exec"]["text"]
    assert "已执行" not in data["tasks"][0]["state"]


def test_hgb_mch_mchc_never_collide_in_history_panel_or_anemia_topic(rows):
    rows["senior_course_record"] = [record(2, "复查血常规。")]
    rows["nursing_record"] = []
    rows["labtest_item_report"] = [
        # Day 2 基线同批三项：HGB / MCH / MCHC
        lab(2, "82", item_name="血红蛋白", item_code="HGB", unit="g/L", abnormal_indicator="L", document_id="hgb-2"),
        lab(2, "25.1", item_name="平均红细胞血红蛋白量", item_code="MCH", unit="pg", abnormal_indicator="L", document_id="mch-2"),
        lab(2, "305", item_name="平均红细胞血红蛋白浓度", item_code="MCHC", unit="g/L", abnormal_indicator="L", document_id="mchc-2"),
        # Day 3 同批三项，故意把 MCH/MCHC 排在 HGB 之后测试是否会占位覆盖
        lab(3, "96", item_name="*血红蛋白测定", item_code="HGB", unit="g/L", abnormal_indicator="L", document_id="hgb-3"),
        lab(3, "26.0", item_name="平均红细胞血红蛋白量", item_code="MCH", unit="pg", abnormal_indicator="L", document_id="mch-3"),
        lab(3, "310", item_name="平均红细胞血红蛋白浓度", item_code="MCHC", unit="g/L", abnormal_indicator="L", document_id="mchc-3"),
    ]
    data, _ = brief()
    by_doc = {f["sources"][0]["document_id"]: f for f in data["facts"] if f["kind"] == "检验"}
    assert by_doc["hgb-3"]["previous"] == "82" and by_doc["hgb-3"]["delta"] == "+14"
    assert by_doc["mch-3"]["previous"] == "25.1" and by_doc["mchc-3"]["previous"] == "305"
    # 贫血主题卡必须展示血红蛋白（96，前值 82），绝不能被 MCH/MCHC 占位
    topics = {t["name"]: t for t in data["review"]["topics"]}
    anemia = topics["血常规与贫血"]["evidence"]
    assert "血红蛋白 96" in anemia["text"] or "血红蛋白测定 96" in anemia["text"]
    assert "平均红细胞" not in anemia["text"]
    # 血常规聚合面板也不得混入 MCH/MCHC
    cands = ranked_rendered()
    assert any("血红蛋白" in c["text"] and "96" in c["text"] and "平均红细胞" not in c["text"] for c in cands)

    # 同批同时出现血小板计数异常时，“出血与凝血”不得吞掉“血常规与贫血”主题卡
    rows["labtest_item_report"].append(
        lab(3, "55", item_name="血小板计数", item_code="PLT", unit="10^9/L", abnormal_indicator="L", document_id="plt-3")
    )
    both_topics = {t["name"]: t for t in brief()[0]["review"]["topics"]}
    assert "血常规与贫血" in both_topics and "血红蛋白" in both_topics["血常规与贫血"]["evidence"]["text"]
    assert "平均红细胞" not in both_topics["血常规与贫血"]["evidence"]["text"]


@pytest.mark.asyncio
async def test_newer_rebound_lab_with_previous_surfaces_alongside_older_consult_drop(rows, tmp_path):
    rows["senior_course_record"] = [record(1, "入院初步评估。")]
    rows["nursing_record"] = []
    rows["consultation_record"] = [
        record(2, "会诊意见：血红蛋白较前明显下降，注意消化道出血风险。", document_id="consult-drop",
               record_time="2026-04-02T10:00:00", record_datetime="2026-04-02T10:00:00",
               submit_datetime="2026-04-02T10:05:00", update_time="2026-04-02T10:05:00"),
    ]
    rows["labtest_item_report"] = [
        lab(2, "76", item_name="血红蛋白", item_code="HGB", unit="g/L", abnormal_indicator="L",
            report_time="2026-04-02T08:00:00", update_time="2026-04-02T08:05:00", document_id="hgb-low"),
        lab(3, "94", item_name="血红蛋白", item_code="HGB", unit="g/L", abnormal_indicator="L",
            report_time="2026-04-03T06:00:00", update_time="2026-04-03T06:05:00", document_id="hgb-up"),
    ]
    data, identities = brief()
    topics = {t["name"]: t for t in data["review"]["topics"]}
    ev = topics["血常规与贫血"]["evidence"]
    assert ev["kind"] == "检验" and "94" in ev["text"] and ev.get("previous") == "76"

    ctx = brief_ctx()
    result = focus_from_context(ctx)
    assert result["status"] == "ready" and result["selection"] == "local"
    evidences = [q["evidence"] for q in result["questions"]]
    paired = next(e for e in evidences if e["kind"] == "检验" and "94" in e["text"])
    assert paired.get("previous") == "76"
    assert paired.get("context_note") and "较早" in paired["context_note"]
    roles = {s["role"] for s in paired["sources"]}
    assert {"current", "previous", "narrative"}.issubset(roles)


def test_reversing_same_time_rows_and_swapping_ids_preserves_candidates_topics_and_checks(rows):
    same_time = "2026-04-03T06:00:00"
    rows["senior_course_record"] = [record(2, "复查血常规、肾功能。关注肺部占位及咯血情况。", dept_name="呼吸科")]
    rows["nursing_record"] = []
    labs_a = [
        lab(3, "86", item_name="血红蛋白", item_code="HGB", unit="g/L", abnormal_indicator="L",
            report_time=same_time, document_id="id-1"),
        lab(3, "185", item_name="肌酐", item_code="CREA", unit="umol/L", abnormal_indicator="H",
            report_time=same_time, document_id="id-2"),
        lab(3, "5.8", item_name="血清钾", item_code="K", unit="mmol/L", abnormal_indicator="H",
            report_time=same_time, document_id="id-3"),
        lab(3, "15.2", item_name="白细胞计数", item_code="WBC", unit="10^9/L", abnormal_indicator="H",
            report_time=same_time, document_id="id-4"),
    ]
    orders_a = [
        dict(order_id="ord-1", order_name="胸部CT平扫", prescribed_datetime=same_time, submit_datetime=same_time),
        dict(order_id="ord-2", order_name="备血400ml", prescribed_datetime=same_time, submit_datetime=same_time),
        dict(order_id="ord-3", order_name="交叉配血", prescribed_datetime=same_time, submit_datetime=same_time),
        dict(order_id="ord-4", order_name="血型复查", prescribed_datetime=same_time, submit_datetime=same_time),
        dict(order_id="ord-5", order_name="一次性使用真空采血管", prescribed_datetime=same_time, submit_datetime=same_time),
    ]
    rows["labtest_item_report"] = labs_a
    rows["inpat_nondrug_order"] = orders_a
    first_data, _ = brief()
    first_ctx = brief_ctx()
    first_cands = [(c["kind"], c["text"]) for c in ranked_rendered()]
    first_orders = [f.display_name for f in filter_clinical_orders(first_ctx.facts)]
    first_topics = [(t["name"], t["evidence"]["text"] if t["evidence"] else "") for t in first_data["review"]["topics"]]
    first_checks = [c["question"] for c in first_data["review"]["checks"]]

    rows["labtest_item_report"] = [
        {**item, "document_id": f"rev-lab-{i}"} for i, item in enumerate(reversed(labs_a))
    ]
    rows["inpat_nondrug_order"] = [
        {**item, "order_id": f"rev-ord-{i}"} for i, item in enumerate(reversed(orders_a))
    ]
    second_data, _ = brief()
    assert [(c["kind"], c["text"]) for c in ranked_rendered()] == first_cands
    assert [(t["name"], t["evidence"]["text"] if t["evidence"] else "") for t in second_data["review"]["topics"]] == first_topics
    assert [c["question"] for c in second_data["review"]["checks"]] == first_checks

    assert sum("备血" in f["text"] or "配血" in f["text"] or "血型复查" in f["text"] for f in first_data["facts"]) == 3
    assert sum("备血" in name or "配血" in name or "血型复查" in name for name in first_orders) <= 1
    assert not any("真空采血管" in name for name in first_orders)


def test_duplicate_plans_merge_and_preserve_all_sources(rows):
    rows["senior_course_record"] = [record(2, "明日复查胸部CT。")]
    rows["consultation_record"] = [
        record(3, "今日复查胸部CT。", document_id="c-1", record_time="2026-04-03T06:00:00",
               submit_datetime="2026-04-03T06:05:00", update_time="2026-04-03T06:05:00"),
    ]
    rows["nursing_record"] = []
    data, _ = brief()
    ct_tasks = [t for t in data["tasks"] if "胸部CT" in t["text"]]
    assert len(ct_tasks) == 1
    source_ids = {s["document_id"] for s in ct_tasks[0]["sources"]}
    assert {"doc-2", "c-1"}.issubset(source_ids)


def test_chest_tube_air_leak_and_limb_ulcer_route_to_correct_topics(rows):
    rows["senior_course_record"] = [record(2, "胸外科术后，胸管排气通畅，水柱波动良好。", dept_name="胸外科")]
    rows["daily_course_record"] = [
        record(3, "胸管排气通畅，无明显漏气。右下肢创面溃疡较前缩小，换药后敷料干燥。",
               document_id="doc-pipe", document_title="日常病程记录",
               record_datetime="2026-04-02T15:00:00", submit_datetime="2026-04-02T15:05:00",
               update_time="2026-04-02T15:05:00"),
    ]
    rows["labtest_item_report"] = rows["nursing_record"] = []
    data, _ = brief()
    topic_names = {t["name"] for t in data["review"]["topics"]}
    check_names = {c["name"] for c in data["review"]["checks"]}
    assert "引流与管路" in topic_names and "创面与切口" in topic_names
    assert "进食与排便" not in topic_names and "进食与排便" not in check_names
    assert "内镜与病理" not in topic_names and "内镜与病理" not in check_names
    assert not any(b["kind"] == "出入量与排泄" for b in data["bedside"])


def test_transfer_in_record_splits_current_oxygenation_and_ventilation_plan_from_history(rows):
    rows["senior_course_record"] = [record(2, "内科查房。", dept_name="重症医学科")]
    rows["labtest_item_report"] = rows["nursing_record"] = []
    rows["transfer_in_record"] = [
        record(
            2,
            "既往史：十年前曾行胆囊切除术，既往有高血压病史，转科前曾反复咳嗽。"
            "转入情况：氧饱和度下降至88%，予无创辅助通气支持，呼吸频率28次/分。"
            "诊疗计划：继续无创辅助通气，动态复查血气分析，评估脱机指征。",
            document_id="tr-1",
            document_title="转入记录",
            record_datetime="2026-04-02T18:00:00",
            submit_datetime="2026-04-02T18:05:00",
            update_time="2026-04-02T18:05:00",
        )
    ]
    data, _ = brief()
    assert any("氧饱和度下降至88%" in b["text"] or "无创辅助通气" in b["text"] for b in data["bedside"])
    assert not any("胆囊切除术" in b["text"] for b in data["bedside"])
    assert any("血气分析" in t["text"] or "无创辅助通气" in t["text"] for t in data["tasks"])


def test_order_only_window_keeps_focus_empty_and_preserves_facts(rows):
    rows["senior_course_record"] = rows["nursing_record"] = rows["labtest_item_report"] = []
    rows["inpat_drug_order"] = [
        dict(order_id=f"o-{i}", generic_name=f"常规药{i}", prescribed_datetime="2026-04-02T10:00:00",
             submit_datetime="2026-04-02T10:01:00", update_time="2026-04-02T10:01:00")
        for i in range(4)
    ]
    order_ctx = brief_ctx()
    res = focus_from_context(order_ctx)
    assert res["status"] == "empty"
    assert res["questions"] == []
    assert len(order_ctx.facts) == 4


def test_cbc_panel_preserves_members_for_local_focus(rows):
    rows["senior_course_record"] = [record(2, "内科查房。")]
    rows["nursing_record"] = []
    rows["labtest_item_report"] = [
        lab(3, "72", document_id="lab-hb", item_name="血红蛋白", item_code="HGB", unit="g/L",
            abnormal_indicator="L", report_time="2026-04-02T14:00:00", update_time="2026-04-02T14:01:00"),
        lab(3, "15.6", document_id="lab-wbc", item_name="白细胞计数", item_code="WBC", unit="10^9/L",
            abnormal_indicator="H", report_time="2026-04-02T14:00:00", update_time="2026-04-02T14:01:00"),
        lab(3, "5.6", document_id="lab-k", item_name="血清钾", item_code="K", unit="mmol/L",
            abnormal_indicator="H", report_time="2026-04-02T14:05:00", update_time="2026-04-02T14:06:00"),
        lab(3, "29", document_id="lab-alb", item_name="白蛋白测定", item_code="ALB", unit="g/L",
            abnormal_indicator="L", report_time="2026-04-02T14:10:00", update_time="2026-04-02T14:11:00"),
    ]
    ctx = brief_ctx()
    ranking = rank_local_focus(ctx.facts, ctx.tasks)
    cbc_panel = next(e for e in ranking.all_eligible if e.entry_kind == "lab_panel")
    assert {(m.metric, m.flag) for m in cbc_panel.members} == {("HGB", "L"), ("WBC", "H")}

    res_b = focus_from_context(ctx)
    assert res_b["status"] == "ready" and res_b["selection"] == "local"
    assert any(q["evidence"]["text"].startswith("血常规 · ") for q in res_b["questions"])


def test_p1_ward_round_billing_order_filter_and_pre_window_blood_culture_lookback(monkeypatch):
    """回归 P1-3：纯计费非药品医嘱从 facts 彻底过滤 + 查房前 24h 内阳性血培养自动回溯进 facts、AI pack 与计划闭环。"""
    from datetime import timedelta
    from app.services.ward_round_briefing import build_brief_context
    from app.services.ward_round_briefing.ai_briefing import build_ai_source_pack
    from app.services.ward_round_briefing.render import render_brief

    t_adm = datetime(2026, 9, 8, 10, 0, 0)
    t_culture = datetime(2026, 9, 17, 9, 42, 0)
    t_round = datetime(2026, 9, 17, 14, 38, 0)
    t_end = datetime(2026, 9, 18, 10, 0, 0)

    fake_rows = {
        "inpat_registration": [dict(admission_datetime=t_adm)],
        "admission_record": [],
        "discharge_record": [],
        "mr": [],
        "senior_course_record": [
            dict(
                document_id="sr-1",
                document_title="主任医师查房记录",
                round_datetime=t_round,
                submit_datetime=t_round,
                record_content="患者高热寒战，继续抗感染治疗，待血培养回报后调整方案。",
            )
        ],
        "labtest_master": [
            dict(test_id="t-bc-1", labtest_subject="微生物实验室", specimen="外周血", request_datetime=t_adm + timedelta(days=5))
        ],
        "labtest_item_report": [
            dict(
                document_id="lab-bc-1",
                test_id="t-bc-1",
                item_name="*细菌培养及鉴定MS法1：",
                result="大肠埃希菌",
                abnormal_indicator=None,
                report_time=t_culture,
                submit_datetime=t_culture,
            )
        ],
        "inpat_nondrug_order": [
            dict(order_id="o-bill-1", order_name="病房空调降温费(4人以上房间)", order_status="核实", prescribed_datetime=t_round + timedelta(hours=1), submit_datetime=t_round + timedelta(hours=1)),
            dict(order_id="o-bill-2", order_name="住院诊查费", order_status="核实", prescribed_datetime=t_round + timedelta(hours=1), submit_datetime=t_round + timedelta(hours=1)),
            dict(order_id="o-bill-3", order_name="四人间及以上多人间(29)", order_status="核实", prescribed_datetime=t_round + timedelta(hours=1), submit_datetime=t_round + timedelta(hours=1)),
            dict(order_id="o-mat-1", order_name="新型专用穿刺套包XYZ-99", order_type="材料", order_status="核实", prescribed_datetime=t_round + timedelta(hours=1), submit_datetime=t_round + timedelta(hours=1)),
            dict(order_id="o-fee-1", order_name="租借费", order_type="其他", order_status="核实", prescribed_datetime=t_round + timedelta(hours=1), submit_datetime=t_round + timedelta(hours=1)),
            dict(order_id="o-clin-other", order_name="今日出院", order_type="其他", order_status="核实", prescribed_datetime=t_round + timedelta(hours=1), submit_datetime=t_round + timedelta(hours=1)),
            dict(order_id="o-clin-1", order_name="持续低流量吸氧", order_type="处置治疗", order_status="核实", prescribed_datetime=t_round + timedelta(hours=1), submit_datetime=t_round + timedelta(hours=1)),
        ],
    }
    monkeypatch.setattr("app.services.ward_round_briefing.load_rows", lambda case: (fake_rows, []))
    ctx = build_brief_context(("H1", "P1", "V1"), "round", now=t_end)
    rendered = render_brief(ctx)
    fact_texts = [f["text"] for f in rendered["facts"]]
    assert not any(k in t for t in fact_texts for k in ("空调降温费", "诊查费", "多人间", "XYZ-99", "租借费"))
    assert any("持续低流量吸氧" in t for t in fact_texts)
    assert any("今日出院" in t for t in fact_texts)
    assert any("外周血" in t and "大肠埃希菌" in t for t in fact_texts)

    pack, _ = build_ai_source_pack(ctx)
    assert any("大肠埃希菌" in str(item) for item in pack["lab_changes_and_abnormals"])
    assert any("血培养" in t["text"] and "查房前24小时内已有相关培养/病理报告" in (t.get("state") or "") for t in rendered["tasks"])

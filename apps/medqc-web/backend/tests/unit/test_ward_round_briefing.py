"""离线合成查房病例，禁止外连。"""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect

from app.services import ward_round_briefing as ward
from app.services.patient_panorama_cache import PatientPanoramaCache
from app.services.ward_round_briefing import sources
from app.services.ward_round_briefing.candidates import candidates
from app.services.ward_round_briefing.focus import focus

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
    return ward.build_brief(CASE, window, target, now=NOW)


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


@pytest.mark.asyncio
async def test_redaction_single_flight_and_no_free_text(rows, tmp_path):
    data, identities = brief()
    cache = PatientPanoramaCache(cache_dir=tmp_path)
    prompts = []

    async def generate(prompt, **kwargs):
        prompts.append(prompt)
        return {"content": '{"indices":[0], "question":"伪造医嘱"}'}

    async def run():
        return await focus(CASE, data, identities, cache, lambda: SimpleNamespace(generate=generate))

    one, two = await asyncio.gather(run(), run())
    assert one["status"] == two["status"] == "ready"
    assert len(prompts) == 1 and "合成甲号" not in prompts[0] and "P-case" not in prompts[0]
    assert "伪造医嘱" not in str(one)
    assert (await run())["cache_hit"]
    assert json.loads(next(tmp_path.glob("*.json")).read_text("utf8")) == {"indices": [0], "status": "ready"}


@pytest.mark.asyncio
@pytest.mark.parametrize("content,status", [
    ('{"indices":[0,1]}', "ready"),
    ('```json\n{"indices":[1]}\n```', "ready"),
    ('{"indices":[999]}', "failed"),
    ('{"indices":[true]}', "failed"),
    (None, "failed"),
])
async def test_chat_completion_envelope(rows, tmp_path, content, status):
    data, identities = brief()
    cache = PatientPanoramaCache(cache_dir=tmp_path)

    async def generate(*args, **kwargs):
        return {"choices": [{"message": {"role": "assistant", "content": content},
                             "finish_reason": "stop"}]}

    result = await focus(CASE, data, identities, cache, lambda: SimpleNamespace(generate=generate))
    assert result["status"] == status
    if status == "ready":
        indices = [0, 1] if content.startswith("{") else [1]
        assert [q["evidence"] for q in result["questions"]] == [data["tasks"][i] for i in indices]
    else:
        assert not result["questions"] and cache.get(data["version"]) is None


@pytest.mark.asyncio
async def test_privacy_failure_and_invalid_indices_never_cached(rows, tmp_path):
    data, identities = brief()
    cache = PatientPanoramaCache(cache_dir=tmp_path)

    async def generate(*args, **kwargs):
        return {"content": '{"indices":[-1]}'}

    result = await focus(CASE, data, [], cache, lambda: pytest.fail("禁止调用模型"))
    assert result["status"] == "privacy_blocked"
    invalid = await focus(CASE, data, identities, cache, lambda: SimpleNamespace(generate=generate))
    assert invalid["status"] == "failed" and not list(tmp_path.glob("*.json"))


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
    choices = candidates(data)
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
    data, _ = brief()
    choices = candidates(data)
    assert sum("建议完善腹部彩超" in f["text"] for f in choices) == 1
    assert {f["text"] for f in choices if f.get("notable")} == {"备注 查见异常细胞", "定性结果 阳性"}
    assert any("复查结论" in f["text"] for f in choices)
    gas = [f for f in choices if "氧分压" in f["text"] or "pH" in f["text"]]
    assert len(gas) == 1 and len(gas[0]["sources"]) == 2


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
    assert "切口无渗血" not in str(candidates(data)) and "术区无渗液" not in str(candidates(data))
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


@pytest.mark.asyncio
async def test_sparse_evidence_skips_model_and_empty_selection_has_provenance(rows, tmp_path):
    data, identities = brief()
    cache = PatientPanoramaCache(cache_dir=tmp_path)
    reduced = dict(data, tasks=[], facts=[data["facts"][0]])
    result = await focus(CASE, reduced, identities, cache, lambda: pytest.fail("仅有一条护理记录"))
    assert result["selection"] == "evidence" and result["questions"][0]["evidence"] == reduced["facts"][0]
    empty = await focus(CASE, dict(reduced, facts=[]), identities, cache, lambda: pytest.fail("无证据"))
    assert empty == {"status": "empty", "questions": []}

    async def abstain(*args, **kwargs):
        return {"content": '{"indices":[]}'}

    result = await focus(CASE, data, identities, cache, lambda: SimpleNamespace(generate=abstain))
    assert result["selection"] == "fallback" and len(result["questions"]) == 2
    assert all(q["evidence"] in candidates(data) for q in result["questions"])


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
    assert "切口干燥" not in str(candidates(data))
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
    data, _ = ward.build_brief(CASE, "round", now=datetime(2026, 4, 13))
    assert data["facts"] and all(x["background_only"] for x in data["facts"])
    assert not candidates(data)
    assert data["review"]["topics"][0]["state"] == "history"
    assert not brief("24")[0]["facts"][0].get("background_only")


def test_high_priority_order_beyond_initial_order_page_is_retrieved(rows):
    rows["inpat_nondrug_order"] = [
        dict(order_id=str(i), prescribed_datetime=f"2026-04-02T12:{i:02}:00",
             order_name=f"其他项目{i}" if i else "无创通气")
        for i in range(18)
    ]
    data, _ = brief()
    assert any("无创通气" in item["text"] for item in candidates(data))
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
    assert not data["tasks"] and not data["facts"] and not candidates(data)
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
    assert "听力" not in str(candidates(data))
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
    assert "肌间静脉血栓" not in str(candidates(data)) and "已拔除" not in str(items)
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
    assert not candidates(data) and not data["facts"]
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

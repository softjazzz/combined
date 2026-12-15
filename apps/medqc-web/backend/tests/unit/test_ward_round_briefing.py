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

"""合成材料回归。禁止访问真实临床源、真实模型或持久数据库。"""
import asyncio
from base64 import b64decode
from io import BytesIO
import json

from docx import Document
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
import pytest

from app.routers import discharge_records as api
from app.services import doctor_case_scope as policy
from app.services.discharge_record_gen.draft import NOTICE, prepare
from app.services.discharge_record_gen.selector import select_facts
from app.services.discharge_record_gen.sources import Material

KEY = dict(institute_id="UNIT-A", patient_id="PAT-1234", visit_id="VIS-4567")


def doc(kind, day, text):
    return dict(doc_type=kind, document_id=f"{kind}-{day}", record_time=f"2026-02-{day:02d} 10:00:00",
                document_title="合成病历", content=text)


@pytest.fixture
def case():
    return Material(KEY, dict(name="模拟对象", admission_datetime="2026-02-01 09:00",
                              discharge_datetime="2026-02-06 11:00", admission_dept_name="模拟科"),
                    {}, [
        dict(diagnosis_type="出院其他诊断", diagnosis_name="合成乙", diagnosis_no="10"),
        dict(diagnosis_type="入院诊断", diagnosis_name="合成丙", diagnosis_no="1"),
        dict(diagnosis_type="出院主要诊断", diagnosis_name="合成甲", diagnosis_no="2"),
    ], [
        doc("admission_record", 1, "主诉：发热2天。"),
        doc("daily_course_record", 2, "模拟对象接受治疗后体温37.1℃。"),
        doc("surgery_record", 3, "手术名称：合成手术。"),
        doc("senior_course_record", 6, "病情好转，同意出院。出院后1周门诊复查。"),
        doc("discharge_record", 5, "治疗后泄漏标记1。"),
        doc("discharge_record_diagnosis", 5, "治疗后泄漏标记2。"),
        dict(doc("daily_course_record", 4, "给予泄漏标记3。"), source_table="discharge_record"),
        dict(doc("daily_course_record", 4, "给予泄漏标记4。"), document_status="作废"),
        doc("daily_course_record", 7, "给予泄漏标记5。"),
    ], {"availability_status": "available", "_draft_rows": (
        [dict(KEY, prescription_id="rx", order_status="执行", order_type="出院带药",
              prescribed_time="2026-02-06 08:30", reviewed_time="2026-02-06 09:00")],
        [dict(KEY, prescription_id="rx", prescription_item_id="line1")],
    ), "prescriptions": [{"items": [
        dict(drug_name="合成药", single_dose="2", single_dose_display="2 mg", route="口服", frequency="每日一次"),
    ]}]})


def values(result):
    return {f["key"]: f["text"] for f in result["fields"]}


def test_replay_excludes_target_and_preserves_evidence(case):
    draft = prepare(case)
    rendered = draft.render()
    assert "泄漏" not in str(rendered)
    texts = values(rendered)
    assert texts["discharge_dx"] == "合成甲\n合成乙"
    assert texts["medication"] == "合成药，2 mg，口服，每日一次"
    assert "37.1℃" in texts["course"] and "合成手术" in texts["course"]
    assert draft.check(texts) == []
    for field in rendered["fields"]:
        for fact in field["evidence"]:
            assert any(fact["quote"] in d["content"] and d["document_id"] == fact["document_id"]
                       for d in case.documents)
    case.documents[4]["content"] = "给予新治疗。"
    assert draft.meta["version"] == prepare(case).meta["version"]
    assert draft.check({**texts, "discharge_dx": "合成乙\n合成甲"})
    assert draft.check({**texts, "medication": "无出院带药"})
    assert draft.check({**texts, "course": "症状改善"})


@pytest.mark.parametrize("kind", ["death_record", "daily_death_record", "daily_admission_record"])
def test_special_templates(case, kind):
    case.documents.append({"doc_type": kind})
    with pytest.raises(HTTPException, match="记录模板"):
        prepare(case)


def test_death_and_time(case):
    case.frontpage["leaving_hospital_way"] = "5"
    with pytest.raises(HTTPException, match="死亡"):
        prepare(case)
    case.frontpage = {"discharge_datetime": "2026-02-07T03:00:00Z"}
    assert prepare(case).meta["blockers"]
    case.frontpage = {}
    case.registration["discharge_datetime"] = "2026-02-02T00:59:59Z"
    with pytest.raises(HTTPException, match="24"):
        prepare(case)


def test_inpatient_gaps_and_incomplete_prescriptions(case):
    case.registration.pop("discharge_datetime")
    case.diagnoses = []
    case.prescriptions = {"availability_status": "empty", "_draft_rows": ([], [])}
    draft = prepare(case)
    texts = values(draft.render())
    assert draft.meta["mode"] == "inpatient"
    assert not any(texts[k] for k in ("medication", "discharge_dx", "condition", "advice"))
    assert draft.check(texts)
    case.prescriptions = {"availability_status": "incomplete"}
    assert prepare(case).meta["blockers"]


def test_followup_and_dose(case):
    case.diagnoses[0]["diagnosis_code"] = "C50"
    draft = prepare(case)
    texts = values(draft.render())
    assert "肿瘤" in draft.check(texts)[0]
    assert not draft.check({**texts, "advice": "1周后门诊随访并评估后续治疗。"})
    case.prescriptions["prescriptions"][0]["items"][0]["single_dose_display"] = "2"
    assert prepare(case).meta["blockers"]


def test_long_course_preserves_events(case):
    for i in range(80):
        case.documents.append(doc("daily_course_record", 3, f"给予合成治疗{i}。"))
    for kind, text in [("crisis_value_record", "危急值：合成数值。"), ("rescue_record", "实施抢救。"),
                       ("bloodtrans_record", "输血记录详述。"), ("pathology_exam_report", "病理诊断：合成。"),
                       ("transfer_out_record", "转出模拟科。")]:
        case.documents.append(doc(kind, 4, text))
    result = prepare(case).render()
    assert len(next(x for x in result["fields"] if x["key"] == "course")["evidence"]) == 16


def test_privacy_model_only_selects_verified_sentences(case):
    calls = []

    class Model:
        answer = {"ids": [1], "opinions": [0]}

        async def generate(self, prompt, **kwargs):
            calls.append(prompt)
            return {"content": json.dumps(self.answer)}

    draft = prepare(case)
    selected, status = asyncio.run(select_facts(case, draft, Model))
    assert selected == {1}, status
    assert draft.meta["verification"]["opinions"][0]["suggested"]
    assert len(calls) == 1 and all(k not in calls[0] for k in [*KEY.values(), "模拟对象", "泄漏"])
    assert "37.1℃" in values(draft.render(selected))["course"]
    Model.answer = {"ids": [1], "text": "伪造数值"}
    assert asyncio.run(select_facts(case, draft, Model))[0] is None
    case.registration.pop("name")
    assert asyncio.run(select_facts(case, draft, Model))[0] is None
    assert len(calls) == 2


def test_no_medication_requires_real_source_and_separate_decision(case):
    from app.services.discharge_record_gen.verification import preflight

    case.prescriptions = {"availability_status": "empty", "_draft_rows": ([], [])}
    draft = prepare(case)
    body = api.Check(**KEY, version=draft.meta["version"], values={
        **values(draft.render()), "medication": "无出院带药",
    })
    assert preflight(draft, body, "doctor")["issues"]
    body.medication_decision = "none"
    assert preflight(draft, body, "doctor")["issues"]
    body.none_reason = "查阅本次合成病程并核实"
    verified = preflight(draft, body, "doctor")
    assert not verified["issues"]
    assert preflight(draft, body, "second")["check_id"] != verified["check_id"]
    body.values["advice"] = "拒绝出院带药。"
    assert preflight(draft, body, "doctor")["issues"]
    for rx in [{"availability_status": "material_missing"}, {"availability_status": "empty", "is_truncated": True},
               {"availability_status": "empty", "_draft_rows": ([{"order_status": "作废"}], [])}]:
        case.prescriptions = rx
        assert prepare(case).meta["verification"]["prescription"] == "unavailable"


def test_rx_versions_and_cutoff(case):
    headers, lines = case.prescriptions["_draft_rows"]
    headers[0]["reviewed_time"] = "2026-02-06 09:00:00+08"
    case.registration["discharge_datetime"] = "2026-02-06 11:00:00+08"
    draft = prepare(case)
    assert draft.meta["verification"]["prescription"] == "available"
    headers[0]["reviewed_time"] = "2026-02-06 09:30:00+08"
    assert prepare(case).meta["version"] != draft.meta["version"]
    for t in (None, "2026-02-06 07:00", "2026-02-06 12:00"):
        headers[0]["reviewed_time"] = t
        assert prepare(case).meta["verification"]["prescription"] == "unavailable"
        assert not values(prepare(case).render())["medication"]
    headers[0]["reviewed_time"] = "2026-02-06 09:00"
    lines.append(dict(lines[0]))
    assert prepare(case).meta["blockers"]


def test_opinion_and_diagnosis_provenance(case):
    case.admission_sources = [
        dict(document_id="admission_record-1", document_type="admission_record",
             diagnosis_type="入院诊断", diagnosis_name="合成候选"),
        dict(document_id="unknown", document_type="first_course_record",
             diagnosis_type="入院诊断", diagnosis_name="不应展示"),
        dict(document_id="admission_record-1", document_type="admission_record",
             diagnosis_source="discharge_record", diagnosis_type="入院诊断", diagnosis_name="不应展示"),
    ]
    case.diagnoses[1]["diagnosis_time"] = "2026-02-07 00:00:00+08"
    case.documents[3]["submit_datetime"] = "2026-02-06 13:00:00+08"
    case.documents.append(doc("daily_course_record", 5, "患者要求出院，待上级查房。"))
    result = prepare(case).render()
    detail = result["verification"]
    assert detail["late_diagnosis"] and len(detail["diagnoses"]) == 2
    assert detail["diagnoses"][1]["differs"] and detail["diagnoses"][1]["text"] == "合成丙"
    assert values(result)["admission_dx"] == "合成候选"
    assert not next(f for f in result["fields"] if f["key"] == "admission_dx")["locked"]
    assert len(detail["opinions"]) == 2 and detail["opinions"][0]["timing"] == "late"
    assert "不应展示" not in str(result)
    assert not any(o.get("suggested") for o in detail["opinions"])


def test_admission_priority_and_document_scope(case):
    def row(kind, name, number, label="初步诊断"):
        return dict(document_id=kind + "-1", document_type=kind, diagnosis_no=number,
                    diagnosis_type=label, diagnosis_name=name)

    case.documents.append(doc("first_course_record", 1, "入院诊断：首程。"))
    case.admission_sources = [
        row("first_course_record", "首程诊断", 1, "入院诊断"),
        row("admission_record", "乙", 2), row("admission_record", "甲", 1),
        dict(row("admission_record", "已删除", 1), is_deleted=True),
    ]
    draft = prepare(case)
    assert values(draft.render())["admission_dx"] == "甲\n乙"
    assert "已删除" not in str(draft.render())
    case.admission_sources.append(row("admission_record", "明确诊断", 1, "入院诊断"))
    assert values(prepare(case).render())["admission_dx"] == "明确诊断"
    case.documents[0]["document_status"] = "作废"
    assert values(prepare(case).render())["admission_dx"] == "首程诊断"
    case.admission_sources.clear()
    case.diagnoses[1]["diagnosis_type"] = "初步诊断"
    assert values(prepare(case).render())["admission_dx"] == "合成丙"


def test_discharge_advice_window_and_target_isolation(case):
    case.documents[3]["content"] = "病情好转。完善出院小结，出院后1周门诊复诊。"
    case.documents.extend([
        doc("daily_course_record", 4, "离院后返院拆线。"),
        doc("daily_course_record", 5, "出院记录：摘录。出院后泄漏甲。"),
        doc("daily_course_record", 6, "既往出院后复诊。"),
        dict(doc("daily_course_record", 6, "出院后泄漏乙。"), record_time="2026-02-06 11:01"),
        dict(doc("daily_course_record", 6, "出院后泄漏丙。"), document_title="出院小结"),
    ])
    result = prepare(case).render()
    assert values(result)["advice"] == "离院后返院拆线。\n出院后1周门诊复诊。"
    assert values(result)["condition"] == "病情好转。"
    assert "泄漏" not in str(result)
    assert any("截止时点后" in w for w in result["warnings"])


def test_pending_diagnosis_does_not_authorize_export(case, monkeypatch):
    case.registration.pop("discharge_datetime")
    case.diagnoses = [case.diagnoses[1]]
    draft = prepare(case)
    body = values(draft.render())
    body.update(advice="合成随访。", condition="合成好转。")
    assert not draft.check(body)
    request = api.Check(**KEY, values=body, version=draft.meta["version"], medication_decision="verify")
    result = api.preflight(draft, request, "actor")
    assert result["pending"] == ["discharge_dx"] and not result["issues"]
    monkeypatch.setattr(api, "_read", lambda *args: (case, draft, True))
    review = api.Review(**request.model_dump(), confirmed=True, check_id=result["check_id"],
                        acknowledged=list(result["tasks"]))
    rejected = api.review(None, api.Response(), review, {"id": "actor"})["data"]
    assert rejected["issues"] and "output" not in rejected
    assert not draft.pending_fields({**body, "discharge_dx": "医生核定"})
    case.registration["discharge_datetime"] = "2026-02-06 11:00"
    assert "出院诊断缺失或含占位符" in prepare(case).check(body)


def test_medication_contradictions_and_quantity(case):
    from app.services.discharge_record_gen.verification import medication_issues

    rx = values(prepare(case).render())["medication"]
    assert medication_issues("无出院带药。", rx, False)[0]
    assert medication_issues("合成药，规格10mg×20片，每次2mg，口服，每日一次。", rx, False) == ([], [])
    assert len(medication_issues("合成药每次3mg，外用，每日两次。", rx, False)[1]) == 3
    assert not medication_issues("患者拒绝检查。", rx, False)[0]
    assert medication_issues("如有异常停药。", rx, False)[1]
    assert medication_issues("院外继续口服。", "", True)[1]
    assert medication_issues("出院带药：合成药。", "", True)[0]
    assert medication_issues("出院带药：无。", "", True) == ([], [])


@pytest.mark.parametrize("model", ["qwen4-35b-a3b", "qwen3.8-flash"])
def test_qwen_constrained_writing(case, monkeypatch, model):
    from app.services.discharge_record_gen import qwen

    case.documents[1]["content"] = "模拟对象未给予合成药3mg治疗。"
    draft = prepare(case)
    ids = {f["section"]: i for i, f in enumerate(draft.facts) if not f["event"]}
    calls = []

    class Client:
        async def generate(self, prompt, **opts):
            calls.append(prompt)
            assert not any(s in prompt for s in (*KEY.values(), "模拟对象", "合成", "发热", "3mg", "泄漏"))
            assert "未给予§治疗。" in prompt and "复查。" not in prompt
            assert not opts["enable_thinking"] and not opts["allow_length_retry"]
            result = dict(entry=[ids["entry"]], course=[ids["course"], ids["course"], 9999],
                          opinions=[-1],
                          edits=[[ids["entry"], "§。"], [ids["course"], "§予§治疗。"],
                                 [ids["advice"], "出院后停药。"]])
            return dict(model=model, choices=[dict(finish_reason="stop", message=dict(content=json.dumps(result)))])

    monkeypatch.setattr(qwen, "_client", lambda m: Client() if m == model else None)
    data = asyncio.run(qwen.compose_qwen(case, draft, model))
    assert len(calls) == 1 and data["generation"]["model"] == model
    assert data["generation"]["rewritten"] == 1 and data["generation"]["rejected"] == 5
    entry = next(f for f in data["fields"] if f["key"] == "entry")
    assert entry["ai_written"] and entry["evidence"][0]["quote"] == "主诉：发热2天。"
    assert values(data) == {**values(draft.render()), "entry": "发热2天。"}
    assert data["generation"]["local_sections"] == ["出院情况"]
    assert data["version"] == prepare(case).meta["version"]
    assert draft.check(values(data)) == []


@pytest.mark.parametrize("failure", ["mock", "model", "length", "invalid", "identity", "busy"])
def test_qwen_no_false_success(case, monkeypatch, failure):
    from app.services.discharge_record_gen import qwen

    model = "qwen3.8-flash"
    calls = []

    class Client:
        async def generate(self, prompt, **opts):
            calls.append(True)
            return dict(model="other" if failure == "model" else model, _mock=failure == "mock",
                        choices=[dict(finish_reason="length" if failure == "length" else "stop",
                                      message=dict(content=json.dumps({"entry": [False if failure == "invalid" else 0]})))])

    monkeypatch.setattr(qwen, "_client", lambda m: Client())
    if failure == "identity":
        case.registration.pop("name")
    if failure == "busy":
        monkeypatch.setattr(qwen, "_SLOT", type("Busy", (), {"acquire": lambda self, blocking: False})())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(qwen.compose_qwen(case, prepare(case), model))
    assert exc.value.status_code == {"busy": 429, "identity": 409}.get(failure, 502)
    assert len(calls) == (0 if failure in {"busy", "identity"} else 1)


def test_api_scope_recheck_and_exports(case, monkeypatch):
    monkeypatch.delenv("MEDQC_DISCHARGE_PROVIDER", raising=False)
    user = dict(id="actor", roles=["doctor"], institute_id=KEY["institute_id"])
    scope = policy.DoctorCaseScope("UNIT-A", "模拟科", "合成账号", (tuple(KEY.values()),))
    monkeypatch.setattr(policy, "resolve_doctor_case_scope", lambda uid: scope)
    reads = []
    monkeypatch.setattr(api, "load_material", lambda ref: reads.append(ref) or case)

    async def authorize(request: Request):
        await policy.enforce_doctor_case_access(request, user)

    app = FastAPI(dependencies=[Depends(authorize)])
    app.dependency_overrides[api.get_current_user] = lambda: user
    app.include_router(api.router)
    client = TestClient(app)
    base = "/api/v1/discharge-records/"
    assert client.post(base + "generate", json={**KEY, "patient_id": "other"}).status_code == 403
    assert client.post(base + "generate", json={**KEY, "patient_id": " "}).status_code == 422
    assert client.post(base + "generate", json={**KEY, "model": "other"}).status_code == 422
    assert client.post(base + "generate", json={**KEY, "model": "qwen3.8-flash", "patient_id": "other"}).status_code == 403
    assert not reads
    response = client.post(base + "generate", json=KEY)
    assert response.headers["cache-control"] == "no-store"
    data = response.json()["data"]
    assert reads == [KEY] and data["can_review"]
    body = {**KEY, "version": data["version"], "values": values(data), "medication_decision": "verify"}
    assert client.post(base + "generate", json={**KEY, "model": "qwen3.8-flash"}).status_code == 503
    assert client.post(base + "check", json={**body, "model": "qwen3.8-flash"}).status_code == 422
    check = client.post(base + "check", json=body).json()["data"]
    assert not check["issues"] and "approval" in check["tasks"]
    request = {**body, "confirmed": True, "acknowledged": list(check["tasks"]), "check_id": check["check_id"]}
    assert client.post(base + "review", json={**request, "acknowledged": []}).json()["data"]["issues"]
    changed = {**values(data), "advice": "原医嘱已调整，门诊随访。"}
    assert client.post(base + "review", json={**request, "values": changed}).status_code == 409
    conflict = {**values(data), "advice": "患者拒绝出院带药。"}
    assert client.post(base + "check", json={**body, "values": conflict}).json()["data"]["issues"]
    assert client.post(base + "check", json={**body, "patient_id": "other"}).status_code == 403
    assert client.post(base + "review", json={**request, "confirmed": False}).status_code == 422
    result = client.post(base + "review", json=request).json()["data"]["output"]
    assert NOTICE in result["text"] and "泄漏" not in result["text"]
    assert b64decode(result["pdf"]).startswith(b"%PDF")
    assert NOTICE in Document(BytesIO(b64decode(result["docx"]))).paragraphs[1].text
    case.diagnoses[0]["diagnosis_name"] = "已变更"
    assert client.post(base + "review", json=request).status_code == 409
    user["roles"] = ["admin"]
    assert client.post(base + "review", json=request).status_code == 403
    assert client.post(base + "check", json=body).status_code == 403
    assert client.post(base + "generate", json={**KEY, "institute_id": "OTHER"}).status_code == 403


def test_current_material_sqlite(monkeypatch):
    """跨患者同就诊号，走真实当前文书装配和正式处方读取，不使用旧 bundle。"""
    from sqlalchemy import create_engine, text
    from app.services import clinical_sources
    from app.services.bundles import assembly
    from app.services.discharge_record_gen.sources import load_material

    engine = create_engine("sqlite://")
    monkeypatch.setattr(assembly, "engine", engine)
    monkeypatch.setattr(assembly, "DB_SCHEMA_MODE", "split")
    tables = {
        "inpat_registration": {"admission_datetime": "2026-01-01 10:00", "discharge_datetime": "2026-01-04 11:00"},
        "diagnosis": {"diagnosis_name": "合成诊断", "diagnosis_type": "出院诊断", "diagnosis_no": "1"},
        "daily_course_record": {"document_id": "c1", "record_time": "2026-01-02 10:00", "record_content": "接受合成治疗。"},
        "inpat_prescription": {"prescription_id": "rx", "order_type": "出院带药", "order_status": "执行",
                               "prescribed_time": "2026-01-04 08:00", "reviewed_time": "2026-01-04 09:00"},
        "inpat_prescription_item": {"prescription_id": "rx", "prescription_item_id": "item", "generic_name": "合成药", "single_dose": "3",
                                    "single_dose_unit": "mg", "drug_apply_method": "口服", "drug_frequency": "每日一次"},
    }
    with engine.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        for name, row in tables.items():
            fields = [*KEY, *row]
            conn.execute(text(f"CREATE TABLE cdm.{name} ({','.join(fields)})"))
            sql = text(f"INSERT INTO cdm.{name} VALUES ({','.join(':' + k for k in fields)})")
            conn.execute(sql, {**KEY, **row})
            conn.execute(sql, {**KEY, **row, "patient_id": "other"})
    with assembly.clinical_connection.selected(clinical_sources.legacy_snapshot()):
        material = load_material(KEY)
    assert len(material.diagnoses) == 1
    assert material.prescriptions["total_items"] == 1
    texts = values(prepare(material).render())
    assert texts["discharge_dx"] == "合成诊断"
    assert texts["medication"] == "合成药，3 mg，口服，每日一次"
    assert "接受合成治疗。" in texts["course"]


def test_discharge_uses_clinical_selection(monkeypatch):
    from app.services import clinical_sources as sources

    monkeypatch.setattr(sources, "configuration", lambda: sources.SourceSettings())
    monkeypatch.setattr(sources, "snapshot", lambda settings, source: {"id": source, "binding": "test"})
    for action in ("generate", "check", "review"):
        request = Request({"type": "http", "method": "POST", "path": "/api/v1/discharge-records/" + action,
                           "headers": [(b"x-clinical-source", b"independent_cdm")], "query_string": b""})
        sources.prepare_request(request)
        assert request.state.clinical_source["id"] == "independent_cdm"


def test_held_versions_excluded_and_coded_death_blocks(case):
    case.documents.extend([
        dict(doc("daily_course_record", 3, "给予未采用治疗。"), material_selected=False),
        dict(doc("daily_course_record", 3, "给予冲突版本治疗。"), material_rule_usable=False),
        dict(doc("daily_course_record", 3, "给予未核实时刻治疗。"), record_time_source="source_submit_time"),
    ])
    texts = values(prepare(case).render())
    assert all(word not in texts["course"] for word in ["未采用", "冲突版本", "未核实时刻"])
    case.diagnoses[2]["discharge_condition"] = "4"
    with pytest.raises(HTTPException, match="死亡"):
        prepare(case)


def test_no_copy_no_false_followup_and_missing_rx(case):
    case.documents[0]["content"] = "主诉：" + "合成内容" * 30 + "。"
    case.prescriptions = {"availability_status": "empty", "_draft_rows": ([], [])}
    case.diagnoses[2]["diagnosis_name"] = "合成恶性肿瘤"
    draft = prepare(case)
    data = draft.render()
    assert data["deadline"] == "2026-02-07 11:00:00"
    assert any("复制" in msg for msg in data["reminders"])
    text = {**values(data), "entry": "人工核对主诉", "medication": "无出院带药"}
    assert draft.check({**text, "advice": "治疗后第2次复诊"})
    assert not draft.check({**text, "advice": "2周后门诊复诊确定治疗安排。"})


def test_selector_rejects_invalid_ids_and_privacy_failures(case, monkeypatch):
    from app.services.discharge_record_gen import selector

    class Selector:
        async def generate(self, prompt, **kwargs):
            return {"content": '{"ids":[99999]}'}

    draft = prepare(case)
    assert asyncio.run(select_facts(case, draft, Selector))[0] is None

    def reject(*args):
        raise selector.PatientPrivacyViolation("blocked")

    monkeypatch.setattr(selector, "assert_no_known_identity", reject)
    assert "阻止外发" in asyncio.run(select_facts(case, draft, Selector))[1]

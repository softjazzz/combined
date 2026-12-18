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
def test_qwen_flash_c_baseline_and_schema(case, monkeypatch, model):
    from app.services.discharge_record_gen import qwen

    case.registration.update(
        contact_name="模拟家属",
        phone="13800138000",
        id_card_no="510521198001011234",
        currentaddress="某市某区人民路88号",
        hospital_name="星光县人民医院",
    )
    case.documents[0].update(
        chief_complaint="发热2天",
        history_of_present_illness="入院前2天于2026-01-30 08:30出现发热，由模拟家属陪同就诊于星光县人民医院。",
        specialist_examination="肌力4/5级，疼痛评分3/10，口服1/2片后略缓解，白细胞10-12×10^9/L，第1-2日复查，编码Q21.0/L20。",
    )
    case.documents[1].update(
        content="模拟对象未给予合成药3mg治疗，主治医师：张伟查房，上级医师同意观察。",
        surgeon="张伟",
    )
    case.documents[3]["content"] = "完善出院记录，病情好转，同意出院。出院后1周门诊复查，不适及时至当地医院就诊。"
    draft = prepare(case)
    calls = []

    class Client:
        async def generate(self, prompt, **opts):
            calls.append((prompt, opts))
            # 严禁外发任何已知身份、具名医院、医护姓名、绝对日期或目标出院文书内容
            assert not any(
                s in prompt
                for s in (
                    *KEY.values(),
                    "模拟对象",
                    "模拟家属",
                    "13800138000",
                    "510521198001011234",
                    "星光县人民医院",
                    "张伟",
                    "2026-01-30",
                    "2026-02-01",
                    "泄漏",
                )
            )
            # 完整保留医学语义、计量单位、临床比值/区间/编码、专科检查与相对住院日
            for expected in (
                "必录专项事件摘要卡",
                "D1",
                "D3",
                "3mg",
                "肌力4/5级",
                "疼痛评分3/10",
                "口服1/2片",
                "10-12×10^9/L",
                "第1-2日",
                "Q21.0/L20",
                "上级医师同意观察",
                "出院后1周门诊复查",
            ):
                assert expected in prompt
            assert opts["enable_thinking"] is False
            assert opts["temperature"] == 0.0
            assert opts["allow_length_retry"] is False
            rf = opts["response_format"]
            assert rf["type"] == "json_schema"
            assert rf["json_schema"]["strict"] is True
            assert rf["json_schema"]["schema"]["additionalProperties"] is False
            assert set(rf["json_schema"]["schema"]["required"]) == {"entry", "course", "condition", "advice"}
            result = {
                "entry": "因发热2天入院，专科检查肌力4/5级。",
                "course": "入院后予对症支持治疗，住院第3天行合成手术，术后恢复平稳，必要时转上级医院随诊。",
                "condition": "目前病情好转，生命体征平稳，家属签名确认知情。",
                "advice": "1. 出院后1周门诊复查。2. 不适及时至当地医院就诊。",
            }
            return dict(
                model=model,
                choices=[dict(finish_reason="stop", message=dict(content=json.dumps(result, ensure_ascii=False)))],
            )

    monkeypatch.setattr(qwen, "_client", lambda m: Client() if m == model else None)
    data = asyncio.run(qwen.compose_qwen(case, draft, model))
    assert len(calls) == 1
    gen = data["generation"]
    assert gen["model"] == model
    assert gen["pipeline"] == "flash_c"
    assert gen["advice_blocked"] is False
    assert gen["selected"] == 0 and gen["rewritten"] == 0 and gen["rejected"] == 0
    assert gen["event_summary"] == {"total": 1, "covered": 1, "ambiguous": 0, "missing": 0, "conflict": 0}
    assert set(gen["local_sections"]) == {"入院诊断", "出院诊断", "出院带药"}
    assert data["verification"]["advice_admission"]["admitted"] is True
    assert data["verification"]["advice_admission"]["candidate_count"] == 1
    assert data["verification"]["event_timeline"][0]["status"] == "covered"
    assert len(data["verification"]["document_index"]) == 4
    assert data["version"] == prepare(case).meta["version"]
    rendered_values = values(data)
    assert rendered_values["admission_dx"] == "合成丙"
    assert rendered_values["discharge_dx"] == "合成甲\n合成乙"
    assert rendered_values["medication"] == "合成药，2 mg，口服，每日一次"
    assert rendered_values["course"].startswith("入院后予对症支持治疗")
    assert rendered_values["advice"] == "1. 出院后1周门诊复查。2. 不适及时至当地医院就诊。"
    # 独立后置质控不再强制字面原句，自然段相对日覆盖即可通过 check()
    assert draft.check(rendered_values) == []


@pytest.mark.parametrize("failure", ["mock", "model", "length", "invalid", "identity", "busy", "output_privacy"])
def test_qwen_no_false_success(case, monkeypatch, failure):
    from app.services.discharge_record_gen import qwen

    model = "qwen3.8-flash"
    calls = []

    class Client:
        async def generate(self, prompt, **opts):
            calls.append(True)
            if failure == "output_privacy":
                payload = {
                    "entry": "患者2026-02-01入院，转自成都市第一人民医院。",
                    "course": "住院第3天行合成手术。",
                    "condition": "好转。",
                    "advice": "1周后复查。",
                }
            elif failure == "invalid":
                payload = {"entry": "ok", "course": "ok", "condition": "ok", "advice": "ok", "extra": "bad"}
            else:
                payload = {"entry": "ok", "course": "ok", "condition": "ok", "advice": "ok"}
            return dict(
                model="other" if failure == "model" else model,
                _mock=failure == "mock",
                choices=[
                    dict(
                        finish_reason="length" if failure == "length" else "stop",
                        message=dict(content=json.dumps(payload, ensure_ascii=False)),
                    )
                ],
            )

    monkeypatch.setattr(qwen, "_client", lambda m: Client())
    if failure == "identity":
        case.registration.pop("name")
    if failure == "busy":
        monkeypatch.setattr(qwen, "_SLOT", type("Busy", (), {"acquire": lambda self, blocking: False})())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(qwen.compose_qwen(case, prepare(case), model))
    assert exc.value.status_code == {"busy": 429, "identity": 409, "output_privacy": 409}.get(failure, 502)
    assert len(calls) == (0 if failure in {"busy", "identity"} else 1)


def test_flash_c_output_privacy_s13_boundaries():
    from app.services.discharge_record_gen.privacy import (
        PatientPrivacyViolation,
        assert_safe_model_output,
        inspect_model_output_privacy,
    )

    identities = ("UNIT-A", "PAT-1234", "VIS-4567", "模拟对象")
    staff_names = ("张伟", "李敏")

    # S13 同类合法临床泛称、无姓名签名、临床比值/区间/高值检验/ICD 编码全部放行
    safe_doc = {
        "entry": "因发热2天入院，肌力4/5级，疼痛评分3/10，血压120/80mmHg，编码Q21.0/L20。",
        "course": (
            "第1-2日白细胞10-12×10^9/L，血小板350000/L，HBV-DNA 120000 IU/mL，"
            "予镇痛、镇静及镇咳对症处理，口服1/2片。外院曾行检查，本院及我院综合评估后建议必要时转上级医院或专科医院。"
        ),
        "condition": "患者及家属签名确认并签署知情同意书，签字确认自动出院。",
        "advice": "不适及时至当地医院、附近医院、基层医院、社区医院或县级医院综合医院门诊复诊。",
    }
    assert inspect_model_output_privacy(safe_doc, identities=identities, staff_names=staff_names) == []
    assert_safe_model_output(safe_doc, identities=identities, staff_names=staff_names)

    # 真实 PHI、已知姓名/医护名、绝对日期、具名医院、带标签身份/签名、证件电话邮箱、裸长号必须严格拦截
    blocked_cases = [
        ("模拟对象好转出院。", "known_identity"),
        ("由张伟主刀完成手术。", "known_staff_name"),
        ("2026-02-03行合成手术。", "absolute_date"),
        ("2026年2月3日复查提示好转。", "absolute_date"),
        ("身份证510521198001011234。", "id_card"),
        ("联系电话13800138000。", "phone_number"),
        ("联系邮箱test@example.com。", "email"),
        ("住院号：20260001。", "labelled_identity"),
        ("病案号：123456。", "labelled_identity"),
        ("医师签名：王五。", "clinician_signature"),
        ("审核人：赵六。", "clinician_signature"),
        ("转至泸县人民医院继续治疗。", "specific_hospital_name"),
        ("建议至四川大学华西医院复诊。", "specific_hospital_name"),
        ("于青龙镇中心卫生院首诊。", "specific_hospital_name"),
        ("转至成都市综合医院。", "specific_hospital_name"),
        ("标本编号2026020399。", "long_identifier"),
        ("患者[已脱敏]一般情况好。", "redaction_placeholder"),
        ("由[隐去]完成手术。", "redaction_placeholder"),
        ("曾于[医疗机构]就诊，[日期已脱敏]复查正常。", "redaction_placeholder"),
        ("姓名：[患者姓名已脱敏]。", "redaction_placeholder"),
        ("于8月3日行手术治疗。", "absolute_date"),
        ("模\u200b拟\u200b对象好转出院。", "known_identity"),
        ("2026\u200b-02-03行手术治疗。", "absolute_date"),
    ]
    for bad_text, expected_rule in blocked_cases:
        bad_doc = {**safe_doc, "course": bad_text}
        rules = inspect_model_output_privacy(bad_doc, identities=identities, staff_names=staff_names)
        assert expected_rule in rules, f"expected {expected_rule} for {bad_text!r}, got {rules}"
        with pytest.raises(PatientPrivacyViolation):
            assert_safe_model_output(bad_doc, identities=identities, staff_names=staff_names)


def test_flash_c_advice_admission_gate_blocks_without_candidates(case, monkeypatch):
    from app.services.discharge_record_gen import qwen

    # 移除末期医嘱线索，仅保留病情好转与同意出院
    case.documents[3]["content"] = "病情好转，同意出院。"
    draft = prepare(case)
    assert draft.meta["verification"]["advice_admission"]["admitted"] is False
    assert draft.meta["verification"]["advice_admission"]["candidate_count"] == 0

    class Client:
        async def generate(self, prompt, **opts):
            result = {
                "entry": "因发热2天入院。",
                "course": "住院第3天行合成手术，术后恢复可。",
                "condition": "病情好转。",
                "advice": "1. 注意休息，清淡饮食。2. 1周后门诊复查。",
            }
            return dict(
                model="qwen3.8-flash",
                choices=[dict(finish_reason="stop", message=dict(content=json.dumps(result, ensure_ascii=False)))],
            )

    monkeypatch.setattr(qwen, "_client", lambda m: Client())
    data = asyncio.run(qwen.compose_qwen(case, draft, "qwen3.8-flash"))
    assert data["generation"]["advice_blocked"] is True
    assert data["verification"]["advice_admission"]["admitted"] is False
    assert "拦截" in data["verification"]["advice_admission"]["reason"]
    advice_field = next(f for f in data["fields"] if f["key"] == "advice")
    assert advice_field["text"] == ""
    assert not advice_field.get("ai_written")
    assert advice_field["evidence"] == []


def test_event_timeline_matching_and_doctor_recheck_flow(case):
    from app.services.discharge_record_gen.verification import preflight

    draft = prepare(case)
    base_values = values(draft.render())

    # 1. 同句绝对日期（YYYY-MM-DD / M月D日 / M-D）与相对住院日（住院第N天 / 第N天 / DN）均判定 covered
    for course_text in (
        "2026-02-03 在全麻下行合成手术，术后恢复平稳。",
        "2月3日行合成手术，过程顺利。",
        "2-3行合成手术，术程顺利。",
        "住院第3天行合成手术，术后无发热。",
        "第3天施行合成手术。",
        "D3行合成手术。",
        # 2. 同段相对日覆盖（事件句无自携带日期，但所在段落仅含单一目标日）
        "住院第3天完成术前评估。行合成手术，术程顺利。",
    ):
        req = api.Check(**KEY, version=draft.meta["version"], values={**base_values, "course": course_text},
                        medication_decision="verify")
        checked = preflight(draft, req, "doctor")
        assert checked["issues"] == [], f"unexpected issues for {course_text}: {checked['issues']}"
        assert checked["event_timeline"][0]["status"] == "covered", course_text
        assert not any(k.startswith("event_") for k in checked["tasks"])

    # 3. 多日期歧义（同句区间/多日、同段多日）-> ambiguous，进入 tasks 定向核对而不阻断 issues
    for ambiguous_course in (
        "住院第2天、第3天期间行合成手术。",
        "住院第2-3天行合成手术。",
        "住院第2天完善术前检查。住院第3天病情平稳。期间行合成手术。",
    ):
        req = api.Check(**KEY, version=draft.meta["version"], values={**base_values, "course": ambiguous_course},
                        medication_decision="verify")
        checked = preflight(draft, req, "doctor")
        assert checked["issues"] == []
        assert checked["event_timeline"][0]["status"] == "ambiguous", ambiguous_course
        assert any(k.startswith("event_") for k in checked["tasks"])

    # 4. 漏项拦截 -> missing，阻断 check() 与 preflight()；医生补写后复检立即转绿
    missing_req = api.Check(**KEY, version=draft.meta["version"], values={**base_values, "course": "入院后予抗感染治疗，症状缓解。"},
                            medication_decision="verify")
    missing_checked = preflight(draft, missing_req, "doctor")
    assert missing_checked["event_timeline"][0]["status"] == "missing"
    assert any("手术" in msg for msg in missing_checked["issues"])

    fixed_course = "入院后予抗感染治疗，症状缓解。\n2026-02-03（住院第3天）手术：手术名称：合成手术。"
    fixed_req = api.Check(**KEY, version=draft.meta["version"], values={**base_values, "course": fixed_course},
                          medication_decision="verify")
    fixed_checked = preflight(draft, fixed_req, "doctor")
    assert fixed_checked["event_timeline"][0]["status"] == "covered"
    assert fixed_checked["issues"] == []

    # 5. 同类多次专项事件（D3 + D5 手术）：仅覆盖 D3 时 D5 必须判 missing
    case.documents.append(doc("surgery_record", 5, "手术名称：二次合成手术。"))
    multi_draft = prepare(case)
    multi_req = api.Check(
        **KEY,
        version=multi_draft.meta["version"],
        values={**base_values, "course": "住院第3天行合成手术，术后恢复可。"},
        medication_decision="verify",
    )
    multi_checked = preflight(multi_draft, multi_req, "doctor")
    statuses = [item["status"] for item in multi_checked["event_timeline"]]
    assert statuses == ["covered", "missing"]
    assert any("住院第5天" in msg for msg in multi_checked["issues"])


def test_document_index_and_long_course_compaction(case):
    from app.services.discharge_record_gen.privacy import collect_discharge_identities
    from app.services.discharge_record_gen.qwen import build_flash_c_payload

    long_content = (
        "姓名：模拟对象\n住院号：20260001\n身份证：510521198001011234\n"
        "主诉：发热2天。" + "详细病史记录" * 30
    )
    case.documents[0]["content"] = long_content
    draft = prepare(case)
    rendered = draft.render()
    index = rendered["verification"]["document_index"]
    # 仅包含有效在窗非目标文书（入院、病程、手术、查房共 4 份，排除 5 份目标/作废/超窗文书）
    assert len(index) == 4
    assert all("泄漏" not in item["excerpt"] for item in index)
    assert all(len(item["excerpt"]) <= 120 for item in index)
    assert index[0]["excerpt"].startswith("主诉：发热2天。")
    assert all(w not in index[0]["excerpt"] for w in ("模拟对象", "20260001", "510521198001011234"))
    assert index[0]["excerpt"].endswith("…")
    assert [(item["day"], item["category"]) for item in index] == [
        (1, "入院"), (2, "病程"), (3, "手术"), (6, "查房"),
    ]

    # 构造超长病程验证预算压缩：保留 D1、专项事件与末期文书，过滤早期正常常规检验
    for idx in range(120):
        case.documents.append(dict(
            doc("labtest_item_report", 2, f"常规检验项{idx} 结果 正常"),
            document_id=f"lab-{idx}",
            item_name=f"常规项{idx}",
            result="正常",
            abnormal_indicator="正常",
        ))
        case.documents.append(dict(
            doc("daily_course_record", 2, f"一般情况可，继续观察治疗第{idx}次记录。" + "维持目前方案。" * 35),
            document_id=f"course-long-{idx}",
        ))
    long_draft = prepare(case)
    names, identities, staff = collect_discharge_identities(case)
    payload = build_flash_c_payload(
        case, long_draft, identities=identities, patient_names=names, staff_names=staff,
    )
    assert "D1" in payload["病历材料"]
    assert "D3" in payload["病历材料"] and "手术" in payload["病历材料"]["D3"]
    assert "D6" in payload["病历材料"] and "查房" in payload["病历材料"]["D6"]
    assert "检验" not in payload["病历材料"].get("D2", {})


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
    assert check["event_timeline"] and check["event_timeline"][0]["status"] == "covered"
    assert data["verification"]["advice_admission"]["admitted"] is True
    assert len(data["verification"]["document_index"]) == 4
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


def test_privacy_unstructured_clinician_and_hospital_final_request(case, monkeypatch):
    """P1-1：非结构化姓名+职称、无冒号签名、具名医院必须在最终请求体中脱敏或拦截，同时保留合法泛称。"""
    from app.services.discharge_record_gen import qwen
    from app.services.discharge_record_gen.privacy import (
        assert_safe_model_request,
        collect_discharge_identities,
        inspect_model_output_privacy,
    )
    from app.services.luxian_0609.llm_prompt_privacy import PatientPrivacyViolation
    from app.services.luxian_0609.privacy_request_scope import (
        luxian_0609_case_identity_scope,
        protect_current_payload,
    )

    case.documents[1]["content"] = (
        "今日顾星澜主任医师查房，医师 林晚舟记录。曾在星桥安康医院就诊。"
        "上级医师同意观察，建议必要时至当地医院或上级医院复诊，家属签名确认并签署知情同意书。"
    )
    draft = prepare(case)
    _, identities, staff_names = collect_discharge_identities(case)
    coords = (KEY["institute_id"], KEY["patient_id"], KEY["visit_id"])
    captured_payloads = []

    class Client:
        async def generate(self, prompt, **opts):
            final_request = protect_current_payload(
                {
                    "model": "qwen3.8-flash",
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": opts.get("response_format"),
                }
            )
            captured_payloads.append(final_request)
            result = {
                "entry": "因发热2天入院。",
                "course": "住院第3天行合成手术，术后恢复平稳，必要时转上级医院随诊。",
                "condition": "病情好转，家属签名确认并签署知情同意书。",
                "advice": "出院后1周门诊复查。",
            }
            return dict(
                model="qwen3.8-flash",
                choices=[dict(finish_reason="stop", message=dict(content=json.dumps(result, ensure_ascii=False)))],
            )

    monkeypatch.setattr(qwen, "_client", lambda m: Client())
    data = asyncio.run(qwen.compose_qwen(case, draft, "qwen3.8-flash"))
    assert data["generation"]["pipeline"] == "flash_c"
    assert len(captured_payloads) == 1
    sent_text = json.dumps(captured_payloads[0], ensure_ascii=False)
    for leaked in ("顾星澜", "林晚舟", "星桥安康医院"):
        assert leaked not in sent_text
    for preserved in ("上级医师", "当地医院", "上级医院", "家属签名", "签署知情同意书"):
        assert preserved in sent_text

    # 出站请求门禁对未脱敏的非结构化姓名+职称、无冒号签名、具名医院必须直接 fail-closed 拦截
    with luxian_0609_case_identity_scope(case_coordinates=coords, identity_provider=lambda: identities):
        for unsafe_text in (
            "今日顾星澜主任医师查房。",
            "曾在星桥安康医院就诊。",
            "签名 林晚舟",
        ):
            with pytest.raises(PatientPrivacyViolation):
                assert_safe_model_request(
                    {"messages": [{"role": "user", "content": unsafe_text}]},
                    identities,
                    staff_names=staff_names,
                )

    # 输出门禁同样拦截非结构化医师姓名与具名医院
    for bad_text, expected_rule in (
        ("今日顾星澜主任医师查房。", "clinician_signature"),
        ("曾在星桥安康医院就诊。", "specific_hospital_name"),
        ("医师 林晚舟核对。", "clinician_signature"),
    ):
        rules = inspect_model_output_privacy(
            {"entry": "ok", "course": bad_text, "condition": "ok", "advice": "ok"},
            identities=identities,
            staff_names=staff_names,
        )
        assert expected_rule in rules


def test_material_change_invalidates_version_check_and_review(case, monkeypatch):
    """P1-2：有效正文后段或结构化入院字段变更必须使 version、/check 与 /review 返回 409，无关目标/作废文书变更不影响。"""
    monkeypatch.delenv("MEDQC_DISCHARGE_PROVIDER", raising=False)
    case.documents[0]["history_of_present_illness"] = "发热2天，伴轻度乏力。"
    case.documents[0]["chief_complaint"] = "发热2天"
    case.documents[1]["content"] = "合成观察。" * 31 + "左侧轻度压痛。接受治疗后体温37.1℃。"

    user = dict(id="actor", roles=["doctor"], institute_id=KEY["institute_id"])
    scope = policy.DoctorCaseScope("UNIT-A", "模拟科", "合成账号", (tuple(KEY.values()),))
    monkeypatch.setattr(policy, "resolve_doctor_case_scope", lambda uid: scope)
    monkeypatch.setattr(api, "load_material", lambda ref: case)

    async def authorize(request: Request):
        await policy.enforce_doctor_case_access(request, user)

    app = FastAPI(dependencies=[Depends(authorize)])
    app.dependency_overrides[api.get_current_user] = lambda: user
    app.include_router(api.router)
    client = TestClient(app)
    base = "/api/v1/discharge-records/"

    generated = client.post(base + "generate", json=KEY).json()["data"]
    old_version = generated["version"]
    check_body = {**KEY, "version": old_version, "values": values(generated), "medication_decision": "verify"}
    checked = client.post(base + "check", json=check_body)
    assert checked.status_code == 200
    check_data = checked.json()["data"]
    review_body = {
        **check_body,
        "confirmed": True,
        "acknowledged": list(check_data["tasks"]),
        "check_id": check_data["check_id"],
    }

    # 修改无关的目标出院记录与作废文书不得改变 version
    case.documents[4]["content"] = "原出院记录变更不应影响版本。"
    case.documents[7]["content"] = "作废文书变更不应影响版本。"
    assert prepare(case).meta["version"] == old_version
    assert client.post(base + "check", json=check_body).status_code == 200

    # 修改普通病程超过前 120 字的内容（左侧 -> 右侧），version 必须变化，/check 与 /review 返回 409
    case.documents[1]["content"] = "合成观察。" * 31 + "右侧轻度压痛。接受治疗后体温37.1℃。"
    v_after_body = prepare(case).meta["version"]
    assert v_after_body != old_version
    assert client.post(base + "check", json=check_body).status_code == 409
    assert client.post(base + "review", json=review_body).status_code == 409

    # 重新生成后，修改结构化入院记录 history_of_present_illness，version 必须变化，/check 与 /review 返回 409
    gen2 = client.post(base + "generate", json=KEY).json()["data"]
    v2 = gen2["version"]
    check_body2 = {**KEY, "version": v2, "values": values(gen2), "medication_decision": "verify"}
    chk2 = client.post(base + "check", json=check_body2).json()["data"]
    review_body2 = {**check_body2, "confirmed": True, "acknowledged": list(chk2["tasks"]), "check_id": chk2["check_id"]}

    case.documents[0]["history_of_present_illness"] = "发热2天，伴明显寒战及咳嗽。"
    assert prepare(case).meta["version"] != v2
    assert client.post(base + "check", json=check_body2).status_code == 409
    assert client.post(base + "review", json=review_body2).status_code == 409


def test_event_timeline_blocks_negation_cancellation_and_non_hospital_days(case):
    """P1-3：专项事件必须阻断否定/取消冲突，区分住院日与术后日/周期，覆盖手术、抢救、输血正反例。"""
    from app.services.discharge_record_gen.verification import preflight

    draft = prepare(case)
    base_values = values(draft.render())

    # 手术事件（D3）：否定、取消、术后日否定均必须判 conflict 并阻断审核
    for bad_course in (
        "住院第3天未行手术。",
        "住院第3天原拟手术，后取消。",
        "术后第3天未行手术。",
    ):
        req = api.Check(**KEY, version=draft.meta["version"], values={**base_values, "course": bad_course},
                        medication_decision="verify")
        checked = preflight(draft, req, "doctor")
        assert checked["event_timeline"][0]["status"] == "conflict", bad_course
        assert checked["issues"], f"expected blocker for {bad_course}"

    # 仅计划/拟行、术后日或周期表述均不得判 covered，应进入定向核对任务
    for ambiguous_course in (
        "住院第3天拟行手术。",
        "术后第3天行合成手术。",
        "第1周期第3天行合成手术。",
    ):
        req = api.Check(**KEY, version=draft.meta["version"], values={**base_values, "course": ambiguous_course},
                        medication_decision="verify")
        checked = preflight(draft, req, "doctor")
        assert checked["event_timeline"][0]["status"] == "ambiguous", ambiguous_course
        assert any(k.startswith("event_") for k in checked["tasks"]), ambiguous_course

    # 正对照：明确已执行且仅术后并发症阴性，正常判 covered
    ok_req = api.Check(
        **KEY,
        version=draft.meta["version"],
        values={**base_values, "course": "住院第3天行合成手术，术后无发热。"},
        medication_decision="verify",
    )
    ok_checked = preflight(draft, ok_req, "doctor")
    assert ok_checked["event_timeline"][0]["status"] == "covered"
    assert ok_checked["issues"] == []

    # 抢救（D4）与输血（D5）正反例对照
    case.documents.extend([
        doc("rescue_record", 4, "突发室颤，立即行心肺复苏抢救成功。"),
        doc("bloodtrans_record", 5, "输注悬浮红细胞2U，过程顺利。"),
    ])
    rich_draft = prepare(case)
    rich_base = values(rich_draft.render())

    pos_course = (
        "住院第3天行合成手术，术后无发热。"
        "住院第4天行心肺复苏抢救成功，抢救后无再发室颤。"
        "住院第5天输注悬浮红细胞2U，未发生输血反应。"
    )
    pos_checked = preflight(
        rich_draft,
        api.Check(**KEY, version=rich_draft.meta["version"], values={**rich_base, "course": pos_course},
                  medication_decision="verify"),
        "doctor",
    )
    assert [item["status"] for item in pos_checked["event_timeline"]] == ["covered", "covered", "covered"]
    assert pos_checked["issues"] == []

    neg_course = (
        "住院第3天行合成手术。"
        "住院第4天未行抢救。"
        "住院第5天原拟输血，后取消。"
    )
    neg_checked = preflight(
        rich_draft,
        api.Check(**KEY, version=rich_draft.meta["version"], values={**rich_base, "course": neg_course},
                  medication_decision="verify"),
        "doctor",
    )
    assert [item["status"] for item in neg_checked["event_timeline"]] == ["covered", "conflict", "conflict"]
    assert any("抢救" in msg for msg in neg_checked["issues"])
    assert any("输血" in msg for msg in neg_checked["issues"])

    plan_course = (
        "住院第3天行合成手术。"
        "住院第4天准备抢救，待评估。"
        "住院第5天拟予输血。"
    )
    plan_checked = preflight(
        rich_draft,
        api.Check(**KEY, version=rich_draft.meta["version"], values={**rich_base, "course": plan_course},
                  medication_decision="verify"),
        "doctor",
    )
    assert [item["status"] for item in plan_checked["event_timeline"]] == ["covered", "ambiguous", "ambiguous"]
    assert len([k for k in plan_checked["tasks"] if k.startswith("event_")]) == 2


def test_advice_admission_filters_negated_and_verifies_items(case, monkeypatch):
    """P1-4：否定/取消医嘱不得获得准入；模型篡改复查周期或新增无依据项必须拦截，预检不得静默放行。"""
    from app.services.discharge_record_gen import qwen
    from app.services.discharge_record_gen.verification import preflight

    # 1. 原文明确“暂不安排出院后复诊”，不得计为医嘱候选，模型医嘱整栏拦截
    case.documents[3]["content"] = "病情好转，同意出院。暂不安排出院后复诊。"
    neg_draft = prepare(case)
    assert neg_draft.meta["verification"]["advice_admission"]["admitted"] is False
    assert neg_draft.meta["verification"]["advice_admission"]["candidate_count"] == 0

    # 2. 原文要求 1 周复查，模型篡改为 3 个月复查：生成阶段拦下，不进入草稿正文
    case.documents[3]["content"] = "病情好转，同意出院。出院后1周门诊复查。"
    draft = prepare(case)
    assert draft.meta["verification"]["advice_admission"]["admitted"] is True

    class TamperClient:
        advice_text = "出院后3个月复查。"

        async def generate(self, prompt, **opts):
            result = {
                "entry": "因发热2天入院。",
                "course": "住院第3天行合成手术，术后恢复平稳。",
                "condition": "病情好转。",
                "advice": self.advice_text,
            }
            return dict(
                model="qwen3.8-flash",
                choices=[dict(finish_reason="stop", message=dict(content=json.dumps(result, ensure_ascii=False)))],
            )

    monkeypatch.setattr(qwen, "_client", lambda m: TamperClient())
    tampered = asyncio.run(qwen.compose_qwen(case, draft, "qwen3.8-flash"))
    advice_field = next(f for f in tampered["fields"] if f["key"] == "advice")
    assert advice_field["text"] == ""
    assert tampered["generation"]["advice_blocked"] is True
    assert tampered["generation"]["rejected"] == 1
    unverified = tampered["verification"]["advice_admission"]["unverified_items"]
    assert len(unverified) == 1 and unverified[0]["status"] == "time_conflict"
    assert "3个月" in unverified[0]["reason"] and "1周" in unverified[0]["reason"]

    # 3. 混合输出：合法项“出院后1周门诊复查”放行，擅自新增的饮食项被拦截
    TamperClient.advice_text = "1. 出院后1周门诊复查。2. 注意低盐低脂饮食。"
    mixed = asyncio.run(qwen.compose_qwen(case, draft, "qwen3.8-flash"))
    mixed_advice = next(f for f in mixed["fields"] if f["key"] == "advice")["text"]
    assert "1周门诊复查" in mixed_advice and "低盐低脂" not in mixed_advice
    assert mixed["generation"]["rejected"] == 1
    assert mixed["verification"]["advice_admission"]["unverified_items"][0]["status"] == "unverified_rewrite"

    # 4. 预检阶段：直接提交篡改后的“出院后3个月复查。”不能零提示通过，必须产生定向核对任务；
    # 同时不永久阻断医生基于真实病历人工核实并确认后的审核能力。
    base_vals = values(draft.render())
    tampered_check = preflight(
        draft,
        api.Check(**KEY, version=draft.meta["version"], values={**base_vals, "advice": "出院后3个月复查。"},
                  medication_decision="verify"),
        "doctor",
    )
    assert any(k.startswith("advice_") and "3个月" in v and "1周" in v for k, v in tampered_check["tasks"].items())

    # 5. 正例：与原文一致的医嘱无冲突、无额外 advice 核对任务
    matched_check = preflight(
        draft,
        api.Check(**KEY, version=draft.meta["version"], values={**base_vals, "advice": "出院后1周门诊复查。"},
                  medication_decision="verify"),
        "doctor",
    )
    assert matched_check["issues"] == []
    assert not any(k.startswith("advice_") for k in matched_check["tasks"])


def test_single_pass_timeline_and_shared_local_assembly(case, monkeypatch):
    """Standards：单次预检/渲染仅计算一次事件时间线，且本地与模型路径共享权威字段装配口径。"""
    from app.services.discharge_record_gen import draft as draft_mod
    from app.services.discharge_record_gen import qwen
    from app.services.discharge_record_gen.verification import preflight

    call_count = 0
    real_eval = draft_mod.evaluate_event_timeline

    def counted_eval(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return real_eval(*args, **kwargs)

    monkeypatch.setattr(draft_mod, "evaluate_event_timeline", counted_eval)

    # 在院无正式出院诊断时，本地草稿与模型草稿均须对 discharge_dx 留空且未锁定
    case.registration.pop("discharge_datetime")
    case.diagnoses = [r for r in case.diagnoses if "出院" not in r["diagnosis_type"]]
    draft = prepare(case)

    call_count = 0
    local_rendered = draft.render()
    assert call_count == 1

    class OkClient:
        async def generate(self, prompt, **opts):
            result = {
                "entry": "因发热2天入院。",
                "course": "住院第3天行合成手术。",
                "condition": "目前病情好转。",
                "advice": "出院后1周门诊复查。",
            }
            return dict(
                model="qwen3.8-flash",
                choices=[dict(finish_reason="stop", message=dict(content=json.dumps(result, ensure_ascii=False)))],
            )

    monkeypatch.setattr(qwen, "_client", lambda m: OkClient())
    call_count = 0
    qwen_rendered = asyncio.run(qwen.compose_qwen(case, draft, "qwen3.8-flash"))
    assert call_count == 1

    for key in ("admission_dx", "discharge_dx", "medication"):
        local_f = next(f for f in local_rendered["fields"] if f["key"] == key)
        qwen_f = next(f for f in qwen_rendered["fields"] if f["key"] == key)
        assert (local_f["text"], local_f["locked"], local_f["source"]) == (
            qwen_f["text"], qwen_f["locked"], qwen_f["source"],
        )

    call_count = 0
    preflight(
        draft,
        api.Check(**KEY, version=draft.meta["version"], values=values(qwen_rendered), medication_decision="verify"),
        "doctor",
    )
    assert call_count == 1


def test_round2_privacy_whitespace_variants_and_numeric_preservation(case, monkeypatch):
    """二轮 P1-1：普通空格、全角空格、换行分隔的姓名+职称与具名医院须在最终请求脱敏并被出站门禁拦截，同时保留临床数值空格与泛称。"""
    from app.services.discharge_record_gen import qwen
    from app.services.discharge_record_gen.privacy import (
        assert_safe_model_request,
        collect_discharge_identities,
    )
    from app.services.luxian_0609.llm_prompt_privacy import PatientPrivacyViolation
    from app.services.luxian_0609.privacy_request_scope import (
        luxian_0609_case_identity_scope,
        protect_current_payload,
    )

    case.documents[1]["content"] = (
        "今日顾星澜 主任医师查房，林晚舟\u3000主治医师复查。\n"
        "沈知行\n主任医师意见：口服 2 mg，血钾 3.5 mmol/L。\n"
        "曾在星桥安康 医院就诊。诊断：肺炎\n主任医师查房提示上级医师同意观察，建议当地医院复诊。"
    )
    draft = prepare(case)
    _, identities, staff_names = collect_discharge_identities(case)
    coords = (KEY["institute_id"], KEY["patient_id"], KEY["visit_id"])
    captured = []

    class Client:
        async def generate(self, prompt, **opts):
            req = protect_current_payload(
                {
                    "model": "qwen3.8-flash",
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": opts.get("response_format"),
                }
            )
            captured.append(req["messages"][0]["content"])
            result = {
                "entry": "因发热2天入院。",
                "course": "住院第3天行合成手术，术后恢复平稳。",
                "condition": "病情好转。",
                "advice": "出院后1周门诊复查。",
            }
            return dict(
                model="qwen3.8-flash",
                choices=[dict(finish_reason="stop", message=dict(content=json.dumps(result, ensure_ascii=False)))],
            )

    monkeypatch.setattr(qwen, "_client", lambda m: Client())
    asyncio.run(qwen.compose_qwen(case, draft, "qwen3.8-flash"))
    assert len(captured) == 1
    sent = captured[0]
    for leaked in ("顾星澜", "林晚舟", "沈知行", "星桥安康"):
        assert leaked not in sent
    for kept in ("2 mg", "3.5 mmol/L", "肺炎", "上级医师", "当地医院"):
        assert kept in sent

    with luxian_0609_case_identity_scope(case_coordinates=coords, identity_provider=lambda: identities):
        for unsafe in (
            "今日顾星澜 主任医师查房。",
            "今日林晚舟\u3000主治医师查房。",
            "今日沈知行\n主任医师查房。",
            "曾在星桥安康 医院就诊。",
        ):
            with pytest.raises(PatientPrivacyViolation):
                assert_safe_model_request(
                    {"messages": [{"role": "user", "content": unsafe}]},
                    identities,
                    staff_names=staff_names,
                )


def test_round2_event_conflict_priority_and_independent_days(case):
    """二轮 P1-2：同日矛盾表述不可因追加正面记录转绿；后置取消必须判 conflict；不同日期独立事件互不误伤。"""
    from app.services.discharge_record_gen.verification import preflight

    draft = prepare(case)
    base_vals = values(draft.render())

    # 1. 保留“未行手术”后再一键补入同日手术记录 -> 必须仍为 conflict 并阻断
    contradiction = "住院第3天未行手术。\n2026-02-03（住院第3天）手术，手术名称：合成手术。"
    res1 = preflight(
        draft,
        api.Check(**KEY, version=draft.meta["version"], values={**base_vals, "course": contradiction},
                  medication_decision="verify"),
        "doctor",
    )
    assert res1["event_timeline"][0]["status"] == "conflict"
    assert res1["issues"]

    # 2. 同句后置取消：“住院第3天手术，因发热取消。” -> 必须判 conflict 并阻断
    res2 = preflight(
        draft,
        api.Check(**KEY, version=draft.meta["version"], values={**base_vals, "course": "住院第3天手术，因发热取消。"},
                  medication_decision="verify"),
        "doctor",
    )
    assert res2["event_timeline"][0]["status"] == "conflict"
    assert res2["issues"]

    # 3. 不同日期独立事件：D3 已覆盖、D5 冲突 -> D3 保持 covered，仅 D5 判 conflict
    case.documents.append(doc("surgery_record", 5, "手术名称：二次合成手术。"))
    multi_draft = prepare(case)
    multi_vals = values(multi_draft.render())
    res3 = preflight(
        multi_draft,
        api.Check(
            **KEY,
            version=multi_draft.meta["version"],
            values={**multi_vals, "course": "住院第3天行合成手术，术后恢复可。\n住院第5天未行手术。"},
            medication_decision="verify",
        ),
        "doctor",
    )
    assert [item["status"] for item in res3["event_timeline"]] == ["covered", "conflict"]
    assert any("住院第5天" in msg for msg in res3["issues"])


def test_round2_advice_unit_binding_clause_actions_and_decimal_protection(case):
    """二轮 P1-3/P1-4/P2-5：禁止跨候选拼接、宽区间冒充单点、夹带停药指令与小数拆成残片。"""
    from app.services.discharge_record_gen import qwen
    from app.services.discharge_record_gen.verification import preflight

    # 1. 跨候选拼接：1周血常规 + 3个月肝功能 -> 生成“3个月复查血常规”必须拦截
    case.documents[3]["content"] = "病情好转，同意出院。出院后1周复查血常规。出院后3个月复查肝功能。"
    draft_multi = prepare(case)
    base_multi = values(draft_multi.render())
    assembled_cross = qwen._assemble_flash_c(
        draft_multi, {**base_multi, "advice": "出院后3个月复查血常规。"}, "qwen3.8-flash", 1,
    )
    assert values(assembled_cross)["advice"] == ""
    assert assembled_cross["generation"]["advice_blocked"] is True
    assert assembled_cross["verification"]["advice_admission"]["unverified_items"][0]["status"] == "unverified_rewrite"
    # 直接将错配医嘱送入 preflight 也必须生成定向核对任务
    pf_cross = preflight(
        draft_multi,
        api.Check(**KEY, version=draft_multi.meta["version"], values={**base_multi, "advice": "出院后3个月复查血常规。"},
                  medication_decision="verify"),
        "doctor",
    )
    assert any(k.startswith("advice_") for k in pf_cross["tasks"])

    # 正例：两条按各自原文组合 -> 全部放行且零 advice 核对任务
    assembled_ok = qwen._assemble_flash_c(
        draft_multi,
        {**base_multi, "advice": "1. 出院后1周复查血常规。2. 出院后3个月复查肝功能。"},
        "qwen3.8-flash",
        1,
    )
    assert "1周复查血常规" in values(assembled_ok)["advice"] and "3个月复查肝功能" in values(assembled_ok)["advice"]
    assert assembled_ok["generation"]["rejected"] == 0

    # 2. 单候选下：夹带停药指令、小数 1.5 周、宽区间 1至90天
    case.documents[3]["content"] = "病情好转，同意出院。出院后1周门诊复查。"
    draft_single = prepare(case)
    base_single = values(draft_single.render())

    # 2a. 合法复查后夹带“立即停用所有药物” -> 禁止拆逗号放行半句，整条拦截且直接 preflight 必生任务
    assembled_stop = qwen._assemble_flash_c(
        draft_single,
        {**base_single, "advice": "出院后1周门诊复查，立即停用所有药物。"},
        "qwen3.8-flash",
        1,
    )
    assert values(assembled_stop)["advice"] == ""
    assert assembled_stop["generation"]["advice_blocked"] is True
    assert assembled_stop["generation"]["rejected"] == 1
    assert assembled_stop["verification"]["advice_admission"]["unverified_items"][0]["status"] == "unverified_rewrite"
    pf_stop = preflight(
        draft_single,
        api.Check(
            **KEY,
            version=draft_single.meta["version"],
            values={**base_single, "advice": "出院后1周门诊复查，立即停用所有药物。"},
            medication_decision="verify",
        ),
        "doctor",
    )
    assert any(k.startswith("advice_") and "停用" in v for k, v in pf_stop["tasks"].items())

    # 2b. 小数 1.5 周 -> 不得拆出“出院后。”残片，整条拦截并提示 1.5 周时间冲突
    assembled_dec = qwen._assemble_flash_c(
        draft_single,
        {**base_single, "advice": "出院后1.5周门诊复查。"},
        "qwen3.8-flash",
        1,
    )
    assert values(assembled_dec)["advice"] == ""
    assert assembled_dec["generation"]["advice_blocked"] is True
    assert "1.5周" in assembled_dec["verification"]["advice_admission"]["unverified_items"][0]["reason"]
    pf_dec = preflight(
        draft_single,
        api.Check(**KEY, version=draft_single.meta["version"], values={**base_single, "advice": "出院后1.5周门诊复查。"},
                  medication_decision="verify"),
        "doctor",
    )
    assert any(k.startswith("advice_") and "1.5周" in v for k, v in pf_dec["tasks"].items())

    # 2c. 宽区间 1至90天冒充 1周 -> 整条拦截且 preflight 必生时间冲突任务
    assembled_range = qwen._assemble_flash_c(
        draft_single,
        {**base_single, "advice": "出院后1至90天门诊复查。"},
        "qwen3.8-flash",
        1,
    )
    assert values(assembled_range)["advice"] == ""
    assert assembled_range["generation"]["advice_blocked"] is True
    pf_range = preflight(
        draft_single,
        api.Check(**KEY, version=draft_single.meta["version"], values={**base_single, "advice": "出院后1至90天门诊复查。"},
                  medication_decision="verify"),
        "doctor",
    )
    assert any(k.startswith("advice_") and "1至90天" in v for k, v in pf_range["tasks"].items())


def test_real_sample_stress_regressions(case, monkeypatch):
    """固化本地 22 例真实样本压测暴露的 6 项边界：空模板标签不误拦、处方医生名纳入脱敏、继续服药不放行停药、转出优先抽动作句、超长病历硬预算压限、复合引导短句不误判残片。"""
    from app.services.discharge_record_gen import qwen
    from app.services.discharge_record_gen.privacy import (
        assert_safe_model_request,
        collect_discharge_identities,
    )
    from app.services.discharge_record_gen.timeline import verify_advice_items
    from app.services.discharge_record_gen.verification import preflight
    from app.services.luxian_0609.privacy_request_scope import (
        luxian_0609_case_identity_scope,
        protect_current_payload,
    )

    # 1 & 2. 空值模板标签（上级医师：\n查房记录：）不误触发 409；处方表医生姓名纳入脱敏词表
    case.prescriptions["_draft_rows"][0][0]["prescribed_doctor"] = "宋知远"
    case.documents[1]["content"] = (
        "上级医师：\n查房记录：患者今日状态平稳，由宋知远复核用药方案。"
    )
    # 3. 转出记录首句为诊断、次句含转出动作 -> 本地渲染必须优先抽转出句并判 covered
    case.documents.append(doc("transfer_out_record", 4, "入科诊断：急性感染。\n因病情需要转出至呼吸科继续治疗。"))
    # 4 & 6. 末期医嘱含“继续规律服药”与前置引导“出院后，1周门诊复查”
    case.documents[3]["content"] = "病情好转，同意出院。出院后，1周门诊复查，继续规律服药。"
    draft = prepare(case)
    rendered = draft.render()
    tx_events = [e for e in rendered["verification"]["event_timeline"] if e["event"] == "转出"]
    assert len(tx_events) == 1 and tx_events[0]["status"] == "covered"

    pnames, idents, staff = collect_discharge_identities(case)
    assert "宋知远" in staff
    payload = qwen.build_flash_c_payload(
        case, draft, identities=idents, patient_names=pnames, staff_names=staff,
    )
    prompt = qwen.build_flash_c_prompt(payload)
    assert "宋知远" not in prompt
    coords = (KEY["institute_id"], KEY["patient_id"], KEY["visit_id"])
    with luxian_0609_case_identity_scope(case_coordinates=coords, identity_provider=lambda: idents):
        req = {
            "model": "qwen3.8-flash",
            "messages": [{"role": "user", "content": prompt}],
            "response_format": qwen.FLASH_C_RESPONSE_FORMAT,
        }
        assert_safe_model_request(req, idents, staff_names=staff)
        protected = protect_current_payload(req)
        assert "宋知远" not in protected["messages"][0]["content"]

    # 继续服药绝不放行反向“立即停用所有药物”，而原复合引导句“出院后，1周门诊复查”自洽通过
    cands = rendered["verification"]["advice_admission"]["candidates"]
    assert verify_advice_items("出院后，1周门诊复查，继续规律服药。", cands)["unverified_items"] == []
    stop_res = verify_advice_items("出院后1周门诊复查，立即停用所有药物。", cands)
    assert stop_res["verified_items"] == []
    assert any(u["status"] == "unverified_rewrite" and "停用" in u["text"] for u in stop_res["unverified_items"])
    base_vals = values(rendered)
    pf_stop = preflight(
        draft,
        api.Check(**KEY, version=draft.meta["version"], values={**base_vals, "advice": "出院后1周门诊复查，立即停用所有药物。"},
                  medication_decision="verify"),
        "doctor",
    )
    assert any(k.startswith("advice_") and "停用" in v for k, v in pf_stop["tasks"].items())

    # 5. 超长 28 天多科病历经多级硬预算压缩后必须低于 MAX_PROMPT_CHARS 且保留 D1/专项事件/末期
    case.registration["discharge_datetime"] = "2026-02-28 11:00"
    for d_num in range(2, 28):
        for j in range(12):
            case.documents.append(dict(
                doc("labtest_item_report", d_num, f"合成检验项{j} 数值 {100 + d_num} mmol/L 异常↑"),
                document_id=f"lab-heavy-{d_num}-{j}",
                record_time=f"2026-02-{d_num:02d} 08:00:00",
            ))
        case.documents.append(dict(
            doc("senior_course_record", d_num, f"住院第{d_num}天上级查房：" + "详细查房记录说明。" * 80),
            document_id=f"round-heavy-{d_num}",
            record_time=f"2026-02-{d_num:02d} 10:00:00",
        ))
    heavy_draft = prepare(case)
    heavy_payload = qwen.build_flash_c_payload(
        case, heavy_draft, identities=idents, patient_names=pnames, staff_names=staff,
    )
    heavy_prompt = qwen.build_flash_c_prompt(heavy_payload)
    assert len(heavy_prompt) <= qwen.MAX_PROMPT_CHARS
    assert "D1" in heavy_payload["病历材料"]
    assert "手术" in heavy_payload["病历材料"].get("D3", {})


def test_round4_advice_event_transfer_and_latest_lab_contracts(case):
    """四轮专项回归：药物替换/方向反转/条件剥离/否定分句、事件同句跨处置跨日隔离、转出不伪造标签、压缩保留末次 H 检验。"""
    from app.services.discharge_record_gen import qwen
    from app.services.discharge_record_gen.verification import preflight

    # 1. 医嘱严格单条原句对齐：药物对象替换、加减量反转、条件剥离、跨条错配、否定分句均整条拦截
    for original, generated in (
        ("出院后继续口服合成药。", "出院后口服另一合成药。"),
        ("出院后合成药减量。", "出院后合成药加量。"),
        ("出院后如出现异常反应，立即停用合成药。", "若出现严重过敏，立即停用合成药。"),
        ("出院后1周复查血常规。出院后3个月复查肝功能。", "出院后3个月，复查血常规。"),
        ("出院后无需复查肝功能，1周门诊复诊。", "出院后1周复查肝功能。"),
    ):
        case.documents[3]["content"] = "病情好转，同意出院。" + original
        d = prepare(case)
        v = values(d.render())
        assembled = qwen._assemble_flash_c(d, {**v, "advice": generated}, "qwen3.8-flash", 1)
        assert values(assembled)["advice"] == "", f"unsafe advice retained for {original} -> {generated}"
        assert assembled["generation"]["advice_blocked"] is True

    # 有候选但模型未成文：不得写“核验通过”，preflight 必阻断
    case.documents[3]["content"] = "病情好转，同意出院。出院后1周门诊复查。"
    d_empty = prepare(case)
    v_empty = values(d_empty.render())
    assembled_empty = qwen._assemble_flash_c(d_empty, {**v_empty, "advice": ""}, "qwen3.8-flash", 1)
    assert "核验通过" not in assembled_empty["verification"]["advice_admission"]["reason"]
    assert "未生成" in assembled_empty["verification"]["advice_admission"]["reason"]
    pf_empty = preflight(
        d_empty,
        api.Check(**KEY, version=d_empty.meta["version"], values=values(assembled_empty), medication_decision="verify"),
        "doctor",
    )
    assert pf_empty["issues"]

    # 2. 专项事件分句局部绑定与白名单执行态
    d_ev = prepare(case)
    v_ev = values(d_ev.render())
    for course_text, expected_statuses in (
        ("住院第3天手术，因发热取消，已予退热。", {"conflict", "ambiguous", "missing"}),
        ("住院第3天签署手术知情同意书。", {"ambiguous", "missing"}),
        ("住院第2天未行手术，住院第3天已行手术。", {"covered"}),
        ("住院第3天手术顺利，取消输血。", {"covered"}),
        ("住院第3天已行手术。", {"covered"}),
    ):
        pf_ev = preflight(
            d_ev,
            api.Check(**KEY, version=d_ev.meta["version"], values={**v_ev, "course": course_text},
                      medication_decision="verify"),
            "doctor",
        )
        assert pf_ev["event_timeline"][0]["status"] in expected_statuses, course_text

    # 3. 转出记录仅含诊断时，不得伪造“转出记录：”前缀，也不得判 covered
    raw_tx = "诊断：合成疾病。"
    case.documents.append(doc("transfer_out_record", 4, raw_tx))
    d_tx = prepare(case)
    tx_items = [e for e in d_tx.render()["verification"]["event_timeline"] if e["event"] == "转出"]
    assert len(tx_items) == 1
    assert tx_items[0]["quote"] in raw_tx
    assert tx_items[0]["status"] != "covered"

    # 4. 超长压缩：先压非末期长文书，绝不丢弃末日最新异常检验（9.0 H）
    rows = [
        {"day": 2, "doc_type": "consultation_record", "text": "合成材料" * 8100},
        {"day": 29, "doc_type": "labtest_item_report", "text": "合成检验 2.0 N"},
        {"day": 30, "doc_type": "labtest_item_report", "text": "合成检验 9.0 H"},
    ]
    compacted = qwen._compact_long_records(rows, 30)
    assert any(r["day"] == 30 and "9.0 H" in r["text"] for r in compacted)


def test_p1_discharge_anemia_hb_consistency_and_transfer_mr_surgery_events(case):
    """回归 P1-2：贫血分级与 Hb 数值一致性核验 + 转科 submit_time 放行 + mr_surgery 有创/无创区分。"""
    from app.services.discharge_record_gen.draft import _check_anemia_hb_consistency, prepare

    # 1. 贫血程度与实测 Hb 矛盾检测
    bad = _check_anemia_hb_consistency({
        "entry": "入院见中度贫血（Hb 109g/L）。",
        "course": "第8天复查提示重度贫血（Hb 81g/L）。",
        "condition": "出院前复查轻度贫血（Hb 83g/L）。",
    })
    assert len(bad) == 3
    ok = _check_anemia_hb_consistency({
        "entry": "入院见轻度贫血（Hb 109g/L）。",
        "course": "第8天复查提示中度贫血（Hb 81g/L）。",
        "condition": "出院前复查中度贫血（Hb 83g/L）。",
    })
    assert ok == []

    # 2. 住院区间内转科 submit_time 放行 + mr_surgery 有创操作入事件卡、无创呼吸机仅作参考材料
    case.documents.extend([
        dict(
            doc("transfer_out_record", 4, "因病情需要转出至呼吸科继续治疗。"),
            record_time_source="source_submit_time",
        ),
        dict(
            doc("mr_surgery", 5, "实施经外周静脉穿刺中心静脉置管术。"),
            title="手术/操作：经外周静脉穿刺中心静脉置管术",
        ),
        dict(
            doc("mr_surgery", 4, "实施无创呼吸机辅助通气(双水平气道正压[BiPAP])。"),
            title="手术/操作：无创呼吸机辅助通气",
        ),
    ])
    draft = prepare(case)
    events = [(f["event"], f["document_type"]) for f in draft.facts if f.get("event")]
    assert ("转出", "transfer_out_record") in events
    assert ("手术", "mr_surgery") in events
    # BiPAP 无创通气不强行标为必录手术事件
    assert sum(1 for ev, dt in events if dt == "mr_surgery") == 1

    # 3. 入院情况 D1 专用材料隔离 + 动态 D1 vs D2+ 未来信息倒灌检测
    from app.services.discharge_record_gen.draft import _check_entry_future_leak
    from app.services.discharge_record_gen.qwen import build_flash_c_payload

    payload = build_flash_c_payload(
        case, draft, identities=(), patient_names=("模拟对象",), staff_names=()
    )
    assert "入院情况专用材料" in payload and payload["入院情况专用材料"] == payload["病历材料"]["D1"]
    leaks = _check_entry_future_leak(
        "患者因发热2天入院，骶尾部可见Ⅰ期压力性损伤，合并肺栓塞。",
        "主诉：发热2天。入院查体：神志清楚，双肺呼吸音粗。",
        [(5, "住院第5天复查CT提示肺栓塞。"), (20, "第20天查体见骶尾部1期压力性损伤。")],
    )
    assert any("压力性损伤" in msg and "第20天" in msg for msg in leaks)
    assert any("肺栓塞" in msg and "第5天" in msg for msg in leaks)
    # D1 已有的主诉/体征不得误报
    assert _check_entry_future_leak(
        "患者因发热2天入院，查体神志清楚，双肺呼吸音粗。",
        "主诉：发热2天。入院查体：神志清楚，双肺呼吸音粗。",
        [(20, "第20天查体见骶尾部1期压力性损伤。")],
    ) == []


def test_pathology_empty_diagnosis_guard_rescue_flow_advice_zhu_and_surgery_dedup(case):
    """二轮质量修复回归：空病理诊断禁止倒推确诊、按抢救流程处理识别、嘱前导词归一化、同手术多版本空行去重。"""
    from app.services.discharge_record_gen.draft import _check_pathology_back_inference
    from app.services.discharge_record_gen.qwen import build_flash_c_payload
    from app.services.discharge_record_gen.timeline import classify_event_mention, verify_advice_items

    # 1. 仅有肉眼所见、diagnosis 与 microscope_findings 为空时，has_in_stay_pathology_dx 为 False 并拦截倒推确诊
    case.diagnoses.append(
        dict(table="mr_diagnosis", diagnosis_id="D-CA", diagnosis_no="2", diagnosis_type="出院主要诊断",
             diagnosis_name="右肺下叶腺癌", diagnosis_code="C34.3", diagnosis_source="病案首页")
    )
    case.documents.append(
        dict(
            doc("pathology_exam_report", 4, "肉眼所见：灰白组织2块。"),
            eye_findings="灰白组织2块。",
            diagnosis="",
            microscope_findings="",
        )
    )
    # 2. 同前缀双版本 surgery_record：||1 无手术经过且零点时间，||2 有实质经过且精确手术时间 → 去重保留 1 条
    case.documents = [d for d in case.documents if d.get("doc_type") != "surgery_record"]
    case.documents.extend([
        dict(
            doc("surgery_record", 3, "手术项目: 腹腔镜下胆囊切除术"),
            document_id="3572790||1",
            surgery_name="腹腔镜下胆囊切除术",
            surgery_begin_time="2026-02-01 00:00:00",
            surgery_process="",
            record_content="",
        ),
        dict(
            doc("surgery_record", 4, "手术项目: 腹腔镜下胆囊切除术。术中顺利切除胆囊。"),
            document_id="3572790||2",
            surgery_name="腹腔镜下胆囊切除术",
            surgery_begin_time="2026-02-03 09:15:00",
            surgery_process="常规消毒铺巾，腹腔镜下顺利分离胆囊三角并完整切除胆囊，术程顺利，出血约10ml。",
        ),
    ])
    draft = prepare(case)
    assert draft.has_in_stay_pathology_dx is False
    payload = build_flash_c_payload(case, draft, identities=(), patient_names=("模拟对象",), staff_names=())
    assert "病理回报状态" in payload
    assert _check_pathology_back_inference(
        {"course": "结合支气管镜活检病理回报确诊为右肺下叶腺癌。", "condition": ""}, False
    )
    assert _check_pathology_back_inference(
        {"course": "已行活检送检病理，住院期间病理诊断尚待回报。", "condition": ""}, False
    ) == []
    surg_facts = [f for f in draft.facts if f.get("document_type") == "surgery_record"]
    assert len(surg_facts) == 1 and surg_facts[0]["document_id"] == "3572790||2"
    assert surg_facts[0]["time"].startswith("2026-02-03")

    # 3. 抢救执行措辞与出院医嘱前导“嘱：”归一化（含括号内逗号保护）
    assert classify_event_mention("住院第1天突发偏瘫，按抢救流程处理并记录参与人员。", "抢救") == "executed"
    chk = verify_advice_items(
        "1. 注意休息。\n2. 低脂饮食。\n3. 继续口服药物治疗（合成胶囊4粒 po tid，连服1周）。\n4. 门诊我科随访。",
        [{"quote": "嘱：注意休息，低脂饮食，继续口服药物治疗（合成胶囊4粒 po tid，连服1周），门诊我科随访。"}],
    )
    assert len(chk["verified_items"]) == 4 and chk["unverified_items"] == []


def test_doctor_review_discharge_safety_guards(case):
    from datetime import datetime
    from app.services.discharge_record_gen.draft import (
        _check_discharge_medication_frequency_risk,
        _check_stale_invasive_device_in_condition,
    )
    from app.services.discharge_record_gen.qwen import build_flash_c_payload
    from app.services.discharge_record_gen.timeline import verify_advice_items

    # 1. 非肿瘤、未送检病理的普通内科病例（即使 late_diagnosis=True）绝不注入“病理回报状态”
    case.diagnoses = [
        dict(diagnosis_type="入院诊断", diagnosis_name="急性前壁心肌梗死", diagnosis_no="1", diagnosis_main="1"),
        dict(diagnosis_type="出院主要诊断", diagnosis_name="急性前壁心肌梗死", diagnosis_no="1", diagnosis_main="1"),
    ]
    case.documents = [d for d in case.documents if d.get("doc_type") != "pathology_exam_report"]
    draft = prepare(case)
    assert draft.has_pathology_submission is False
    payload = build_flash_c_payload(case, draft, identities=(), patient_names=("模拟对象",), staff_names=())
    assert "病理回报状态" not in payload

    # 2. 过时侵袭性引流管防“带管出院”提醒：>24h 前查房记录的胸管被写进出院情况须发出提醒；24h 内确认则不误报
    stale_docs = [
        (datetime(2026, 2, 3, 10, 0), datetime(2026, 2, 3, 10, 0), {"document_type": "senior_course_record", "content": "两根胸腔闭式引流管在位，引流出60ml淡红色液。"}),
    ]
    cutoff = datetime(2026, 2, 6, 8, 0)
    stale_warn = _check_stale_invasive_device_in_condition("查体：两根胸腔闭式引流管在位通畅，引流出淡红色液。", stale_docs, cutoff)
    assert stale_warn and "带管出院" in stale_warn[0]
    fresh_docs = [
        (datetime(2026, 2, 5, 18, 0), datetime(2026, 2, 5, 18, 0), {"document_type": "senior_course_record", "content": "胸腔闭式引流管在位通畅。"}),
    ]
    assert _check_stale_invasive_device_in_condition("查体：胸腔闭式引流管在位通畅。", fresh_docs, cutoff) == []

    # 3. 出院带药口服固体制剂误标 St 频次提醒（不篡改锁定处方正文）
    rx_st = {
        "availability_status": "available",
        "prescriptions": [{
            "items": [
                {"drug_name": "(JC)富马酸比索洛尔片(5mg*14片)", "route": "口服", "frequency": "St"},
                {"drug_name": "(拜)阿司匹林肠溶片(100mg*30片)", "route": "口服", "frequency": "Qd"},
            ]
        }],
    }
    risks = _check_discharge_medication_frequency_risk(rx_st)
    assert len(risks) == 1 and "富马酸比索洛尔片" in risks[0] and "St" in risks[0]

    # 4. 非条件并列肯定医嘱允许连续子句合法组合（如“注意休息，低脂饮食”）
    chk2 = verify_advice_items(
        "注意休息，低脂饮食。继续口服药物治疗（合成胶囊4粒 po tid，连服1周）。门诊我科随访。",
        [{"quote": "嘱：注意休息，低脂饮食，继续口服药物治疗（合成胶囊4粒 po tid，连服1周），门诊我科随访。"}],
    )
    assert len(chk2["verified_items"]) == 3 and chk2["unverified_items"] == []

    # 5. 在窗会诊直接粘贴完整组织病理回报（含切缘/脉管侵犯等，未显式写“病理”二字）须识别为在窗已有病理诊断，不误报倒推
    from app.services.discharge_record_gen.draft import _detect_in_stay_pathology_dx
    embedded_path_docs = [
        (
            datetime(2026, 2, 5, 10, 0),
            datetime(2026, 2, 5, 10, 0),
            {
                "document_type": "consultation_record",
                "content": "术后诊断:(右肺上叶):肺叶切除标本,浸润性肺腺癌,肿瘤大小3.0x2.0x1.5cm;支气管切缘:未见癌;脉管侵犯:可见,脉管内癌栓;气腔播散:可见。",
            },
        )
    ]
    assert _detect_in_stay_pathology_dx(embedded_path_docs) is True
    pending_path_docs = [
        (
            datetime(2026, 2, 5, 10, 0),
            datetime(2026, 2, 5, 10, 0),
            {"document_type": "daily_course_record", "content": "已行支气管镜下多点活检送检病理，结果尚未回报。"},
        )
    ]
    assert _detect_in_stay_pathology_dx(pending_path_docs) is False

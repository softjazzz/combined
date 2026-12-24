"""MEDQC-CLINICAL-GEN-FIX-01 专项 B（出院记录 B1-B6）永久回归测试。

全部使用脱敏合成测试数据，零真实患者信息。
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

import test_discharge_workstation_v1_api as ws_api
from app.services import clinical_sources
from app.services.bundles import assembly
from app.services.discharge_record_gen import (
    coverage,
    draft as draft_mod,
    draft_qc,
    facts as facts_mod,
    privacy,
    qwen,
    selector,
    sources,
    timeline,
)
from app.services.discharge_record_gen.sources import Material
from app.services.discharge_record_gen.verification import preflight

KEY = {"institute_id": "SYN-INST", "patient_id": "SYN-PAT-01", "visit_id": "SYN-VIS-01"}


def _doc(kind: str, when: str, content: str, **extra: Any) -> dict[str, Any]:
    return {
        "doc_type": kind,
        "document_id": extra.pop("document_id", f"{kind}-{when[:10]}"),
        "document_title": extra.pop("document_title", kind),
        "record_time": when,
        "content": content,
        **extra,
    }


def _empty_rx() -> dict[str, Any]:
    return {"availability_status": "empty", "_draft_rows": ([], []), "prescriptions": []}


def _make_material(
    *,
    reg: dict[str, Any] | None = None,
    frontpage: dict[str, Any] | None = None,
    diagnoses: list[dict[str, Any]] | None = None,
    documents: list[dict[str, Any]] | None = None,
    prescriptions: dict[str, Any] | None = None,
    patient_info: dict[str, Any] | None = None,
) -> Material:
    return Material(
        identity=dict(KEY),
        registration=dict(reg if reg is not None else {
            "name": "合成甲",
            "sex": "男",
            "age": "65岁",
            "admission_datetime": "2026-06-01 08:30:00",
            "discharge_datetime": "2026-06-10 09:00:00",
            "discharge_dept_name": "胸外科",
        }),
        frontpage=dict(frontpage or {}),
        diagnoses=list(diagnoses if diagnoses is not None else [
            {"table": "mr_diagnosis", "diagnosis_type": "出院诊断", "diagnosis_no": "1",
             "diagnosis_main": "是", "diagnosis_name": "合成肺部恶性肿瘤", "diagnosis_code": "C34.9"},
        ]),
        documents=list(documents if documents is not None else [
            _doc("admission_record", "2026-06-01 09:00:00", "主诉：咳嗽2周。现病史：胸部CT见结节。"),
            _doc("daily_course_record", "2026-06-05 10:00:00", "予手术及抗感染对症治疗，症状缓解。"),
            _doc("senior_course_record", "2026-06-10 08:30:00",
                 "今日查房，病情平稳，同意出院。出院后2周肿瘤科门诊复诊评估辅助化疗。",
                 submit_datetime="2026-06-10 08:35:00", last_modified_datetime="2026-06-10 08:35:00"),
        ]),
        prescriptions=dict(prescriptions if prescriptions is not None else _empty_rx()),
        admission_anchor="2026-06-01 08:30:00",
        binding="syn-bind",
        admission_sources=[],
        patient_info=dict(patient_info or {}),
    )


# ---------------------------------------------------------------------------
# B1: Codex 复现 TypeError（3 处漏传 admission）与 _invoke_l2_model_runner 隔离修复
# ---------------------------------------------------------------------------


def test_b1_all_redact_for_flash_c_calls_bind_with_required_admission_kwarg():
    """对照 Codex verify.py：验证 redact_for_flash_c 保留必传 admission 关键字且全目录调用零签名错配。"""
    sig = inspect.signature(privacy.redact_for_flash_c)
    assert "admission" in sig.parameters
    assert sig.parameters["admission"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["admission"].default is inspect.Parameter.empty

    service_dir = Path(privacy.__file__).resolve().parent
    call_count = 0
    mismatches: list[tuple[str, int, str]] = []
    for py_file in sorted(service_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "redact_for_flash_c":
                call_count += 1
                try:
                    sig.bind(
                        *([None] * len(node.args)),
                        **{kw.arg: None for kw in node.keywords if kw.arg},
                    )
                except TypeError as exc:
                    mismatches.append((py_file.name, node.lineno, str(exc)))

    assert call_count >= 9
    assert mismatches == []


def test_b1_default_l2_runner_executes_08_01_04_and_08_01_05_without_typeerror(monkeypatch):
    """LX0609-08-01-04 与 LX0609-08-01-05 默认 L2 执行路径正常脱敏、不抛 TypeError 并正确返回。"""
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "alibaba")
    monkeypatch.setenv("MEDQC_DISCHARGE_DRAFT_QC_LLM", "1")
    seen_prompts: list[str] = []

    class FakeClient:
        async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
            seen_prompts.append(prompt)
            return {
                "model": "qwen3.8-flash",
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {"state": "compliant", "reason": "语义完整合规", "missing_elements": []},
                            ensure_ascii=False,
                        )
                    },
                }],
            }

    monkeypatch.setattr(qwen, "_client", lambda _model: FakeClient())
    mat = _make_material()
    draft = draft_mod.prepare(mat)
    values = {
        "admission_dx": "合成肺部结节",
        "entry": "主诉：咳嗽2周。",
        "course": "住院期间予抗感染及手术治疗，2026-06-05 复查症状好转，恢复顺利。",
        "discharge_dx": "合成肺部恶性肿瘤",
        "condition": "病情平稳，同意出院。",
        "advice": "出院后2周肿瘤科门诊复诊并评估术后辅助化疗治疗。",
        "medication": "无出院带药",
    }
    payload = SimpleNamespace(
        version=draft.meta["version"],
        values=values,
        medication_decision="none",
        none_reason="核验无处方",
    )
    pf = preflight(draft, payload, "doc-1")
    runner = draft_qc.build_default_l2_model_runner(mat, draft, model="qwen3.8-flash")
    assert runner is not None

    qc = draft_qc.evaluate_draft_qc(mat, draft, values, pf, l2_model_runner=runner)
    assert qc["semantic_engine"] == "llm"
    assert qc["stats"]["execution_failed"] == 0
    passed_ids = {p["rule_id"] for p in qc["passed_rules"]}
    assert "LX0609-08-01-04" in passed_ids
    assert "LX0609-08-01-05" in passed_ids
    assert len(seen_prompts) == 2
    # 验证 2026-06-05 经 admission=2026-06-01 脱敏为相对住院日“住院第5天”，且不含绝对日期与患者姓名
    assert any("住院第5天" in p for p in seen_prompts)
    assert all("2026-06-05" not in p and "合成甲" not in p for p in seen_prompts)


def test_b1_compose_qwen_with_writing_instructions_and_supplements_passes_admission(monkeypatch):
    """非空 writing_instructions 与非空 confirmed_supplements 在 compose_qwen 中均传 admission 并成功脱敏调用。"""
    captured_prompts: list[str] = []

    class FakeClient:
        async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
            captured_prompts.append(prompt)
            body = {
                "entry": "患者因咳嗽2周入院，入院胸部CT见结节。",
                "course": "住院第5天行对症抗感染治疗，症状逐步缓解。",
                "condition": "一般情况可，生命体征平稳，同意出院。",
                "advice": "出院后2周肿瘤科门诊复诊评估辅助化疗。",
            }
            return {
                "model": "qwen3.8-flash",
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(body, ensure_ascii=False)}}],
            }

    monkeypatch.setattr(qwen, "_client", lambda _model: FakeClient())
    mat = _make_material()
    draft = draft_mod.prepare(mat)

    result = asyncio.run(
        qwen.compose_qwen(
            mat,
            draft,
            "qwen3.8-flash",
            writing_instructions=["请突出 2026-06-05 抗感染节点并精简表述"],
            confirmed_supplements=[{
                "category": "doctor_confirmed_fact",
                "field_key": "advice",
                "text": "2026-06-15 门诊复查血常规",
            }],
        )
    )
    assert result["generation"]["model"] == "qwen3.8-flash"
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    assert "住院第5天" in prompt
    assert "2026-06-05" not in prompt
    assert "2026-06-15" not in prompt
    assert "合成甲" not in prompt


def test_b1_invoke_l2_model_runner_never_retries_or_masks_internal_typeerror():
    """执行器内部抛出 TypeError / ValueError 时严禁位置参数重调，仅执行一次并原样透传真实异常。"""
    call_log: list[str] = []

    def kw_only_typeerror(*, rule_id, values, draft, material, confirmed_supplements=()):
        call_log.append(rule_id)
        raise TypeError("real_internal_type_error")

    for rule_id in ("LX0609-08-01-04", "LX0609-08-01-05"):
        call_log.clear()
        with pytest.raises(TypeError, match="real_internal_type_error"):
            draft_qc._invoke_l2_model_runner(
                kw_only_typeerror,
                rule_id=rule_id,
                material=None,
                draft=SimpleNamespace(meta={}),
                values={"course": "测试"},
                confirmed_supplements=(),
            )
        assert call_log == [rule_id]

    # 同步验证在 evaluate_draft_qc 中 fail-closed 保留 TypeError、绝不伪装成通过
    mat = _make_material()
    draft = draft_mod.prepare(mat)
    vals = {
        "admission_dx": "结节",
        "entry": "主诉：咳嗽。",
        "course": "予抗感染治疗，症状好转。",
        "discharge_dx": "合成肺部恶性肿瘤",
        "condition": "好转出院。",
        "advice": "出院后2周肿瘤科门诊复诊评估化疗。",
        "medication": "无出院带药",
    }
    pf = preflight(draft, SimpleNamespace(
        version=draft.meta["version"], values=vals, medication_decision="none", none_reason="无带药",
    ), "doc-1")
    call_log.clear()
    qc = draft_qc.evaluate_draft_qc(mat, draft, vals, pf, l2_model_runner=kw_only_typeerror)
    assert call_log == ["LX0609-08-01-04", "LX0609-08-01-05"]
    assert qc["semantic_engine"] == "llm_failed"
    assert qc["stats"]["execution_failed"] == 2
    notices = {(n["rule_id"], n["sub_status"]): n["message"] for n in qc["notice_or_unassessed"]}
    assert "TypeError" in notices[("LX0609-08-01-04", "execution_failed")]
    assert "TypeError" in notices[("LX0609-08-01-05", "execution_failed")]
    assert "LX0609-08-01-04" not in {p["rule_id"] for p in qc["passed_rules"]}
    assert "LX0609-08-01-05" not in {p["rule_id"] for p in qc["passed_rules"]}

    # 正常签名适配（1 参 payload / 2 参位置 / 关键字）均单次成功返回
    assert draft_qc._invoke_l2_model_runner(
        lambda payload: {"state": "compliant", "rid": payload["rule_id"]},
        rule_id="LX0609-08-01-05", material=None, draft=SimpleNamespace(meta={}),
        values={"course": "ok"}, confirmed_supplements=(),
    )["rid"] == "LX0609-08-01-05"
    assert draft_qc._invoke_l2_model_runner(
        lambda rid, vals: {"state": "compliant", "rid": rid, "c": vals["course"]},
        rule_id="LX0609-08-01-04", material=None, draft=SimpleNamespace(meta={}),
        values={"course": "ok"}, confirmed_supplements=(),
    )["c"] == "ok"


# ---------------------------------------------------------------------------
# B2: independent_cdm 读取 mr_diagnosis 恢复出院诊断 + 空诊断严禁误判非肿瘤/不适用
# ---------------------------------------------------------------------------


def test_b2_load_material_reads_mr_diagnosis_in_independent_cdm_and_excludes_discharge_record(monkeypatch):
    """independent_cdm 下必须读取合法结构化 cdm.mr_diagnosis，绝不跳过，也绝不读 discharge_record_diagnosis。"""
    engine = create_engine("sqlite://")
    monkeypatch.setattr(assembly, "engine", engine)
    monkeypatch.setattr(assembly, "DB_SCHEMA_MODE", "split")
    monkeypatch.setattr(assembly.clinical_connection, "configured", lambda: True)
    monkeypatch.setattr(assembly.clinical_connection, "get_engine", lambda: engine)
    monkeypatch.setattr(assembly, "resolve_source_engine", lambda _schema: engine)
    monkeypatch.setattr(sources, "material_source_schema", lambda **_kwargs: "cdm")
    monkeypatch.setattr(sources, "load_current_documents", lambda **_kwargs: {"documents": [], "current_record": {}})
    monkeypatch.setattr(sources, "load_current_discharge_prescriptions", lambda **_kwargs: _empty_rx())

    with engine.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        conn.execute(text(
            "CREATE TABLE cdm.inpat_registration "
            "(institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, admission_datetime TEXT, discharge_datetime TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO cdm.inpat_registration VALUES (:institute_id, :patient_id, :visit_id, '合成肿瘤患者', '2026-08-06 08:23:41', '2026-08-20 08:17:23')"
        ), KEY)
        conn.execute(text(
            "CREATE TABLE cdm.mr_diagnosis "
            "(institute_id TEXT, patient_id TEXT, visit_id TEXT, diagnosis_id TEXT, diagnosis_type TEXT, "
            "diagnosis_no TEXT, diagnosis_main TEXT, diagnosis_name TEXT, diagnosis_code TEXT, is_deleted TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO cdm.mr_diagnosis VALUES "
            "(:institute_id, :patient_id, :visit_id, 'D1', '出院诊断', '100||4', '是', '右肺上叶浸润性腺癌', 'C34.100', '0'),"
            "(:institute_id, :patient_id, :visit_id, 'D2', '出院诊断', '100||5', '否', '低钾血症', 'E87.600', '0')"
        ), KEY)
        conn.execute(text(
            "CREATE TABLE cdm.discharge_record_diagnosis "
            "(institute_id TEXT, patient_id TEXT, visit_id TEXT, diagnosis_type TEXT, diagnosis_name TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO cdm.discharge_record_diagnosis VALUES (:institute_id, :patient_id, :visit_id, '出院诊断', '禁止偷读的出院记录派生诊断')"
        ), KEY)

    with assembly.clinical_connection.selected(clinical_sources.legacy_snapshot()):
        mat = sources.load_material(KEY)

    assert len(mat.diagnoses) == 2
    assert all(r["table"] == "mr_diagnosis" for r in mat.diagnoses)
    assert all("禁止偷读" not in str(r.get("diagnosis_name") or "") for r in mat.diagnoses)

    draft = draft_mod.prepare(mat)
    assert draft.meta["oncology"] is True
    dx_text, dx_src = draft.direct["discharge_dx"]
    assert dx_src == "首页诊断"
    assert dx_text.splitlines() == ["右肺上叶浸润性腺癌", "低钾血症"]


def test_b2_mr_diagnosis_unavailable_falls_back_to_diagnosis_cleanly(monkeypatch):
    """若环境确实缺少 mr_diagnosis 或无读权限（42P01/42501），优雅回退 diagnosis 表。"""
    orig_read = sources._read

    def fake_read(schema, identity, name, fields, limit=1):
        if name == "mr_diagnosis":
            orig = SimpleNamespace(pgcode="42501")
            raise ProgrammingError("SELECT * FROM cdm.mr_diagnosis", {}, orig)
        if name == "inpat_registration":
            return [{"name": "合成患者", "admission_datetime": "2026-08-01 08:00:00", "discharge_datetime": "2026-08-05 10:00:00"}]
        if name == "diagnosis":
            return [{"diagnosis_type": "出院诊断", "diagnosis_no": "1", "diagnosis_main": "是", "diagnosis_name": "合成肺炎"}]
        return []

    monkeypatch.setattr(sources, "_read", fake_read)
    monkeypatch.setattr(sources, "material_source_schema", lambda **_kwargs: "cdm")
    monkeypatch.setattr(sources, "load_current_documents", lambda **_kwargs: {"documents": [], "current_record": {}})
    monkeypatch.setattr(sources, "load_current_discharge_prescriptions", lambda **_kwargs: _empty_rx())
    monkeypatch.setattr(assembly, "_get_table_columns", lambda _s, _t: [])

    mat = sources.load_material(KEY)
    assert len(mat.diagnoses) == 1
    assert mat.diagnoses[0]["table"] == "diagnosis"
    assert mat.diagnoses[0]["diagnosis_name"] == "合成肺炎"
    assert orig_read is not None


def test_b2_empty_discharge_dx_never_marks_oncology_rule_not_applicable():
    """真实诊断材料不足致出院诊断为空时，必须提示证据不足待医生补充，严禁误判 LX0609-08-01-04 不适用。"""
    mat = _make_material(diagnoses=[])
    draft = draft_mod.prepare(mat)
    assert draft.direct["discharge_dx"] == ("", "")

    vals = {
        "admission_dx": "肺结节待查",
        "entry": "主诉：咳嗽2周。",
        "course": "住院期间行检查及对症治疗，症状缓解。",
        "discharge_dx": "",
        "condition": "病情平稳。",
        "advice": "注意休息，不适随诊。",
        "medication": "无出院带药",
    }
    pf = preflight(draft, SimpleNamespace(
        version=draft.meta["version"], values=vals, medication_decision="none", none_reason="无带药",
    ), "doc-1")
    qc = draft_qc.evaluate_draft_qc(mat, draft, vals, pf)

    notices = {(n["rule_id"], n["sub_status"]): n for n in qc["notice_or_unassessed"]}
    assert ("LX0609-08-01-04", "not_applicable") not in notices
    assert ("LX0609-08-01-04", "evidence_insufficient") in notices
    assert "LX0609-08-01-04" not in {p["rule_id"] for p in qc["passed_rules"]}


# ---------------------------------------------------------------------------
# B3: 出院当日正常查房纳入（不放宽到 23:59 / 不漏入次日病理）+ 补录转科时间校准
# ---------------------------------------------------------------------------


def test_b3_backfilled_transfer_records_anchor_to_clinical_transfer_time_not_submit_time():
    """补录的转出/转入文书若缺 record_time，应按文书内明确转科时间锚定至 D4，而非按提交时间误锚到 D6/D17。"""
    mat = _make_material(
        reg={
            "name": "合成患者乙",
            "admission_datetime": "2026-06-28 17:44:00",
            "discharge_datetime": "2026-07-22 22:40:00",
            "discharge_dept_name": "重症医学科",
        },
        documents=[
            _doc("admission_record", "2026-06-28 18:00:00", "主诉：咳嗽伴发热1小时。"),
            _doc(
                "transfer_out_record",
                "2026-07-03 08:17:06",
                "合成患者乙，男，79岁。于2026年06月28日入住老年科，现因穿孔于2026年07月01日 11:53由老年科转入普通外科。",
                record_time_source="source_submit_time",
                submit_datetime="2026-07-03 08:17:06",
            ),
            _doc(
                "transfer_in_record",
                "2026-07-14 16:57:12",
                "合成患者乙，男，79岁，于2026年06月28日入住老年科，现因手术治疗于2026年07月01日 11:53由老年科转入普通外科。",
                record_time_source="source_submit_time",
                submit_datetime="2026-07-14 16:57:12",
            ),
        ],
    )
    draft = draft_mod.prepare(mat)
    tx_facts = [f for f in draft.facts if f.get("document_type") in {"transfer_out_record", "transfer_in_record"}]
    assert len(tx_facts) == 2
    for fact in tx_facts:
        assert fact["time"].startswith("2026-07-01 11:53"), fact
        assert "2026年07月01日 11:53" in fact["quote"]


def test_b3_same_day_discharge_round_admitted_without_leaking_next_day_pathology_or_late_notes():
    """出院登记 08:17 后 09:27 的出院查房纳入；次日 08-21 病理与晚间超时病程严禁混入正文或覆盖率。"""
    mat = _make_material(
        reg={
            "name": "合成胸外患者",
            "admission_datetime": "2026-08-06 08:23:41",
            "discharge_datetime": "2026-08-20 08:17:23",
            "discharge_dept_name": "胸外科",
        },
        documents=[
            _doc("admission_record", "2026-08-06 10:00:00", "主诉：体检发现肺结节。"),
            _doc("senior_course_record", "2026-08-18 10:05:41", "今日查房，胸腔闭式引流管在位，引流出60ml淡红色液。"),
            _doc(
                "senior_course_record",
                "2026-08-20 09:27:29",
                "今日查房，患者一般状况可，双肺呼吸音清晰，现病情较前好转，予以办理出院。嘱：1.胸外科门诊随访；2.术后1月复查胸部CT；3.如有不适立即就诊。",
                document_id="sr-discharge-day",
                submit_datetime="2026-08-20 09:27:29",
                last_modified_datetime="2026-08-20 09:30:00",
            ),
            _doc(
                "daily_course_record",
                "2026-08-20 18:30:00",
                "出院后远晚补记泄漏测试复诊。",
                document_id="dc-too-late",
            ),
            _doc(
                "pathology_exam_report",
                "2026-08-21 08:20:10",
                "",
                document_id="path-next-day",
                raw={"specimen_name": "胃息肉", "diagnosis": "", "microscope_findings": "",
                     "report_datetime": "2026-08-21 08:20:10"},
            ),
        ],
    )
    draft = draft_mod.prepare(mat)
    doc_ids = [d["document_id"] for d in draft.meta["verification"]["document_index"]]
    assert "sr-discharge-day" in doc_ids
    assert "dc-too-late" not in doc_ids
    assert "path-next-day" not in doc_ids
    assert draft.meta["verification"]["advice_admission"]["admitted"] is True
    assert any("出院当日查房" in w for w in draft.meta["warnings"])
    assert any("截止时点后" in w for w in draft.meta["warnings"])

    cov = coverage.build_material_coverage(mat, draft)
    path_src = next(s for s in cov["sources"] if s["source_key"] == "pathology_reports")
    assert path_src["latest_time"] == ""
    assert path_src["status"] != "pending_report"


# ---------------------------------------------------------------------------
# B4: 出院医嘱逐条核验保留有效项（不被单条拖累清空）+ 会诊正式病理不误报病理倒推
# ---------------------------------------------------------------------------


def test_b4_long_advice_block_verified_and_single_unverified_item_does_not_wipe_valid_items():
    """超过 260 字的分号并列嘱托与脱敏医师名均正确核验；单条未验证医嘱仅拦截该条、保留全部已验证条目。"""
    advice_clause = (
        "嘱:1.胸外科门诊随访(每周一合成张副主任医师门诊),注意休息,加强营养,适当活动;"
        "肿瘤科门诊随访,建议完善肺癌基因检测,术后3周行术后辅助化疗;"
        "消化内科门诊随访;心血管内科门诊随访;"
        "血管外科门诊随访,2周复查血凝、DIC两项、左下肢静脉彩超;"
        "2.伤口每3天换药,若敷料渗湿需立即更换敷料,术后14天左右视伤口恢复情况拆线;"
        "引流管处缝线于拔管后12天左右视伤口恢复情况拆线;"
        "3.术后1月复查胸部增强CT,术后1年内每3个月复查一次,术后第2年每半年复查一次,以后每1年复查一次;"
        "4.如有胸闷、气促、呼吸困难或高热等明显不适,请立即返院就诊。"
    )
    assert len(advice_clause) > 260
    long_advice = "今日查房，现病情较前好转，予以办理出院。" + advice_clause
    mat = _make_material(
        reg={
            "name": "合成随访患者",
            "admission_datetime": "2026-08-06 08:23:41",
            "discharge_datetime": "2026-08-20 08:17:23",
            "discharge_dept_name": "胸外科",
        },
        documents=[
            _doc("admission_record", "2026-08-06 10:00:00", "主诉：发现肺结节。"),
            _doc(
                "senior_course_record",
                "2026-08-20 09:27:29",
                long_advice,
                chief_physician="合成张",
            ),
        ],
    )
    draft = draft_mod.prepare(mat)
    # 模拟模型合规去名输出 + 混入 1 条无依据编造项
    generated = {
        "entry": "主诉：发现肺结节。",
        "course": "住院期间完成检查与治疗。",
        "condition": "病情平稳，同意出院。",
        "advice": (
            "1. 胸外科门诊随访（每周一门诊），注意休息，加强营养，适当活动。\n"
            "2. 肿瘤科门诊随访，建议完善肺癌基因检测，术后3周行术后辅助化疗。\n"
            "3. 术后1月复查胸部增强CT，术后1年内每3个月复查一次，术后第2年每半年复查一次，以后每1年复查一次。\n"
            "4. 每天坚持慢跑5公里并自行加服维生素。"
        ),
    }
    assembled = qwen._assemble_flash_c(draft, generated, "qwen3.8-flash", 120)
    advice_field = next(f for f in assembled["fields"] if f["key"] == "advice")["text"]
    adm = assembled["verification"]["advice_admission"]

    assert assembled["generation"]["advice_blocked"] is False
    assert len(adm["verified_items"]) == 3
    assert len(adm["unverified_items"]) == 1
    assert "胸外科门诊随访" in advice_field
    assert "术后3周行术后辅助化疗" in advice_field
    assert "术后1月复查胸部增强CT" in advice_field
    assert "慢跑5公里" not in advice_field


def test_b4_formal_in_stay_consultation_pathology_does_not_trigger_back_inference_false_positive():
    """住院期内会诊已载明正式切除标本病理及 pTNM 分期（含“切缘未见癌”）时，不得误报 L1-PATHOLOGY-BACK-INFERENCE。"""
    consult_text = (
        "术后诊断:(右肺上叶):肺叶切除标本,浸润性肺腺癌,肿瘤大小3.0x2.0x1.5cm;"
        "——支气管切缘:未见癌;——肿瘤分级:中-低分化;——脉管侵犯:可见;——淋巴结:未见癌转移;"
        "——TNM分期:T2N1Mx。肿瘤科会诊意见:考虑右肺腺癌 pT2N1M0,建议术后3周辅助化疗。"
    )
    mat = _make_material(
        documents=[
            _doc("admission_record", "2026-06-01 09:00:00", "主诉：发现肺结节。"),
            _doc("consultation_record", "2026-06-08 15:00:00", consult_text),
            _doc("senior_course_record", "2026-06-10 08:30:00", "病情平稳，同意出院。出院后3周肿瘤科门诊复诊化疗。"),
        ],
    )
    draft = draft_mod.prepare(mat)
    assert draft.has_in_stay_pathology_dx is True
    errors = draft.check({
        "admission_dx": "肺结节",
        "entry": "主诉：发现肺结节。",
        "course": "住院期间行肺叶切除术，病理回报确诊浸润性肺腺癌，恢复平稳。",
        "discharge_dx": "合成肺部恶性肿瘤",
        "condition": "病情平稳。",
        "advice": "出院后3周肿瘤科门诊复诊化疗。",
        "medication": "无出院带药",
    })
    assert not any("倒推" in e for e in errors)

    # 对照：真正仅送检待回报时，仍必须拦截倒推
    pending_mat = _make_material(
        documents=[
            _doc("admission_record", "2026-06-01 09:00:00", "主诉：发现肺结节。"),
            _doc("daily_course_record", "2026-06-05 10:00:00", "术中标本已送检病理，病理诊断待回报。"),
        ],
    )
    pending_draft = draft_mod.prepare(pending_mat)
    assert pending_draft.has_in_stay_pathology_dx is False
    pending_errors = pending_draft.check({
        "admission_dx": "肺结节",
        "entry": "主诉：发现肺结节。",
        "course": "住院期间病理回报确诊浸润性肺腺癌。",
        "discharge_dx": "合成肺部恶性肿瘤",
        "condition": "病情平稳。",
        "advice": "出院后3周肿瘤科门诊复诊化疗。",
        "medication": "无出院带药",
    })
    assert any("倒推" in e for e in pending_errors)


# ---------------------------------------------------------------------------
# B5: 末次异常检验与复查状态输入提示 + 禁止无复查断言已纠正/间接推拔管提示词约束
# ---------------------------------------------------------------------------


def test_b5_payload_highlights_unresolved_abnormal_labs_and_prompt_forbids_unverified_correction():
    """末次异常检验无后续正常复查时必须清晰送入模型输入，且已复查正常项目不误列为未纠正。"""
    mat = _make_material(
        documents=[
            _doc("admission_record", "2026-06-01 09:00:00", "主诉：乏力3天。"),
            _doc("labtest_item_report", "2026-06-04 08:00:00", "*钾测定 2.88 mmol/L L",
                 item_name="*钾测定", result="2.88", unit="mmol/L", abnormal_indicator="L"),
            _doc("labtest_item_report", "2026-06-03 08:00:00", "白细胞计数 15.2 10^9/L H",
                 item_name="白细胞计数", result="15.2", unit="10^9/L", abnormal_indicator="H"),
            _doc("labtest_item_report", "2026-06-08 08:00:00", "白细胞计数 6.8 10^9/L",
                 item_name="白细胞计数", result="6.8", unit="10^9/L", abnormal_indicator=""),
        ],
    )
    draft = draft_mod.prepare(mat)
    pnames, idents, staff = privacy.collect_discharge_identities(mat)
    payload = qwen.build_flash_c_payload(
        mat, draft, identities=idents, patient_names=pnames, staff_names=staff,
    )
    unresolved = payload["末次仍异常检验"]
    assert any("钾测定" in item["项目"] and "2.88" in item["末次结果"] and item["检验相对日"] == "D4" for item in unresolved)
    assert all("白细胞" not in item["项目"] for item in unresolved)

    prompt = qwen.build_flash_c_prompt(payload)
    assert "末次仍异常检验" in prompt
    assert "严禁断言" in prompt and "已纠正" in prompt
    assert "反向断言" in prompt
    assert "引流管" in prompt or "导管已拔除" in prompt


# ---------------------------------------------------------------------------
# B6: 合法身份补全 + 准备/生成门禁完全一致（绝不降级脱敏保护）
# ---------------------------------------------------------------------------


def test_b6_load_material_resolves_patient_name_from_authorized_admission_record_and_patient_info(monkeypatch):
    """登记表缺姓名且无 mr 时，可从已授权 patient_information 或同就诊 admission_record 补齐身份且不读 discharge_record。"""
    engine = create_engine("sqlite://")
    monkeypatch.setattr(assembly, "engine", engine)
    monkeypatch.setattr(assembly, "DB_SCHEMA_MODE", "split")
    monkeypatch.setattr(assembly, "resolve_source_engine", lambda _schema: engine)
    monkeypatch.setattr(sources, "material_source_schema", lambda **_kwargs: "cdm")
    monkeypatch.setattr(sources, "load_current_documents", lambda **_kwargs: {"documents": [], "current_record": {}})
    monkeypatch.setattr(sources, "load_current_discharge_prescriptions", lambda **_kwargs: _empty_rx())

    with engine.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        conn.execute(text(
            "CREATE TABLE cdm.inpat_registration "
            "(institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, sex TEXT, age TEXT, admission_datetime TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO cdm.inpat_registration VALUES (:institute_id, :patient_id, :visit_id, NULL, '女', '91岁', '2026-09-22 23:43:11')"
        ), KEY)
        conn.execute(text(
            "CREATE TABLE cdm.admission_record "
            "(institute_id TEXT, patient_id TEXT, visit_id TEXT, name TEXT, inpat_no TEXT, mr_no TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO cdm.admission_record VALUES (:institute_id, :patient_id, :visit_id, '合成高龄患者', 'ZY9009', 'MR9009')"
        ), KEY)

    with assembly.clinical_connection.selected(clinical_sources.legacy_snapshot()):
        mat = sources.load_material(KEY)

    pnames, idents, _ = privacy.collect_discharge_identities(mat)
    assert "合成高龄患者" in pnames
    assert "ZY9009" in idents
    assert privacy.evaluate_identity_readiness(mat)["ready"] is True


def test_b6_prepare_and_generate_share_identical_identity_gate_when_identity_genuinely_missing(monkeypatch, tmp_path):
    """全量授权来源均缺患者姓名时：/prepare 明确标示 generation_gate.ready=False，/generate 同步返回 409 且零模型调用。"""
    monkeypatch.setenv("MEDQC_DISCHARGE_DRAFT_STORE_PATH", str(tmp_path / "b6_gate.sqlite3"))
    monkeypatch.setenv("MEDQC_DISCHARGE_PROVIDER", "alibaba")

    llm_called = []

    def fail_if_called(_model):
        llm_called.append(_model)
        raise AssertionError("身份缺失时严禁调用模型")

    monkeypatch.setattr(qwen, "_client", fail_if_called)

    mat_missing_id = _make_material(
        reg={"admission_datetime": "2026-06-01 08:30:00", "sex": "女", "age": "91岁"},
        frontpage={},
        patient_info={},
    )
    mat_missing_id.identity = dict(ws_api.KEY)
    client = ws_api._build_app(
        monkeypatch,
        lambda _ref: mat_missing_id,
        {"id": "doc-b6", "roles": ["doctor"], "institute_id": ws_api.KEY["institute_id"]},
    )

    prep_res = client.post("/api/v1/discharge-records/prepare", json=ws_api.KEY)
    assert prep_res.status_code == 200
    prep_data = prep_res.json()["data"]
    assert prep_data["generation_gate"]["ready"] is False
    assert prep_data["generation_gate"]["code"] == "missing_patient_identity"
    assert "患者身份上下文不完整" in prep_data["generation_gate"]["blocking_reason"]

    gen_res = client.post("/api/v1/discharge-records/generate", json={**ws_api.KEY, "model": "qwen3.8-flash"})
    assert gen_res.status_code == 409
    assert "患者身份上下文不完整" in gen_res.text
    assert llm_called == []

    # selector 同样保持一致的身份门禁
    draft = draft_mod.prepare(mat_missing_id)
    sel_ids, sel_status = asyncio.run(selector.select_facts(mat_missing_id, draft))
    assert sel_ids is None
    assert "患者身份上下文不完整" in sel_status


# ---------------------------------------------------------------------------
# FIX-02 专项 B 永久回归：D01 / D02 / D03 与 Standards 单一事实源去重
# ---------------------------------------------------------------------------


def test_fix02_d01_transfer_without_event_clock_and_backfilled_case_a_day_anchoring():
    """D01 + ERR-A-01：无转科时钟+既往史严禁拼出转科事件；补录转科文书按正文真实转科日归入 D4 且不放行截点后文书。"""
    # 1. 反例（Codex D01）：仅 source_submit_time + 既往史文本，无结构化转科时间也无正文转科时间 -> 严禁产出转科事件
    mat_no_clock = _make_material()
    mat_no_clock.documents.append(
        _doc(
            "transfer_out_record",
            "2026-06-06 10:00:00",
            "既往诊断慢性支气管炎。",
            record_time_source="source_submit_time",
            submit_datetime="2026-06-06 10:00:00",
        )
    )
    draft_no_clock = draft_mod.prepare(mat_no_clock)
    assert [f for f in draft_no_clock.facts if f.get("document_type") == "transfer_out_record"] == []
    assert all(
        d["document_type"] != "transfer_out_record"
        for d in draft_no_clock.meta["verification"]["document_index"]
    )

    # 2. 反例（纵深防御）：即使存在结构化 record_time，也不得将既往史句子回退抽取为转科事件摘录
    mat_hist = _make_material()
    mat_hist.documents.append(
        _doc("transfer_out_record", "2026-06-06 10:00:00", "既往诊断慢性支气管炎。")
    )
    draft_hist = draft_mod.prepare(mat_hist)
    assert [f for f in draft_hist.facts if f.get("document_type") == "transfer_out_record"] == []

    # 3. 正对照（Case-A ERR-A-01）：D6/D17 晚补录的转出/转入文书在 dated_docs、facts、病历材料中全部归入真实转科日 D4
    #    同时附带 1 份出院截点后补录的转科文书，验证绝不放行截点后文书
    mat_case_a = _make_material(
        reg={
            "name": "合成患者丙",
            "admission_datetime": "2026-06-28 17:44:00",
            "discharge_datetime": "2026-07-22 22:40:00",
            "discharge_dept_name": "重症医学科",
        },
        documents=[
            _doc("admission_record", "2026-06-28 18:00:00", "主诉：腹痛伴发热1天。"),
            _doc(
                "transfer_out_record",
                "2026-07-03 08:17:06",
                "合成患者丙，男，79岁。于2026年06月28日入住老年科，现因穿孔于2026年07月01日 11:53由老年科转入普通外科。",
                document_id="tx-out-d6",
                record_time_source="source_submit_time",
                submit_datetime="2026-07-03 08:17:06",
            ),
            _doc(
                "transfer_in_record",
                "2026-07-14 16:57:12",
                "合成患者丙，男，79岁。于2026年06月28日入住老年科，现因手术治疗于2026年07月01日11:53由老年科转入普通外科。",
                document_id="tx-in-d17",
                record_time_source="source_submit_time",
                submit_datetime="2026-07-14 16:57:12",
            ),
            _doc(
                "transfer_out_record",
                "2026-07-25 10:00:00",
                "于2026年07月02日 09:00由普通外科转入重症医学科。",
                document_id="tx-post-cutoff",
                record_time_source="source_submit_time",
                submit_datetime="2026-07-25 10:00:00",
            ),
        ],
    )
    draft_a = draft_mod.prepare(mat_case_a)
    doc_index = draft_a.meta["verification"]["document_index"]
    tx_index = [d for d in doc_index if d["document_type"] in {"transfer_out_record", "transfer_in_record"}]
    assert [d["document_id"] for d in tx_index] == ["tx-out-d6", "tx-in-d17"]
    assert all(d["day"] == 4 and d["time"].startswith("2026-07-01 11:53") for d in tx_index)
    assert all(d["document_id"] != "tx-post-cutoff" for d in doc_index)

    pnames, idents, staff = privacy.collect_discharge_identities(mat_case_a)
    payload = qwen.build_flash_c_payload(
        mat_case_a, draft_a, identities=idents, patient_names=pnames, staff_names=staff,
    )
    assert "D4" in payload["病历材料"]
    assert "转出" in payload["病历材料"]["D4"] and "转入" in payload["病历材料"]["D4"]
    assert "D6" not in payload["病历材料"]
    assert "D17" not in payload["病历材料"]


def test_fix02_d02_replay_excludes_post_cutoff_diagnosis_and_preserves_valid_controls():
    """D02：回放模式严格排除截点后形成的诊断（不得填 discharge_dx 或置 oncology=True），截点前与无时间戳诊断不受误伤。"""
    # 1. 正对照 A：无时间戳首页/出院诊断保留
    mat_no_ts = _make_material()
    draft_no_ts = draft_mod.prepare(mat_no_ts)
    assert draft_no_ts.direct["discharge_dx"] == ("合成肺部恶性肿瘤", "首页诊断")
    assert draft_no_ts.meta["oncology"] is True
    assert draft_no_ts.meta["verification"]["late_diagnosis"] is False

    # 2. 正对照 B：截点前诊断保留
    mat_before = _make_material()
    mat_before.diagnoses[0]["diagnosis_time"] = "2026-06-10 08:00:00"
    draft_before = draft_mod.prepare(mat_before)
    assert draft_before.direct["discharge_dx"] == ("合成肺部恶性肿瘤", "首页诊断")
    assert draft_before.meta["oncology"] is True
    assert draft_before.meta["verification"]["late_diagnosis"] is False

    # 3. 反例（Codex D02）：截点后诊断在回放模式严禁填入 discharge_dx 或触发 oncology=True，但保留晚发待核提示
    mat_late = _make_material()
    mat_late.diagnoses[0]["diagnosis_time"] = "2026-06-15 10:00:00"
    draft_late = draft_mod.prepare(mat_late)
    assert draft_late.meta["mode"] == "replay"
    assert draft_late.direct["discharge_dx"] == ("", "")
    assert draft_late.meta["oncology"] is False
    assert draft_late.meta["verification"]["late_diagnosis"] is True
    assert any("晚于出院时点" in w for w in draft_late.meta["warnings"])
    cov_late = coverage.build_material_coverage(mat_late, draft_late)
    dx_cov = next(s for s in cov_late["sources"] if s["source_key"] == "diagnoses")
    assert dx_cov["status"] == "unknown_coverage"

    # 4. 混合对照：保留截点前良性出院诊断，排除截点后肿瘤诊断
    mat_mixed = _make_material(
        diagnoses=[
            {
                "table": "mr_diagnosis", "diagnosis_type": "出院主要诊断", "diagnosis_no": "1",
                "diagnosis_main": "是", "diagnosis_name": "合成肺部感染", "diagnosis_code": "J18.9",
                "diagnosis_time": "2026-06-09 10:00:00",
            },
            {
                "table": "mr_diagnosis", "diagnosis_type": "出院其他诊断", "diagnosis_no": "2",
                "diagnosis_main": "否", "diagnosis_name": "合成肺部恶性肿瘤", "diagnosis_code": "C34.9",
                "diagnosis_time": "2026-06-15 10:00:00",
            },
        ]
    )
    draft_mixed = draft_mod.prepare(mat_mixed)
    assert draft_mixed.direct["discharge_dx"] == ("合成肺部感染", "首页诊断")
    assert draft_mixed.meta["oncology"] is False
    assert draft_mixed.meta["verification"]["late_diagnosis"] is True


def test_fix02_d03_advice_staff_redaction_preserves_parenthetical_follow_up_details():
    """D03：脱敏医护姓名时仅清理姓名/紧邻职称，严禁删除括号内随访时间/地点/剂量/条件；漏随访时间必拦截。"""
    original = "复查血常规（出院后一周，合成甲医师门诊）"
    cand = [{"quote": original}]

    # 1. 反例：丢掉括号内随访时间或改写随访时间必须拦截
    dropped_all = timeline.verify_advice_items("复查血常规", cand, staff_names=["合成甲"])
    assert dropped_all["verified_items"] == []
    assert dropped_all["unverified_items"]

    dropped_time = timeline.verify_advice_items("复查血常规（门诊复查）", cand, staff_names=["合成甲"])
    assert dropped_time["verified_items"] == []

    wrong_time = timeline.verify_advice_items("复查血常规（出院后两周，门诊复查）", cand, staff_names=["合成甲"])
    assert wrong_time["verified_items"] == []
    assert wrong_time["conflicts"][0]["status"] == "time_conflict"

    # 2. 正对照：保留完整随访时间与门诊信息（含脱敏去名变体）均通过核验
    for ok_text in (
        original,
        "复查血常规（出院后一周，门诊复查）",
        "复查血常规（出院后一周，门诊）",
        "复查血常规（出院后一周，医师门诊）",
    ):
        res = timeline.verify_advice_items(ok_text, cand, staff_names=["合成甲"])
        assert res["verified_items"] == [ok_text], f"expected pass for {ok_text!r}, got {res}"
        assert res["unverified_items"] == []

    # 3. 括号含剂量/条件时同样严禁删括号；仅含纯医护姓名+职称的括号去名后允许收拢空括号
    dose_orig = "口服合成药（每日1次，每次5mg，合成甲医师调整）"
    assert timeline.verify_advice_items("口服合成药", [{"quote": dose_orig}], staff_names=["合成甲"])["verified_items"] == []
    assert timeline.verify_advice_items(
        "口服合成药（每日1次，每次5mg，调整）", [{"quote": dose_orig}], staff_names=["合成甲"]
    )["verified_items"]

    staff_only_orig = "复查血常规（合成甲医师）"
    assert timeline.verify_advice_items("复查血常规", [{"quote": staff_only_orig}], staff_names=["合成甲"])["verified_items"] == ["复查血常规"]


def test_fix02_standards_single_source_of_truth_grace_and_identity_readiness(monkeypatch):
    """Standards 单一事实源去重回归：facts/coverage 共用同日宽限 helper；selector/privacy 共用 evaluate_identity_readiness。"""
    # 1. coverage 与 facts 共用 select_same_day_post_cutoff_grace_items，乱序双份出院后查房均只取最早 1 份
    assert coverage.select_same_day_post_cutoff_grace_items is facts_mod.select_same_day_post_cutoff_grace_items
    mat = _make_material(
        reg={
            "name": "合成宽限患者",
            "admission_datetime": "2026-08-06 08:23:41",
            "discharge_datetime": "2026-08-20 08:17:23",
            "discharge_dept_name": "胸外科",
        },
        documents=[
            _doc("admission_record", "2026-08-06 10:00:00", "主诉：咳嗽。"),
            # 故意把更晚的 10:30 放在 09:20 前面，验证两者按时间排序一致仅纳入最早 09:20
            _doc(
                "senior_course_record",
                "2026-08-20 10:30:00",
                "今日查房，病情平稳，同意出院。",
                document_id="sr-later-grace",
            ),
            _doc(
                "senior_course_record",
                "2026-08-20 09:20:00",
                "今日查房，一般情况可，予以办理出院。",
                document_id="sr-earlier-grace",
            ),
        ],
    )
    draft = draft_mod.prepare(mat)
    idx_ids = [d["document_id"] for d in draft.meta["verification"]["document_index"]]
    assert "sr-earlier-grace" in idx_ids
    assert "sr-later-grace" not in idx_ids

    cov = coverage.build_material_coverage(mat, draft)
    course_cov = next(s for s in cov["sources"] if s["source_key"] == "course_records")
    assert course_cov["count"] == 1
    assert course_cov["latest_time"].startswith("2026-08-20 09:20")

    # 2. selector.select_facts 直接复用 privacy.evaluate_identity_readiness
    assert selector.evaluate_identity_readiness is privacy.evaluate_identity_readiness
    calls: list[Any] = []
    orig_eval = privacy.evaluate_identity_readiness

    def spy_eval(material_arg, *, patient_names=None):
        calls.append(patient_names)
        return orig_eval(material_arg, patient_names=patient_names)

    monkeypatch.setattr(selector, "evaluate_identity_readiness", spy_eval)
    mat_missing = _make_material(
        reg={"admission_datetime": "2026-06-01 08:30:00", "discharge_datetime": "2026-06-10 09:00:00"},
        frontpage={},
        patient_info={},
    )
    draft_missing = draft_mod.prepare(mat_missing)
    sel_ids, sel_status = asyncio.run(selector.select_facts(mat_missing, draft_missing))
    assert sel_ids is None
    assert sel_status == orig_eval(mat_missing)["blocking_reason"]
    assert len(calls) == 1

    # 3. 确认 privacy.py 原有隐私拦截强度 100% 未放松
    bad_rules = privacy.inspect_model_output_privacy(
        {"course": "患者合成宽限患者于2026-08-06在成都华西医院由王明医师诊治。"},
        identities=("SYN-INST", "SYN-PAT-01", "SYN-VIS-01", "合成宽限患者"),
        staff_names=("王明",),
    )
    assert {"known_identity", "known_staff_name", "absolute_date", "specific_hospital_name"}.issubset(set(bad_rules))

"""V1.5 MDT 接入医生工作台后端契约与 Codex 复审反例永久回归单元测试。

覆盖：
1. 8 类临床来源 7 态覆盖契约（全诊断表缺失 -> not_integrated、部分缺失 -> unknown_coverage、
   不因其他文书存在臆断本类文书 empty_confirmed、病理无明确送检依据绝不臆断待回报）
2. 标本来源冲突多检验单隔离，禁止计算涨跌百分比、临床方向与可插入趋势文本
3. MDT 历史回放检验趋势严格按 cutoff_time 裁剪，不混入截止时间之后记录
4. GenerateRequest 并发基准 expected_material_id / expected_revision 配对校验与路由 409 原子转发
5. 正式导出与同源 JSON 导出（院外/远程脱敏、第四章完整性、默认排除 extra_hints/rule_hints 且元数据声明与实际一致）
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.schemas.mdt_material import GenerateRequest
from app.services.clinical_lab_trends import build_lab_trends
from app.services.mdt_material import clues, sources as mdt_sources
from app.services.mdt_material.export import ExportOptions, ReviewedMaterial, build_export_view, render_export
from app.services.mdt_material.repository import RevisionConflictError
from app.services.mdt_material.snapshot import Snapshot
from app.services.mdt_material.sources import SourceSet


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text)


def test_prepare_case_emits_honest_7_state_source_coverage():
    snap = Snapshot(
        anchors=[],
        default_anchor_record_id=None,
        default_mode="replay",
        mode="replay",
        anchor=None,
        cutoff_time=_dt("2026-08-19T20:00:00+08:00"),
        admission_time=_dt("2026-08-06T08:00:00+08:00"),
        discharge_time=_dt("2026-08-20T10:00:00+08:00"),
        documents=[
            {
                "document_id": "DOC-ADM-1",
                "aliases": (),
                "kind": "admission_record",
                "category": "admission",
                "tier": "intensive",
                "dt": _dt("2026-08-06T10:00:00+08:00"),
                "content": "主诉：体检发现右肺结节。",
            },
            {
                "document_id": "DOC-C-1",
                "aliases": (),
                "kind": "daily_course_record",
                "category": "course",
                "tier": "light",
                "dt": _dt("2026-08-10T09:00:00+08:00"),
                "content": "患者病情平稳。",
            },
        ],
        warnings=[],
    )
    sources = SourceSet(
        availability={"lab": "available", "exam": "empty", "drug_order": "missing"},
        labs=[
            {
                "item_code": "K",
                "item_name": "钾",
                "value": "3.12",
                "unit": "mmol/L",
                "abnormal_indicator": "L",
                "report_time": _dt("2026-08-18T07:30:00+08:00"),
                "available_at": _dt("2026-08-18T07:30:00+08:00"),
            }
        ],
        exams=[],
        orders=[],
        binding_key="bind-1",
        missing_tables=("inpat_drug_order", "pathology_exam_report"),
        diagnoses=[{"diagnosis_name": "右肺结节"}],
    )

    prepared = clues.prepare_case(
        identity={"institute_id": "I1", "patient_id": "P1", "visit_id": "V1"},
        registration={"admission_dept_name": "胸外科"},
        snap=snap,
        sources=sources,
        qc_result=None,
    )

    by_key = {item.source_key: item for item in prepared.source_coverage}
    assert set(by_key.keys()) == {
        "admission_record",
        "course_records",
        "diagnoses",
        "lab_reports",
        "pathology_reports",
        "exam_reports",
        "drug_orders",
        "consultations",
    }
    assert by_key["admission_record"].status == "available"
    assert by_key["admission_record"].count == 1
    assert by_key["diagnoses"].status == "available"
    assert by_key["lab_reports"].status == "available"
    assert by_key["exam_reports"].status == "empty_confirmed"
    assert by_key["pathology_reports"].status == "not_integrated"
    assert by_key["drug_orders"].status == "not_integrated"
    # 不因存在入院/病程文书而推断会诊记录表已确认无记录
    assert by_key["consultations"].status == "unknown_coverage"
    assert prepared.lab_trends is not None
    assert len(prepared.lab_trends["items"]) == 1


def test_load_sources_propagates_missing_diagnosis_tables_to_not_integrated(monkeypatch):
    def fake_read(identity, names, optional=(), **kwargs):
        return "local", {**{k: [] for k in names}, **{k: None for k in optional}}

    monkeypatch.setattr(mdt_sources, "_read", fake_read)
    src = mdt_sources.load_sources(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        cutoff_time=_dt("2026-08-19T20:00:00+08:00"),
    )
    cov = {it.source_key: it.status for it in clues._build_source_coverage(SimpleNamespace(documents=[]), src)}
    assert cov["diagnoses"] == "not_integrated"
    assert cov["admission_record"] == "unknown_coverage"
    assert cov["consultations"] == "unknown_coverage"
    assert cov["lab_reports"] == "empty_confirmed"

    # 部分诊断表缺失且无诊断时，判定 unknown_coverage 而非 empty_confirmed
    def fake_partial(identity, names, optional=(), **kwargs):
        out = {**{k: [] for k in names}, **{k: [] for k in optional}}
        out["diagnosis"] = None
        return "local", out

    monkeypatch.setattr(mdt_sources, "_read", fake_partial)
    src_partial = mdt_sources.load_sources(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        cutoff_time=_dt("2026-08-19T20:00:00+08:00"),
    )
    cov_partial = {
        it.source_key: it.status
        for it in clues._build_source_coverage(SimpleNamespace(documents=[]), src_partial)
    }
    assert cov_partial["diagnoses"] == "unknown_coverage"


def test_prepare_case_pathology_never_guesses_pending_without_sampling_evidence():
    snap = Snapshot(
        anchors=[],
        default_anchor_record_id=None,
        default_mode="live",
        mode="live",
        anchor=None,
        cutoff_time=_dt("2026-08-19T20:00:00+08:00"),
        admission_time=_dt("2026-08-06T08:00:00+08:00"),
        discharge_time=None,
        documents=[],
        warnings=[],
    )
    sources = SourceSet(
        availability={"lab": "empty", "exam": "empty", "drug_order": "empty"},
        labs=[],
        exams=[],
        orders=[],
        binding_key="bind-2",
        missing_tables=(),
        diagnoses=[],
    )
    prepared = clues.prepare_case(
        identity={"institute_id": "I1", "patient_id": "P1", "visit_id": "V1"},
        registration={"admission_dept_name": "胸外科"},
        snap=snap,
        sources=sources,
        qc_result=None,
    )
    by_key = {item.source_key: item for item in prepared.source_coverage}
    assert by_key["pathology_reports"].status == "empty_confirmed"
    assert by_key["admission_record"].status == "unknown_coverage"


def test_conflicting_specimens_do_not_merge_or_compute_trend():
    docs = []
    for idx, (master_spec, detail_spec, val, flag) in enumerate(
        [("血清", "尿液", "3.1", "L"), ("尿液", "血清", "4.8", "N")],
        1,
    ):
        tid = f"T-{idx}"
        docs.append({"document_type": "labtest_master", "document_id": f"M{idx}", "raw": {"test_id": tid, "specimen": master_spec}})
        docs.append(
            {
                "document_id": f"D{idx}",
                "document_type": "labtest_item_report",
                "title": "检验报告",
                "time": f"2026-03-0{idx} 08:00:00",
                "raw": {
                    "item_name": "钾",
                    "result": val,
                    "unit": "mmol/L",
                    "specimen": detail_spec,
                    "report_time": f"2026-03-0{idx} 08:00:00",
                    "abnormal_indicator": flag,
                    "test_id": tid,
                },
            }
        )
    res_fwd = build_lab_trends(docs)
    res_rev = build_lab_trends(list(reversed(docs)))
    assert len(res_fwd["items"]) == 1
    assert len(res_rev["items"]) == 1
    for item in (res_fwd["items"][0], res_rev["items"][0]):
        assert item["specimen"] == "来源冲突（待核）"
        assert item["specimen_status"] == "conflict"
        assert item["point_count"] == 2
        assert item["is_comparable"] is False
        assert item["comparability_blocked_reason"] == "specimen_conflict"
        assert "%" not in item["numeric_change"]
        assert "->" not in item["numeric_change"]
        assert item["clinical_direction"] == "仅展示原值"
        assert item["reference_shift"] == "待核对（标本冲突）"
        assert item["latest_comparison"]["is_comparable"] is False
        assert item["latest_comparison"]["delta"] == ""
        assert item["insert_text"] == ""
    assert "3.1 mmol/L" in res_fwd["items"][0]["numeric_change"] and "4.8 mmol/L" in res_fwd["items"][0]["numeric_change"]
    assert res_fwd["items"][0]["numeric_change"] == res_rev["items"][0]["numeric_change"]


def test_build_mdt_lab_trends_strictly_excludes_post_cutoff_labs():
    labs = [
        {
            "fact_id": "L1",
            "item_code": "K",
            "item_name": "钾",
            "specimen": "血清",
            "value": "3.12",
            "unit": "mmol/L",
            "abnormal_indicator": "L",
            "report_time": "2026-08-18T08:00:00+08:00",
        },
        {
            "fact_id": "L2",
            "item_code": "K",
            "item_name": "钾",
            "specimen": "血清",
            "value": "4.90",
            "unit": "mmol/L",
            "abnormal_indicator": "N",
            "report_time": "2026-08-20T08:00:00+08:00",
        },
    ]
    trends = clues.build_mdt_lab_trends(
        labs,
        admission_time="2026-08-06T08:00:00+08:00",
        cutoff_time="2026-08-19T20:00:00+08:00",
    )
    assert len(trends["items"]) == 1
    assert trends["items"][0]["point_count"] == 1
    assert trends["items"][0]["numeric_change"] == "3.12 mmol/L（单次检测）"
    assert "4.90" not in json.dumps(trends, ensure_ascii=False)


def test_generate_request_requires_paired_expected_revision():
    base = {
        "institute_id": "I1",
        "patient_id": "P1",
        "visit_id": "V1",
        "mode": "replay",
        "anchor": {"anchor_type": "consultation", "anchor_record_id": "C1"},
        "cutoff_time": "2026-08-19T20:00:00+08:00",
        "source_content_hash": "a" * 64,
        "source_token": "tok-1234",
        "discussion_points": [{"text": "下一步抗凝时机？", "origin": "doctor"}],
        "departments": ["呼吸内科"],
        "length": "standard",
        "scene": "internal",
        "confirmed": True,
    }
    req_plain = GenerateRequest(**base)
    assert req_plain.expected_material_id is None
    assert req_plain.expected_revision is None

    req_paired = GenerateRequest(**base, expected_material_id="MDT-1", expected_revision=3)
    assert req_paired.expected_material_id == "MDT-1"
    assert req_paired.expected_revision == 3

    with pytest.raises(ValidationError):
        GenerateRequest(**base, expected_material_id="MDT-1")
    with pytest.raises(ValidationError):
        GenerateRequest(**base, expected_revision=3)


def test_submit_passes_expected_revision_atomically_to_repository_and_maps_409(monkeypatch):
    from fastapi import HTTPException, Request, Response
    from app.routers import mdt_materials

    class _FakeRepo:
        def __init__(self, current_rev: int):
            self.current_rev = current_rev
            self.calls: list[dict] = []

        def submit_material(
            self,
            *,
            actor_id,
            source_id,
            binding,
            request,
            expected_material_id=None,
            expected_revision=None,
            director=False,
        ):
            self.calls.append(
                {
                    "actor_id": actor_id,
                    "expected_material_id": expected_material_id,
                    "expected_revision": expected_revision,
                    "director": director,
                }
            )
            if expected_material_id is not None and expected_revision != self.current_rev:
                raise RevisionConflictError("mdt_revision_conflict")
            return {"job_id": "J1", "material_id": "M2"}

    class _FakeCtx:
        class _Snap:
            cutoff_time = _dt("2026-08-19T20:00:00+08:00")

        class _Sources:
            binding_key = "bind-1"

        snapshot = _Snap()
        sources = _Sources()

    monkeypatch.setattr(
        mdt_materials,
        "_access",
        lambda req, user, body=None: (
            {"institute_id": "I1", "patient_id": "P1", "visit_id": "V1"},
            {"doctor"},
            {"actor_id": "u1", "source_id": "src-1", "binding": "bind-1"},
        ),
    )
    monkeypatch.setattr(mdt_materials.context, "revalidate", lambda *a, **k: _FakeCtx())
    monkeypatch.setattr(mdt_materials, "reauthorize", lambda *a, **k: None)

    req = Request({"type": "http", "method": "POST", "path": "/api/v1/mdt/materials", "headers": [], "query_string": b""})
    resp = Response()
    body = GenerateRequest(
        institute_id="I1",
        patient_id="P1",
        visit_id="V1",
        mode="replay",
        anchor={"anchor_type": "consultation", "anchor_record_id": "C1"},
        cutoff_time="2026-08-19T20:00:00+08:00",
        source_content_hash="a" * 64,
        source_token="tok-1234",
        discussion_points=[{"text": "下一步抗凝时机？", "origin": "doctor"}],
        departments=["呼吸内科"],
        length="standard",
        scene="internal",
        confirmed=True,
        expected_material_id="M1",
        expected_revision=3,
    )

    stale_repo = _FakeRepo(current_rev=4)
    monkeypatch.setattr(mdt_materials, "repository", lambda: stale_repo)
    with pytest.raises(HTTPException) as exc_info:
        mdt_materials.submit(req, resp, body, user={"id": "u1"})
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "mdt_revision_conflict"
    assert stale_repo.calls[0]["expected_material_id"] == "M1"
    assert stale_repo.calls[0]["expected_revision"] == 3

    fresh_repo = _FakeRepo(current_rev=3)
    monkeypatch.setattr(mdt_materials, "repository", lambda: fresh_repo)
    out = mdt_materials.submit(req, resp, body, user={"id": "u1"})
    assert out["data"]["material_id"] == "M2"


def test_export_json_renders_same_source_payload_with_non_electronic_signature():
    content = {
        "schema_version": "mdt-v3",
        "patient_info": {
            "department": "胸外科",
            "sex": "女",
            "age": "72岁",
            "admission_time": "2026-08-06T08:00:00+08:00",
            "hospital_days": 14,
        },
        "title": {"block_id": "b-title-1", "text": "右肺结节术后抗感染与抗凝评估", "fact_ids": []},
        "discussion_points": [{"text": "抗凝时机评估？", "origin": "doctor"}],
        "departments": ["呼吸内科", "感染科"],
        "summary": [{"block_id": "b-s-1", "text": "2026-08-18 复查胸部CT提示好转。", "inferred": True, "fact_ids": ["F1"]}],
        "course": [{"block_id": "b-c-1", "text": "术后出现小腿肌间静脉血栓。", "inferred": False, "fact_ids": ["F2"]}],
        "raw_diagnoses": [{"diagnosis_name": "右肺结节", "diagnosis_type": "入院诊断", "diagnosis_source": "入院记录"}],
        "diagnoses": [],
        "key_findings": [],
        "treatment": [],
        "prior_consults": [],
        "raw_consultations": [],
        "surgeries": [],
        "labs": [],
        "exams": [],
        "orders": [],
        "stopped_orders": [],
        "issues": [
            {
                "point_index": 1,
                "conflict": {"block_id": "b-is-1", "text": "抗凝与出血风险权衡", "inferred": True, "fact_ids": ["F2"]},
                "evidence": [{"block_id": "b-ev-1", "text": "超声示肌间静脉血栓", "inferred": False, "fact_ids": ["F2"]}],
                "ask_departments": ["呼吸内科"],
            }
        ],
        "extra_hints": [{"block_id": "b-eh-1", "text": "内部辅助提示不应默认导出", "inferred": True, "fact_ids": []}],
        "rule_hints": [],
        "dept_focus": [],
        "mdt_opinion": {"block_id": "b-opinion-1", "text": "继续抗凝并监测血红蛋白。", "fact_ids": []},
        "gaps": {"qc": ["合成质控提示甲"], "department_checklist": []},
        "warnings": ["合成系统提示乙"],
    }

    # 1. 院内 JSON 导出：验证 metadata 声明与实际内容完全一致
    mat_internal = ReviewedMaterial(
        content=content,
        version=1,
        revision=4,
        scene="internal",
        mode="replay",
        cutoff=_dt("2026-08-19T20:00:00+08:00"),
        admission_time=_dt("2026-08-06T08:00:00+08:00"),
        declaration="非电子签名声明",
        exporter="doctor_a",
        department="胸外科",
        exported_at=datetime(2026, 8, 19, 21, 0, tzinfo=timezone.utc),
    )
    view_int = build_export_view(mat_internal, ExportOptions(format="json", revision=4, with_ai_appendix=False))
    parsed_int = json.loads(render_export(view_int, "json").decode("utf-8"))

    assert parsed_int["non_electronic_signature"] is True
    assert parsed_int["export_scope"]["default_excluded_fields"] == ["extra_hints", "rule_hints"]
    assert parsed_int["export_scope"]["included_clinical_notices"] == ["gaps", "warnings"]
    assert [s["section_index"] for s in parsed_int["sections"]] == [1, 2, 3, 4, 5, 6]
    sec4_text = "\n".join(parsed_int["sections"][3]["paragraphs"])
    assert "抗凝时机评估？" in sec4_text
    assert "呼吸内科" in sec4_text
    assert "抗凝与出血风险权衡" in sec4_text
    assert "内部辅助提示不应默认导出" not in json.dumps(parsed_int, ensure_ascii=False)
    assert content["gaps"]["qc"][0] in "\n".join(parsed_int["sections"][4]["paragraphs"])
    assert content["warnings"][0] in "\n".join(parsed_int["sections"][4]["paragraphs"])
    assert "继续抗凝并监测血红蛋白。" in "\n".join(parsed_int["sections"][5]["paragraphs"])

    # 2. 院外与远程 JSON 导出：验证绝对日期脱敏为相对住院日
    for scene in ("external", "remote"):
        mat_ext = ReviewedMaterial(
            content=content,
            version=1,
            revision=4,
            scene=scene,
            mode="replay",
            cutoff=_dt("2026-08-19T20:00:00+08:00"),
            admission_time=_dt("2026-08-06T08:00:00+08:00"),
            declaration="非电子签名声明",
            exporter="主管医师",
            department="胸外科",
            exported_at=datetime(2026, 8, 19, 21, 0, tzinfo=timezone.utc),
            patient_ids=("SYN-V01",),
        )
        view_ext = build_export_view(mat_ext, ExportOptions(format="json", revision=4, with_ai_appendix=False))
        parsed_ext = json.loads(render_export(view_ext, "json").decode("utf-8"))
        sec2_text = "\n".join(parsed_ext["sections"][1]["paragraphs"])
        assert "2026-08-18" not in sec2_text
        assert "入院第 13 天" in sec2_text

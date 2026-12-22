"""V1.5 MDT 接入医生工作台后端契约单元测试。

覆盖：
1. 8 类临床来源 7 态覆盖契约（绝不把缺表或未查到冒充齐全，病理无明确送检证据不臆断待回报）
2. GenerateRequest 并发基准 expected_material_id / expected_revision 配对校验与 409 冲突保护
3. 同源结构化 JSON 导出（non_electronic_signature: True 与 default_excluded_fields 边界）
"""

from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest
from pydantic import ValidationError

from app.schemas.mdt_material import GenerateRequest
from app.services.mdt_material.clues import prepare_case
from app.services.mdt_material.export import ExportOptions, ReviewedMaterial, build_export_view, render_export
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
                "available_at": _dt("2026-08-18T07:30:00+08:00"),
            }
        ],
        exams=[],
        orders=[],
        binding_key="bind-1",
        missing_tables=("inpat_drug_order", "pathology_exam_report"),
        diagnoses=[{"diagnosis_name": "右肺结节"}],
    )

    prepared = prepare_case(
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
    assert by_key["consultations"].status == "empty_confirmed"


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
    prepared = prepare_case(
        identity={"institute_id": "I1", "patient_id": "P1", "visit_id": "V1"},
        registration={"admission_dept_name": "胸外科"},
        snap=snap,
        sources=sources,
        qc_result=None,
    )
    by_key = {item.source_key: item for item in prepared.source_coverage}
    assert by_key["pathology_reports"].status == "empty_confirmed"
    assert by_key["admission_record"].status == "unknown_coverage"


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
    # 两者均省略可通过
    req_plain = GenerateRequest(**base)
    assert req_plain.expected_material_id is None
    assert req_plain.expected_revision is None

    # 两者成对提供可通过
    req_paired = GenerateRequest(**base, expected_material_id="MDT-1", expected_revision=3)
    assert req_paired.expected_material_id == "MDT-1"
    assert req_paired.expected_revision == 3

    # 只传其一必须拒绝
    with pytest.raises(ValidationError):
        GenerateRequest(**base, expected_material_id="MDT-1")
    with pytest.raises(ValidationError):
        GenerateRequest(**base, expected_revision=3)


def test_submit_rejects_stale_expected_revision_with_409(monkeypatch):
    from fastapi import HTTPException, Request, Response
    from app.routers import mdt_materials

    class _FakeRepo:
        def __init__(self, rev: int):
            self.rev = rev
            self.submitted = False

        def get_material(self, material_id, *, actor_id, source_id, binding, identity):
            assert actor_id == "u1"
            assert source_id == "src-1"
            assert binding == "bind-1"
            assert identity["visit_id"] == "V1"
            return {"material_id": material_id, "revision": self.rev}

        def submit_material(self, **kwargs):
            self.submitted = True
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
            ["doctor"],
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

    # 修订号已前进到 4，携带旧基准 3 必须 409 拒绝且不得入队
    stale_repo = _FakeRepo(rev=4)
    monkeypatch.setattr(mdt_materials, "repository", lambda: stale_repo)
    with pytest.raises(HTTPException) as exc_info:
        mdt_materials.submit(req, resp, body, user={"id": "u1"})
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "mdt_revision_conflict"
    assert stale_repo.submitted is False

    # 修订号一致（3 == 3）放行提交
    fresh_repo = _FakeRepo(rev=3)
    monkeypatch.setattr(mdt_materials, "repository", lambda: fresh_repo)
    out = mdt_materials.submit(req, resp, body, user={"id": "u1"})
    assert fresh_repo.submitted is True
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
        "summary": [{"block_id": "b-s-1", "text": "患者右肺上叶切除术后。", "inferred": True, "fact_ids": ["F1"]}],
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
                "evidence": [],
                "ask_departments": ["呼吸内科"],
            }
        ],
        "extra_hints": [{"block_id": "b-eh-1", "text": "内部辅助提示不应默认导出", "inferred": True, "fact_ids": []}],
        "rule_hints": [],
        "dept_focus": [],
        "mdt_opinion": {"block_id": "b-opinion-1", "text": "继续抗凝并监测血红蛋白。", "fact_ids": []},
        "gaps": {"qc": [], "department_checklist": []},
        "warnings": [],
    }
    mat = ReviewedMaterial(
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
    view = build_export_view(mat, ExportOptions(format="json", revision=4, with_ai_appendix=False))
    raw = render_export(view, "json")
    parsed = json.loads(raw.decode("utf-8"))

    assert parsed["non_electronic_signature"] is True
    assert "extra_hints" in parsed["export_scope"]["default_excluded_fields"]
    assert "右肺结节术后抗感染与抗凝评估" in parsed["title"]
    assert len(parsed["sections"]) >= 4
    joined = json.dumps(parsed, ensure_ascii=False)
    assert "继续抗凝并监测血红蛋白" in joined
    assert "内部辅助提示不应默认导出" not in joined

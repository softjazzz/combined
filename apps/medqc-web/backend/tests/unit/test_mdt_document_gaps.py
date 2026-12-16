"""使用合成文书与报告，核对第 9 节仅陈述截止前可见的资料。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services.mdt_material import pipeline
from app.services.mdt_material.document_gaps import document_gaps
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.sources import SourceSet, _reports

_OP = "surgery_record"
_POST = "postsurg_firstcourse_record"
_PATH = "pathology_exam_report"
_EARLY = "2026-08-02 09:00:00"
_CUTOFF = "2026-08-02 12:00:00"


def _snapshot(*rows):
    return build_snapshot(
        [
            {
                "document_id": f"private-{i}",
                "document_type": kind,
                "content": body,
                "record_time": _EARLY,
                "available_at": available[0] if available else _EARLY,
            }
            for i, (kind, body, *available) in enumerate(rows)
        ],
        {"admission_datetime": "2026-08-01 08:00:00"},
        now=datetime(2026, 8, 3),
        cutoff_time=datetime.fromisoformat(_CUTOFF),
    )


def _sources(*exams, missing=()):
    return SourceSet({}, [], list(exams), [], "synthetic", missing)


def test_postoperative_note_checks_only_visible_surgery_record():
    post = (_POST, "合成术后观察记录。")
    operation = (_OP, "合成手术经过。")
    gaps = document_gaps(_snapshot(post), _sources())
    assert gaps == ["已见术后首次病程记录，截止前未见手术记录，请核对手术文书。"]
    assert document_gaps(_snapshot(post, (*operation, _CUTOFF)), _sources()) == gaps
    assert not document_gaps(_snapshot(post, operation), _sources())
    assert not document_gaps(_snapshot((*post, _CUTOFF)), _sources())


@pytest.mark.parametrize(
    "rows",
    [
        [("presurg_discussion", "术中标本送病理。"), ("presurg_summary", "计划手术。")],
        [("daily_course_record", "提及术后首次病程记录。")],
        [(_OP, "拟行手术，标本送病理。")],
        [(_OP, "家属拒绝标本送病检。标本未送病理。")],
        [(_OP, "标本送病理，实际未执行。")],
        [(_OP, "标本送检。术中取材。")],
        [(_OP, "标本送病理。"), (_OP, "另一次手术。")],
        [(_POST, "术后记录甲。"), (_POST, "术后记录乙。")],
        [(_POST, "合并记录。"), (_OP, "合并记录。")],
        [(_POST, "术后观察。"), ("operation_record", "来源不明。")],
        [(_OP, "标本送病检。"), ("daily_course_record", "病理报告提示合成结果。")],
    ],
)
def test_no_inference_from_plans_ambiguous_records_or_possible_results(rows):
    assert not document_gaps(_snapshot(*rows), _sources())


def test_pathology_availability_and_report_cutoff():
    snap = _snapshot((_OP, "手术经过：切除病灶，标本已送病理检查。"))
    report = {"pathology_exam_id": "private-report", "diagnosis": "合成结论", "report_time": _EARLY}
    before = list(_reports(_PATH, [report], snap.cutoff_time))
    late = list(_reports(_PATH, [dict(report, review_datetime=_CUTOFF)], snap.cutoff_time))
    assert not document_gaps(snap, _sources(*before))
    assert not document_gaps(snap, _sources({"exam_name": "组织病理学检查"}))
    assert not document_gaps(snap, SourceSet({}, [{"item_name": "病理检查"}], [], [], "synthetic"))
    assert "病理报告来源不可用" in document_gaps(snap, _sources(missing=(_PATH,)))[0]
    gaps = document_gaps(snap, _sources(*late))
    assert gaps == ["手术记录载有标本送病理，截止前未见病理报告，请核对报告是否已回。"]
    assert gaps == document_gaps(snap, _sources({"exam_name": "超声检查"}))


def test_document_gap_preserves_saved_qc_and_six_checklist_items(monkeypatch):
    snap = _snapshot((_OP, "姓名：合成甲。标本送病检。术毕平稳。"))
    prepared = SimpleNamespace(
        warnings=[], gaps=SimpleNamespace(qc=["资料不足"], department_checklist=["检验缺项"])
    )
    monkeypatch.setitem(pipeline.DEPT_CHECKLIST, "合成科", [(str(i), ["其他"]) for i in range(7)])
    calls = []

    async def gateway(stage, payload, *args, **kwargs):
        calls.append(stage)
        assert "合成甲" not in str(payload) and "标本送病检" not in str(payload)
        block = {"text": "术毕平稳", "fact_ids": ["F001"]}
        return {
            "title": block,
            "summary": [block],
            "course": [block],
            "diagnoses": [block],
            "issues": [{"point_index": 1, "conflict": block, "evidence": [block]}],
        }

    monkeypatch.setattr(pipeline, "call_json", gateway)
    out = asyncio.run(
        pipeline.generate_draft(
            snapshot=snap,
            sources=_sources(),
            prepared=prepared,
            inputs={
                "discussion_points": [{"text": "核对资料", "origin": "doctor"}],
                "departments": ["合成科"],
                "length": "standard",
            },
            facts=[{"fact_id": "F001", "document_id": "private-0", "quote": "术毕平稳"}],
            nominations={"rules": [], "anomalies": []},
            identity=object(),
            client=object(),
        )
    )
    assert calls == ["draft"]
    gaps = out["content_json"]["gaps"]
    assert gaps["qc"] == ["资料不足"]
    assert gaps["department_checklist"] == [
        "检验缺项",
        "手术记录载有标本送病理，截止前未见病理报告，请核对报告是否已回。",
        *(f"合成科 · {i}（病历未见）" for i in range(6)),
    ]
    assert prepared.gaps.department_checklist == ["检验缺项"]
    assert len(out["stats_json"]["checklist_not_found"]) == 7

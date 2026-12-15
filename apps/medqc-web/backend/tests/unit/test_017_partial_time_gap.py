"""017 部分记录缺时不能遮蔽已被完整文书证明的复制。"""

import pytest

from app.services.luxian_0609.course_quality.rules_016_017 import (
    _assess_copy,
    _selected_copy_document_refs,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)


_BODY = "患者持续咳嗽伴活动后气促，双肺呼吸音粗，可闻及湿性啰音，继续抗感染及化痰治疗，复查血常规和胸部影像。"
_OTHER = "术后切口干燥无渗出，胃肠功能逐渐恢复，已经开始下床行走，今日更换敷料并指导康复训练，逐步增加清淡饮食。"


def _documents(right_body=_BODY, valid_count=2, missing_first=False):
    valid = [
        {"document_id": "round-1", "record_time": "2026-01-01 08:00:00", "record_content": _BODY},
        {"document_id": "round-2", "record_time": "2026-01-02 08:00:00", "record_content": right_body},
    ][:valid_count]
    missing = {"document_id": "round-missing", "record_content": _BODY}
    return {"daily_course_record": [missing, *valid] if missing_first else [*valid, missing], "senior_course_record": []}


@pytest.mark.parametrize("missing_first", [False, True])
def test_missing_time_does_not_hide_deterministic_copy(missing_first):
    docs = _documents(missing_first=missing_first)
    outcome = _assess_copy(docs, source_complete=True)
    assert (outcome.status, outcome.reason_code) == ("non_compliant", "copy_similarity_threshold_exceeded")
    assert outcome.safe_metadata["comparable_document_count"] == 2
    assert outcome.safe_metadata["missing_time_document_count"] == 1
    assert outcome.safe_metadata["precise_pair_count"] == 1

    def reader(**kwargs):
        source = kwargs["source_key"]
        return SnapshotSourceRows.create(source_key=source, rows=docs.get(source, []), truncated=False, limit_rows=50)

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-12-01-02",), institute_id="I", patient_id="P", visit_id="V",
        source_schema=None, created_at="2026-01-09T09:00:00+08:00", row_reader=reader,
    )
    selected = _selected_copy_document_refs(outcome=outcome, snapshot=session.snapshot, materials=session.materials)
    assert {row["document_id"] for ref, row in session.materials.document_rows("daily_course_record", snapshot=session.snapshot) if ref in selected} == {"round-1", "round-2"}


@pytest.mark.parametrize("valid_count,right_body", [(0, _BODY), (1, _BODY), (2, _OTHER)])
def test_unproven_copy_remains_gap_without_llm(valid_count, right_body):
    outcomes = []
    for missing_first in (False, True):
        outcome = _assess_copy(_documents(right_body, valid_count, missing_first), source_complete=True)
        assert (outcome.status, outcome.reason_code) == ("data_gap", "copy_authoritative_time_missing")
        assert outcome.safe_metadata["comparable_document_count"] == valid_count
        assert outcome.safe_metadata["missing_time_document_count"] == 1
        assert outcome.safe_metadata["precise_pair_count"] == (1 if valid_count == 2 else 0)
        assert outcome.total_tokens == 0
        outcomes.append(outcome.safe_metadata)
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize(
    "right_body",
    [
        _BODY.replace("持续咳嗽", "间断咳嗽"),
        # 用户口径（2026-10-20）：按客户原文“相似度大于70%”判定，不再区分模板与实质内容。
        "患者病情稳定，生命体征平稳，一般情况良好，查体无明显异常，继续当前治疗，观察病情。",
    ],
)
@pytest.mark.parametrize("has_missing", [False, True])
def test_pair_above_threshold_is_non_compliant_even_when_other_records_lack_time(right_body, has_missing):
    docs = _documents(right_body=right_body)
    docs["daily_course_record"][0]["record_content"] = right_body if "病情稳定" in right_body else _BODY
    if not has_missing:
        docs["daily_course_record"].pop()
    outcome = _assess_copy(docs, source_complete=True)
    assert (outcome.status, outcome.reason_code, outcome.executor_type) == (
        "non_compliant", "copy_similarity_threshold_exceeded", "program",
    )
    assert outcome.safe_metadata["maximum_similarity"] >= 0.7


def test_special_forms_do_not_displace_course_pairs():
    from app.services.luxian_0609.course_quality.rules_016_017 import _assess_copy

    def row(n, title, text):
        return dict(document_id=str(n), document_title=title, record_content=text,
                    record_time=f"2026-06-{n:02d} 08:00:00")

    text = "相同表格内容用于核对相关评估情况签字确认相关项目并完成表格记录。" * 3
    forms = [row(i, title, text) for i, title in enumerate(
        ("输血前评估", "输血后评价记录", "危急值处理记录", "气管插管操作记录"), 1)]
    forms.append(row(5, "日常病程记录", "2026-06-05 08:00 危急值处理记录\n" + text))
    course = "查房后复核输血前评估及危急值处理记录，患者呼吸状态较前好转，饮食睡眠及精神状态均可。"
    ordinary = [row(i, "日常病程记录", course) for i in (6, 7)]
    result = _assess_copy({"daily_course_record": forms + ordinary})
    assert result.status == "non_compliant"
    assert result.safe_metadata["comparable_document_count"] == 2
    assert result.safe_metadata["best_match_record_times"] == [d["record_time"] for d in ordinary]
    assert _assess_copy({"daily_course_record": forms}).status != "non_compliant"

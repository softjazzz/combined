"""Unit tests for LX0609-01-01-02 chief complaint effective length (excluding punctuation & whitespace)."""

from __future__ import annotations

import pytest

from app.services.luxian_0609.course_quality.rule_018 import (
    _lx018_effective_complaint_length,
    _lx018_length_criterion_result,
)
from app.services.luxian_0609.decision_model import CriterionStatus


@pytest.mark.parametrize(
    ("complaint", "expected_len", "expected_status"),
    [
        # 含标点、空格、+号 共 22 字符，排除标点符号空白后 16 字 -> 达标
        ("反复咳嗽、咳痰，伴发热 10+天，加重3天。", 16, CriterionStatus.PASSED),
        # 恰好 20 个实质字符 + 多个标点 -> 达标
        ("反复头晕、头痛，伴左侧肢体乏力、言语不清10+天，加重2天。", 24, CriterionStatus.FAILED),
        ("反复胸闷、气促，伴双下肢水肿10+天，加重1天。", 19, CriterionStatus.PASSED),
        # 恰好 20 个实质字符 -> 达标
        ("反复咳嗽、咳痰、喘息、气促，伴发热10+天，加重2天。", 20, CriterionStatus.PASSED),
        # 21 个实质字符 -> 超限
        ("反复咳嗽、咳痰、喘息、气促，伴发热10+天，再加重2天。", 21, CriterionStatus.FAILED),
    ],
)
def test_lx018_length_excludes_punctuation_symbols_and_whitespace(
    complaint: str,
    expected_len: int,
    expected_status: CriterionStatus,
) -> None:
    assert _lx018_effective_complaint_length(complaint) == expected_len
    result = _lx018_length_criterion_result(
        {"admission_record": [{"chief_complaint": complaint}]}
    )
    assert result.criterion_id == "chief_complaint_length"
    assert result.status is expected_status
    assert result.actual_value == expected_len
    assert result.expected_value == 20


def test_lx018_length_rejects_punctuation_only_shell_as_unknown() -> None:
    result = _lx018_length_criterion_result(
        {"admission_record": [{"chief_complaint": " ，。、+  "}]}
    )
    assert result.status is CriterionStatus.UNKNOWN
    assert result.reason_code == "required_field_missing"

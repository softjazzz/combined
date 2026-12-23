"""MEDQC-611-BUSINESS-FIX-01 工作包 A + 工作包 B 永久回归测试套件。

严格使用全合成数据与确定性模型替身（零真实患者信息、零外部模型调用、零生产库连接），
完整覆盖：
1. 工作包 B 材料充分性与覆盖消费分层接口（material_review.py + automatic_material_scope.py + source_evidence_reader.py）
2. 工作包 A 方案 B 文书完成时间对称判定（01-01-01 / 01-02-01 / 08-01-01 / 10-02-01/02）及严格排除护栏
3. #06 B 首次病程鉴别诊断（01-02-02 / rule_077.py）死代码修复与无固定标题单行全文直入主评估
4. #07 B 查房 5 条规则（02-01-01..05）：禁止通用标题通过 02-01-02、submit_datetime>deadline 防误判超时护栏、
   02-01-03 删前缀过滤与 PDF 锁、纯签名/空模板无效、日常病程不替代上级查房
5. 转科（10-02-01/02）覆盖感知 + 超 24h 放行 + 多转科（两入一出）配对，及主诉（01-01-02）正向放行与 <=20 字校验
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services.luxian_0609 import basic_timeliness_facts as btf
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609.course_quality.rule_007 import (
    _is_round_record,
    evaluate_rule_007_typed,
)
from app.services.luxian_0609.course_quality.rule_077 import evaluate_rule_077
from app.services.luxian_0609.course_quality.rules_008_009 import (
    evaluate_rules_008_009_typed,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.discharge_documentation import (
    evaluate_discharge_documentation_timeliness,
)
from app.services.luxian_0609.extended_document.transfer_documentation import (
    evaluate_transfer_documentation,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.material_review import (
    cdm_source_coverage_verified,
    course_candidates_sufficient,
    material_review,
    narrative_exclusion_evidence_available,
    positive_evidence_sufficient,
    single_document_deficiency_evaluable,
    source_coverage_proven,
    submitted_sample_has_sources,
    window_course_records_minimally_sufficient,
)


class _StubLLM:
    def __init__(self, responses: Sequence[Any]) -> None:
        self._responses = list(responses)
        self.calls = 0
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        self.prompts.append(prompt)
        if not self._responses:
            raise AssertionError("unexpected extra LLM call")
        item = self._responses.pop(0)
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            "_api_time": 0.01,
        }


def _cdm_scope(*, rows: Sequence[Any], verified: bool = False, status: str | None = None) -> dict[str, Any]:
    if status is not None:
        return {
            "protocol": auto_scope.PROTOCOL,
            "status": status,
            "coverage": "unknown",
            "can_judge_clinical_absence": False,
            "row_count": len(rows),
            "publication": "receipt_unverified",
        }
    if verified:
        return {
            "protocol": auto_scope.PROTOCOL,
            "status": "available" if rows else "empty",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "row_count": len(rows),
            "publication": "verified",
        }
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": "available" if rows else "empty_unconfirmed",
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": len(rows),
        "publication": "receipt_unverified",
    }


def _build_session(
    *,
    rule_ids: tuple[str, ...],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes_by_source: Mapping[str, Mapping[str, Any]] | None = None,
    evaluation_as_of_date: str | None = "2026-10-15",
    evaluation_horizon_snapshot: Mapping[str, Any] | None = None,
    created_at: str = "2026-10-15T12:00:00+08:00",
):
    scopes = scopes_by_source or {}

    def _read(*, source_key: str, **_kw: Any) -> SnapshotSourceRows:
        rows = tuple(rows_by_source.get(source_key, ()))
        base = source_key.split(".")[0]
        scope = scopes.get(source_key, scopes.get(base))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=scope,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id="INST_SYN",
        patient_id="PAT_SYN",
        visit_id="VIS_SYN",
        source_schema="cdm",
        created_at=created_at,
        evaluation_as_of_date=evaluation_as_of_date,
        evaluation_horizon_snapshot=evaluation_horizon_snapshot,
        row_reader=_read,
    )


def _cdm_state(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes_by_source: Mapping[str, Mapping[str, Any]],
    *,
    publication_status: str = "metadata_available",
) -> dict[str, Any]:
    return {
        "protocol": material.PROTOCOL,
        "identity": ["INST_SYN", "PAT_SYN", "VIS_SYN"],
        "binding": "cdm-auto-v1:syn",
        "schema": "cdm",
        "tables": {k: list(v) for k, v in rows_by_source.items()},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": dict(scopes_by_source),
            "publication": {"status": publication_status, "rows": {}},
        },
    }


# ===========================================================================
# 1. 工作包 B：材料充分性与覆盖消费分层基础 + 投影字段
# ===========================================================================


@pytest.mark.unit
def test_wp_b_source_projection_includes_scheme_b_clocks_and_last_modified():
    for table in (
        "admission_record",
        "first_course_record",
        "discharge_record",
        "transfer_in_record",
        "transfer_out_record",
        "death_record",
        "surgery_record",
    ):
        fields = set(reader._NATIVE_SOURCE_FIELDS[table])
        assert set(reader.AUTHORITATIVE_DOCUMENT_TIME_FIELDS) <= fields
        assert "last_modified_datetime" in fields
        assert set(reader.AUTHORITATIVE_DOCUMENT_TIME_FIELDS) <= set(reader._SNAPSHOT_SOURCE_FIELDS[table])


@pytest.mark.unit
def test_wp_b_cdm_coverage_never_masquerades_as_submitted_sample():
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "first_course_record": [],
    }
    unverified_scopes = {
        "inpat_registration": _cdm_scope(rows=rows["inpat_registration"], verified=False),
        "first_course_record": _cdm_scope(rows=[], verified=False),
    }
    verified_scopes = {
        "inpat_registration": _cdm_scope(rows=rows["inpat_registration"], verified=True),
        "first_course_record": _cdm_scope(rows=[], verified=True),
    }

    with material.activate(_cdm_state(rows, unverified_scopes, publication_status="metadata_unavailable")), material_review():
        sess_unverified = _build_session(
            rule_ids=("LX0609-01-02-01",),
            rows_by_source=rows,
            scopes_by_source=unverified_scopes,
        )
        assert submitted_sample_has_sources("first_course_record") is False
        assert cdm_source_coverage_verified(sess_unverified.materials, "first_course_record") is False
        assert source_coverage_proven(sess_unverified.materials, "first_course_record") is False

    with material.activate(_cdm_state(rows, verified_scopes, publication_status="metadata_available")), material_review():
        sess_verified = _build_session(
            rule_ids=("LX0609-01-02-01",),
            rows_by_source=rows,
            scopes_by_source=verified_scopes,
        )
        # 绝不把 CDM 自动取材冒充人工提交材料！
        assert submitted_sample_has_sources("first_course_record") is False
        assert cdm_source_coverage_verified(sess_verified.materials, "first_course_record") is True
        assert source_coverage_proven(sess_verified.materials, "first_course_record") is True


@pytest.mark.unit
def test_wp_b_layered_helpers_single_doc_window_course_and_narrative_exclusion():
    course_row = {
        "document_id": "DC-1",
        "record_time": "2026-10-02 09:00:00",
        "record_content": "患者体温正常，咳嗽明显减轻，继续当前抗感染治疗观察。",
    }
    shell_row = {
        "document_id": "DC-SHELL",
        "record_time": "2026-10-02 09:00:00",
        "record_content": "上级医师查房记录\n主任医师签名：张某",
    }
    truncated_row = {
        "document_id": "DC-TRUNC",
        "record_time": "2026-10-02 09:00:00",
        "record_content": "患者一般情况稳定[截断]",
    }
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "daily_course_record": [course_row],
        "senior_course_record": [],
        "discharge_record": [],
    }
    scopes = {
        "inpat_registration": _cdm_scope(rows=rows["inpat_registration"], verified=False),
        "daily_course_record": _cdm_scope(rows=rows["daily_course_record"], verified=False),
        "senior_course_record": _cdm_scope(rows=[], verified=False),
        "discharge_record": _cdm_scope(rows=[], verified=False),
    }
    with material.activate(_cdm_state(rows, scopes, publication_status="metadata_unavailable")), material_review():
        sess = _build_session(
            rule_ids=("LX0609-02-01-01",),
            rows_by_source=rows,
            scopes_by_source=scopes,
        )
        # ② 单份文书内部缺项判定
        assert single_document_deficiency_evaluable(course_row, source_key="daily_course_record", materials=sess.materials) is True
        assert single_document_deficiency_evaluable(shell_row, source_key="daily_course_record", materials=sess.materials) is False
        assert single_document_deficiency_evaluable(truncated_row, source_key="daily_course_record", materials=sess.materials) is False
        assert single_document_deficiency_evaluable(
            {"record_content": "患者咳嗽明显减轻，继续观察。"},
            source_key="daily_course_record",
            materials=sess.materials,
            require_document_id=True,
        ) is False

        # ③ R2 P0-03：覆盖未证明（verified=False / empty_unconfirmed / metadata_unavailable）时，
        # 即使窗内有 1 份完整合法病程也严禁放行整窗缺失判定 -> 必须返回 False！
        assert window_course_records_minimally_sufficient(
            sess.materials, ("daily_course_record", "senior_course_record"),
        ) is False
        assert window_course_records_minimally_sufficient(
            sess.materials, ("daily_course_record", "senior_course_record"), window_rows=(),
        ) is False
        assert window_course_records_minimally_sufficient(
            sess.materials, ("daily_course_record", "senior_course_record"), window_rows=(shell_row,),
        ) is False

        # ④ 正向证据直通 & 正文驱动非事件排除（严禁空表直接判 NA，且不受 ③ 覆盖收紧误伤）
        assert positive_evidence_sufficient(
            sess.materials, ("daily_course_record",), rows=(course_row,), require_substantive_body=True,
        ) is True
        assert narrative_exclusion_evidence_available(
            sess.materials,
            narrative_sources=("discharge_record",),
            require_discharge_record=True,
        ) is False
        assert narrative_exclusion_evidence_available(
            sess.materials,
            narrative_sources=("discharge_record", "daily_course_record"),
            require_discharge_record=False,
        ) is True

    # 覆盖已证明（verified=True + metadata_available）且窗内 >=1 完整合法实质病程 -> 返回 True；
    # 0 份或纯签名壳子仍返回 False。
    verified_scopes = {
        "inpat_registration": _cdm_scope(rows=rows["inpat_registration"], verified=True),
        "daily_course_record": _cdm_scope(rows=rows["daily_course_record"], verified=True),
        "senior_course_record": _cdm_scope(rows=[], verified=True),
        "discharge_record": _cdm_scope(rows=[], verified=True),
    }
    with material.activate(_cdm_state(rows, verified_scopes, publication_status="metadata_available")), material_review():
        sess_ok = _build_session(
            rule_ids=("LX0609-02-01-01",),
            rows_by_source=rows,
            scopes_by_source=verified_scopes,
        )
        assert window_course_records_minimally_sufficient(
            sess_ok.materials, ("daily_course_record", "senior_course_record"),
        ) is True
        assert window_course_records_minimally_sufficient(
            sess_ok.materials, ("daily_course_record", "senior_course_record"), window_rows=(),
        ) is False
        assert window_course_records_minimally_sufficient(
            sess_ok.materials, ("daily_course_record", "senior_course_record"), window_rows=(shell_row,),
        ) is False

    # 来源为 table_missing 时窗口充分判定必须失败关闭
    bad_scopes = {**verified_scopes, "senior_course_record": _cdm_scope(rows=[], status="table_missing")}
    with material.activate(_cdm_state(rows, bad_scopes, publication_status="metadata_available")), material_review():
        sess_bad = _build_session(
            rule_ids=("LX0609-02-01-01",),
            rows_by_source=rows,
            scopes_by_source=bad_scopes,
        )
        assert window_course_records_minimally_sufficient(
            sess_bad.materials, ("daily_course_record", "senior_course_record"),
        ) is False


@pytest.mark.unit
def test_wp_b_automatic_scope_allows_proven_missing_and_blocks_unproven_missing():
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "first_course_record": [],
    }
    unverified_scopes = {
        "inpat_registration": _cdm_scope(rows=rows["inpat_registration"], verified=False),
        "first_course_record": _cdm_scope(rows=[], verified=False),
    }
    verified_scopes = {
        "inpat_registration": _cdm_scope(rows=rows["inpat_registration"], verified=True),
        "first_course_record": _cdm_scope(rows=[], verified=True),
    }

    with material.activate(_cdm_state(rows, unverified_scopes, publication_status="metadata_unavailable")), material_review():
        sess = _build_session(rule_ids=("LX0609-01-02-01",), rows_by_source=rows, scopes_by_source=unverified_scopes)
        exec_res = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-01-02-01",),
            decision_rule_ids=("LX0609-01-02-01",),
            evidence_payload=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-01-02-01",),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
        assert reduced.final_state.value == "data_gap"

    with material.activate(_cdm_state(rows, verified_scopes, publication_status="metadata_available")), material_review():
        sess = _build_session(rule_ids=("LX0609-01-02-01",), rows_by_source=rows, scopes_by_source=verified_scopes)
        exec_res = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-01-02-01",),
            decision_rule_ids=("LX0609-01-02-01",),
            evidence_payload=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-01-02-01",),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
        assert reduced.final_state.value == "non_compliant"
        assert reduced.reason_code == "required_document_missing"


# ===========================================================================
# 2. 工作包 A：方案 B 文书完成时间对称判定与严格排除护栏
# ===========================================================================


@pytest.mark.unit
@pytest.mark.parametrize(
    ("submit_dt", "extra", "expected_state", "expected_reason"),
    [
        ("2026-10-01 16:00:00", {}, "compliant", "requirement_within_threshold"),
        ("2026-10-01 16:00:01", {}, "non_compliant", "threshold_exceeded"),
        ("2026-10-01 16:00:01", {"is_revised": True}, "data_gap", "document_completion_time_missing"),
        ("2026-10-01 16:00:01", {"recalled_datetime": "2026-10-01 12:00:00"}, "data_gap", "document_completion_time_missing"),
        ("2026-10-01 16:00:01", {"version_no": 2}, "data_gap", "document_completion_time_missing"),
        ("2026-10-01 16:00:01", {"document_status": "修订后重提"}, "data_gap", "document_completion_time_missing"),
        ("2026-10-01 16:00:01", {"first_submit_datetime": "2026-10-01 11:00:00"}, "data_gap", "document_completion_time_missing"),
        (None, {"last_modified_datetime": "2026-10-01 19:00:00"}, "data_gap", "required_field_missing"),
    ],
)
def test_wp_a_scheme_b_first_course_01_02_01_symmetric_and_exclusions(
    submit_dt, extra, expected_state, expected_reason,
):
    fc_row: dict[str, Any] = {
        "document_id": "FC-01",
        "record_content": "患者因发热咳嗽3天入院，初步诊断社区获得性肺炎，拟行抗感染治疗。",
        **extra,
    }
    if submit_dt is not None:
        fc_row["submit_datetime"] = submit_dt
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "first_course_record": [fc_row],
    }
    scopes = {k: _cdm_scope(rows=v, verified=False) for k, v in rows.items()}
    with material.activate(_cdm_state(rows, scopes, publication_status="metadata_unavailable")), material_review():
        sess = _build_session(rule_ids=("LX0609-01-02-01",), rows_by_source=rows, scopes_by_source=scopes)
        exec_res = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-01-02-01",),
            decision_rule_ids=("LX0609-01-02-01",),
            evidence_payload=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-01-02-01",),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
    assert reduced.final_state.value == expected_state
    assert reduced.reason_code == expected_reason


@pytest.mark.unit
@pytest.mark.parametrize(
    ("submit_dt", "extra", "expected_state", "expected_reason"),
    [
        ("2026-10-02 08:00:00", {}, "compliant", "requirement_within_threshold"),
        ("2026-10-02 08:00:01", {}, "non_compliant", "threshold_exceeded"),
        ("2026-10-02 08:00:01", {"is_revised": True}, "data_gap", "document_completion_time_missing"),
        ("2026-10-02 08:00:01", {"recalled_datetime": "2026-10-01 20:00:00"}, "data_gap", "document_completion_time_missing"),
    ],
)
def test_wp_a_scheme_b_admission_record_01_01_01_symmetric_and_exclusions(
    submit_dt, extra, expected_state, expected_reason,
):
    adm_row: dict[str, Any] = {
        "document_id": "ADM-01",
        "chief_complaint": "发热咳嗽3天",
        "history_of_present_illness": "患者3天前受凉后出现发热咳嗽。",
        "record_content": "主诉：发热咳嗽3天。现病史：3天前起病，咳嗽咳黄痰。",
        "submit_datetime": submit_dt,
        **extra,
    }
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "admission_record": [adm_row],
        "discharge_record": [],
    }
    scopes = {k: _cdm_scope(rows=v, verified=False) for k, v in rows.items()}
    with material.activate(_cdm_state(rows, scopes, publication_status="metadata_unavailable")), material_review():
        sess = _build_session(rule_ids=("LX0609-01-01-01",), rows_by_source=rows, scopes_by_source=scopes)
        exec_res = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-01-01-01",),
            decision_rule_ids=("LX0609-01-01-01",),
            evidence_payload=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-01-01-01",),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
    assert reduced.final_state.value == expected_state
    assert reduced.reason_code == expected_reason


@pytest.mark.unit
@pytest.mark.parametrize(
    ("submit_dt", "extra", "expected_state", "expected_reason"),
    [
        ("2026-10-05 09:30:00", {}, "compliant", "requirement_within_threshold"),
        ("2026-10-06 10:00:00", {}, "compliant", "requirement_within_threshold"),
        ("2026-10-06 10:00:01", {}, "non_compliant", "threshold_exceeded"),
        ("2026-10-06 10:00:01", {"is_revised": True}, "data_gap", "document_completion_time_missing"),
        (None, {"last_modified_datetime": "2026-10-06 12:00:00"}, "data_gap", "authoritative_time_missing"),
    ],
)
def test_wp_a_scheme_b_discharge_record_08_01_01_symmetric(
    submit_dt, extra, expected_state, expected_reason,
):
    row: dict[str, Any] = {
        "document_id": "DC-01",
        "record_content": "入院后予抗感染治疗后好转，生命体征平稳，准予出院。",
        **extra,
    }
    if submit_dt is not None:
        row["submit_datetime"] = submit_dt
    outcome = evaluate_discharge_documentation_timeliness(
        death_state="absent",
        death_error="",
        registration_error="",
        discharge_error="",
        discharge_time=datetime(2026, 10, 5, 10, 0, 0),
        discharge_rows=(row,),
        observed=True,
    )
    assert outcome.final_state == expected_state
    assert outcome.reason_code == expected_reason


# ===========================================================================
# 3. #06 B：首次病程鉴别诊断（LX0609-01-02-02 / rule_077.py）
# ===========================================================================


@pytest.mark.asyncio
async def test_06_b_rule_077_activates_preliminary_diagnosis_locator_and_single_line_body():
    """修复 diagnosis_field_missing 死代码激活初步诊断定位；无换行单行首程含非标准鉴别表述判 compliant。"""
    single_line_body = (
        "2026-10-01 10:00 首次病程记录 病例特点：老年男性，反复咳嗽咳痰伴发热3天，胸部CT示右肺斑片影。"
        "入院初步印象：社区获得性肺炎。"
        "临床思考排除疾病：需与肺结核及肺部肿瘤区分，必要时完善痰抗酸染色。"
        "诊治计划：予头孢曲松抗感染治疗。"
    )
    rows = {
        "first_course_record": [{"document_id": "FC-SL-1", "record_content": single_line_body}],
        "first_course_record_diagnosis": [],
    }
    scopes = {k: _cdm_scope(rows=v, verified=False) for k, v in rows.items()}
    llm = _StubLLM([
        # 1) 初步诊断 locator（llm_section_locator 正式契约）
        {
            "status": "found",
            "heading_text": "入院初步印象：",
            "section_text": "社区获得性肺炎。",
            "next_heading_text": "临床思考排除疾病：",
        },
        # 2) 鉴别诊断 locator（未找到固定「鉴别诊断」标题）
        {"status": "missing", "heading_text": "", "section_text": "", "next_heading_text": ""},
        # 3) 主评估 LLM 通读完整单行首程
        {
            "relation_state": "related",
            "rationale_code": "same_clinical_problem",
            "medical_analysis": "完整首程中针对右肺斑片影与发热咳嗽提出需与肺结核及肺部肿瘤鉴别，紧扣社区获得性肺炎核心临床问题。",
            "evidence_id": "p01",
        },
    ])
    with material.activate(_cdm_state(rows, scopes, publication_status="metadata_unavailable")), material_review():
        sess = _build_session(rule_ids=("LX0609-01-02-02",), rows_by_source=rows, scopes_by_source=scopes)
        exec_res = await evaluate_rule_077(snapshot=sess.snapshot, materials=sess.materials, llm_client=llm)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(exec_res.decision,),
            expected_rule_ids=("LX0609-01-02-02",),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
    assert reduced.final_state.value == "compliant"
    assert llm.calls >= 2


@pytest.mark.asyncio
async def test_06_b_rule_077_complete_body_without_any_differential_is_non_compliant():
    """完整首次病程确无任何鉴别诊断内容 -> 交主评估 LLM 输出 non_compliant 且绑定 positive_document_refs 不降级。"""
    body = (
        "首次病程记录 病例特点：患者男性，45岁，突发右上腹痛6小时，查体墨菲征阳性。"
        "初步诊断：1.急性胆囊炎。诊断依据：腹痛伴墨菲征阳性。诊疗计划：禁食抗感染解痉对症治疗。"
    )
    rows = {
        "first_course_record": [{"document_id": "FC-NODIFF", "record_content": body}],
        "first_course_record_diagnosis": [
            {"document_id": "FC-NODIFF", "diagnosis_type": "初步诊断", "diagnosis_no": "1", "diagnosis_name": "急性胆囊炎"},
        ],
    }
    scopes = {k: _cdm_scope(rows=v, verified=False) for k, v in rows.items()}
    llm = _StubLLM([
        {"status": "not_found", "verbatim_quote": ""},
        {
            "relation_state": "unrelated",
            "rationale_code": "no_related_item",
            "medical_analysis": "完整首次病程记录仅书写病例特点、初步诊断急性胆囊炎及诊疗计划，全文未列出任何具体鉴别诊断内容。",
            "evidence_id": "p01",
        },
    ])
    with material.activate(_cdm_state(rows, scopes, publication_status="metadata_unavailable")), material_review():
        sess = _build_session(rule_ids=("LX0609-01-02-02",), rows_by_source=rows, scopes_by_source=scopes)
        exec_res = await evaluate_rule_077(snapshot=sess.snapshot, materials=sess.materials, llm_client=llm)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(exec_res.decision,),
            expected_rule_ids=("LX0609-01-02-02",),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
    assert exec_res.decision.positive_document_refs
    assert reduced.final_state.value == "non_compliant"
    assert reduced.reason_code == "requirement_violated"


@pytest.mark.asyncio
async def test_06_b_rule_077_preserves_empty_and_truncated_body_protection():
    for bad_body in ("", "首次病程记录：患者腹痛3天[截断]"):
        rows = {
            "first_course_record": [{"document_id": "FC-BAD", "record_content": bad_body}],
            "first_course_record_diagnosis": [
                {"document_id": "FC-BAD", "diagnosis_type": "初步诊断", "diagnosis_no": "1", "diagnosis_name": "急性胆囊炎"},
            ],
        }
        scopes = {k: _cdm_scope(rows=v, verified=False) for k, v in rows.items()}
        llm = _StubLLM([])
        with material.activate(_cdm_state(rows, scopes, publication_status="metadata_unavailable")), material_review():
            sess = _build_session(rule_ids=("LX0609-01-02-02",), rows_by_source=rows, scopes_by_source=scopes)
            exec_res = await evaluate_rule_077(snapshot=sess.snapshot, materials=sess.materials, llm_client=llm)
        assert exec_res.decision.evidence_state is EvidenceState.DATA_GAP
        assert llm.calls == 0


# ===========================================================================
# 4. #07 B：查房 5 条规则（02-01-01..05）
# ===========================================================================


@pytest.mark.unit
def test_07_b_02_01_02_rejects_generic_upper_title_and_verifies_senior_or_attending():
    # (1) 通用“上级医师查房记录”无副高/主任职称 -> 02-01-02 必须 data_gap (required_field_missing)
    rows_generic = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "admission_record": [],
        "discharge_record": [],
        "daily_course_record": [],
        "senior_course_record": [{
            "document_id": "SR-GEN",
            "document_title": "上级医师查房记录",
            "record_time": "2026-10-02 10:00:00",
            "record_content": "今日上级医师查房，患者生命体征平稳，继续抗感染治疗。",
        }],
    }
    sess = _build_session(rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"), rows_by_source=rows_generic)
    exec_res = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
        decision_rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload=None,
        evidence_snapshot=sess.snapshot,
        evidence_materials=sess.materials,
    )
    by_id = {d.rule_id: d for d in exec_res.decisions}
    assert by_id["LX0609-02-01-01"].qc_direction is QcDirection.SATISFIED
    assert by_id["LX0609-02-01-02"].evidence_state is EvidenceState.DATA_GAP
    assert by_id["LX0609-02-01-02"].reason_code == "required_field_missing"

    # (2) 正文灵活写法（无需“今日/今晨”前缀）核实副主任医师资质 -> 02-01-02 合规
    rows_body_senior = {
        **rows_generic,
        "senior_course_record": [{
            "document_id": "SR-BODY-SEN",
            "document_title": "上级医师查房记录",
            "record_content": "查房时间：2026-10-02 10:00\n副主任医师王某查房：肺部感染较前好转，继续当前方案。",
        }],
    }
    sess_s = _build_session(rule_ids=("LX0609-02-01-02",), rows_by_source=rows_body_senior)
    exec_s = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-02-01-02",),
        decision_rule_ids=("LX0609-02-01-02",),
        evidence_payload=None,
        evidence_snapshot=sess_s.snapshot,
        evidence_materials=sess_s.materials,
    )
    assert exec_s.decisions[0].qc_direction is QcDirection.SATISFIED

    # (3) 确认只有主治医师且覆盖完整 -> 02-01-02 判不合规 (required_document_missing)
    rows_attending_only = {
        **rows_generic,
        "senior_course_record": [{
            "document_id": "SR-ATT",
            "document_title": "主治医师查房记录",
            "author_title": "主治医师",
            "record_time": "2026-10-02 10:00:00",
            "record_content": "主治医师李某查房，症状减轻，复查血常规。",
        }],
    }
    verified_scopes = {k: _cdm_scope(rows=v, verified=True) for k, v in rows_attending_only.items()}
    with material.activate(_cdm_state(rows_attending_only, verified_scopes)), material_review():
        sess_att = _build_session(
            rule_ids=("LX0609-02-01-02",),
            rows_by_source=rows_attending_only,
            scopes_by_source=verified_scopes,
        )
        exec_att = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-02-01-02",),
            decision_rule_ids=("LX0609-02-01-02",),
            evidence_payload=None,
            evidence_snapshot=sess_att.snapshot,
            evidence_materials=sess_att.materials,
        )
        reduced_att = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_att.decisions,
            expected_rule_ids=("LX0609-02-01-02",),
            snapshot=sess_att.snapshot,
            evidence_materials=sess_att.materials,
        )[0]
    assert reduced_att.final_state.value == "non_compliant"
    assert reduced_att.reason_code == "required_document_missing"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rule_id", "title", "submit_dt", "expected_state"),
    [
        ("LX0609-02-01-01", "主治医师查房记录", "2026-10-02 10:00:00", "compliant"),
        ("LX0609-02-01-01", "主治医师查房记录", "2026-10-05 10:00:00", "data_gap"),
        ("LX0609-02-01-02", "主任医师查房记录", "2026-10-03 10:00:00", "compliant"),
        ("LX0609-02-01-02", "主任医师查房记录", "2026-10-06 10:00:00", "data_gap"),
    ],
)
def test_07_b_submit_datetime_guardrail_never_convicts_late_ward_round(
    rule_id, title, submit_dt, expected_state,
):
    """红线验证：期内 submit_datetime 可辅助查房合规，超期 submit_datetime 绝不得判查房超时违规（即使覆盖完整）！"""
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "admission_record": [],
        "discharge_record": [],
        "daily_course_record": [],
        "senior_course_record": [{
            "document_id": "SR-SUB",
            "document_title": title,
            "submit_datetime": submit_dt,
            "record_content": f"{title}：患者神志清，呼吸平稳，继续当前治疗方案。",
        }],
    }
    verified_scopes = {k: _cdm_scope(rows=v, verified=True) for k, v in rows.items()}
    with material.activate(_cdm_state(rows, verified_scopes)), material_review():
        sess = _build_session(rule_ids=(rule_id,), rows_by_source=rows, scopes_by_source=verified_scopes)
        exec_res = execute_luxian_0609_native_basic_timeliness(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            evidence_payload=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
    assert reduced.final_state.value == expected_state
    if expected_state == "data_gap":
        assert reduced.reason_code == "authoritative_time_missing"


@pytest.mark.unit
def test_07_b_pure_signature_shell_and_ordinary_daily_cannot_substitute_senior():
    """纯签名壳无效；普通日常病程不得替代 02-01-01/02-01-02 上级查房。"""
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "admission_record": [],
        "discharge_record": [],
        "daily_course_record": [{
            "document_id": "DC-ORD",
            "document_title": "日常病程记录",
            "record_time": "2026-10-02 09:00:00",
            "record_content": "患者一般情况可，继续观察。",
        }],
        "senior_course_record": [{
            "document_id": "SR-SIGN",
            "document_title": "主任医师查房记录",
            "record_time": "2026-10-02 10:00:00",
            "record_content": "主任医师查房记录\n主任医师签名：王某",
        }],
    }
    with material_review():
        sess = _build_session(rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"), rows_by_source=rows)
        exec_res = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
            decision_rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
            evidence_payload=None,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
    for dec in exec_res.decisions:
        assert dec.qc_direction is not QcDirection.SATISFIED


@pytest.mark.unit
def test_07_b_rule_007_unlocked_in_cdm_auto_accepts_ordinary_daily_and_senior_and_guards_submit():
    """02-01-03：无僵硬前缀的日常病程 + 含实质内容的上级查房均计入一般病程；CDM 自动模式解锁合规；晚提交防误判超时。"""
    assert _is_round_record(
        {"document_title": "日常病程记录", "record_content": "患者今日精神食欲好，体温正常，继续抗感染。"},
        source_key="daily_course_record",
    )
    assert _is_round_record(
        {"document_title": "主任医师病程记录", "record_content": "主任医师查房后评估病情平稳，减量用药。"},
        source_key="senior_course_record",
    )

    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "inpat_nondrug_order": [{
            "order_id": "ORD-1",
            "order_name": "二级护理",
            "order_status": "执行",
            "prescribed_datetime": "2026-10-01 08:10:00",
        }],
        "inpat_nondrug_order.unstable_order": [],
        "daily_course_record": [{
            "document_id": "DC-1",
            "document_title": "日常病程记录",
            "record_time": "2026-10-03 08:00:00",
            "record_content": "患者一般情况稳定，咳嗽较前明显缓解，继续原方案。",
        }],
        "senior_course_record": [{
            "document_id": "SR-1",
            "document_title": "上级医师病程记录",
            "record_time": "2026-10-05 08:00:00",
            "record_content": "上级医师查房示肺部啰音减少，准予明日出院。",
        }],
    }
    scopes = {k: _cdm_scope(rows=v, verified=False) for k, v in rows.items()}
    horizon = {
        "institute_id": "INST_SYN", "patient_id": "PAT_SYN", "visit_id": "VIS_SYN",
        "record_scene": "final", "evaluation_basis": "discharge_datetime",
        "resolution_status": "resolved", "evaluation_horizon": "2026-10-06",
        "admission_datetime": "2026-10-01 08:00:00",
        "discharge_datetime": "2026-10-06 10:00:00", "discharge_time_precision": "datetime",
    }
    with material.activate(_cdm_state(rows, scopes, publication_status="metadata_unavailable")), material_review():
        sess = _build_session(
            rule_ids=("LX0609-02-01-03",),
            rows_by_source=rows,
            scopes_by_source=scopes,
            evaluation_horizon_snapshot=horizon,
        )
        dec = evaluate_rule_007_typed(snapshot=sess.snapshot, materials=sess.materials)
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(dec,), expected_rule_ids=("LX0609-02-01-03",),
            snapshot=sess.snapshot, evidence_materials=sess.materials,
        )[0]
    assert reduced.final_state.value == "compliant"

    # 晚提交 submit_datetime 导致表面间隔 > 72h -> 严禁判超时不合规，必须 data_gap
    rows_late_sub = {
        **rows,
        "daily_course_record": [{
            "document_id": "DC-SUB",
            "document_title": "日常病程记录",
            "submit_datetime": "2026-10-05 12:00:00",
            "record_content": "患者一般情况稳定，咳嗽较前明显缓解。",
        }],
        "senior_course_record": [],
    }
    verified_scopes = {k: _cdm_scope(rows=v, verified=True) for k, v in rows_late_sub.items()}
    with material.activate(_cdm_state(rows_late_sub, verified_scopes)), material_review():
        sess2 = _build_session(
            rule_ids=("LX0609-02-01-03",),
            rows_by_source=rows_late_sub,
            scopes_by_source=verified_scopes,
            evaluation_horizon_snapshot=horizon,
        )
        dec2 = evaluate_rule_007_typed(snapshot=sess2.snapshot, materials=sess2.materials)
    assert dec2.evidence_state is EvidenceState.DATA_GAP
    assert dec2.reason_code == "authoritative_time_missing"


@pytest.mark.asyncio
async def test_07_b_rules_008_009_submit_datetime_guardrail():
    """02-01-04/05：超期 submit_datetime 即使在覆盖完整时也绝不判不合规。"""
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-10-01 08:00:00"}],
        "inpat_registration.discharge_horizon": [{"discharge_datetime": "2026-10-06 10:00:00"}],
        "inpat_nondrug_order.severity_order": [{
            "severity": "serious",
            "event_kind": "start",
            "status_state": "effective",
            "lifecycle_state": "active",
            "prescribed_datetime": "2026-10-01 09:00:00",
            "row_ref": "ord-s1",
        }],
        "daily_course_record": [{
            "document_id": "DC-S1",
            "submit_datetime": "2026-10-05 09:00:00",
            "record_content": "患者病情仍重，心率偏快，加强监护治疗。",
        }],
        "senior_course_record": [],
    }
    verified_scopes = {k: _cdm_scope(rows=v, verified=True) for k, v in rows.items()}
    horizon = {
        "institute_id": "INST_SYN", "patient_id": "PAT_SYN", "visit_id": "VIS_SYN",
        "record_scene": "final", "evaluation_basis": "discharge_datetime",
        "resolution_status": "resolved", "evaluation_horizon": "2026-10-06",
        "admission_datetime": "2026-10-01 08:00:00",
        "discharge_datetime": "2026-10-06 10:00:00", "discharge_time_precision": "datetime",
    }
    with material.activate(_cdm_state(rows, verified_scopes)), material_review():
        sess = _build_session(
            rule_ids=("LX0609-02-01-04",),
            rows_by_source=rows,
            scopes_by_source=verified_scopes,
            evaluation_horizon_snapshot=horizon,
        )
        res = await evaluate_rules_008_009_typed(
            rule_id="LX0609-02-01-04",
            snapshot=sess.snapshot,
            materials=sess.materials,
            llm_client=None,
            usage_parser=lambda _r: (0, 0, 0, 0.0),
        )
    assert res.decision.evidence_state is EvidenceState.DATA_GAP
    assert res.decision.reason_code == "authoritative_time_missing"


# ===========================================================================
# 5. 转科 10-02-01/02（覆盖感知 + 超 24h 放行 + 两入一出）与 主诉 01-01-02
# ===========================================================================


@pytest.mark.unit
def test_transfer_10_02_scheme_b_overdue_coverage_aware_and_two_in_one_out():
    order_1 = {
        "document_id": "ORD-T1",
        "order_name": "转入ICU",
        "order_status": "执行",
        "prescribed_datetime": "2026-10-01 08:00:00",
    }
    ti_late = {
        "document_id": "TI-1",
        "submit_datetime": "2026-10-02 08:00:01",  # 24h 00m 01s -> non_compliant
        "record_content": "患者转入ICU继续监护治疗。",
    }
    to_ok = {
        "document_id": "TO-1",
        "submit_datetime": "2026-10-01 09:00:00",
        "record_content": "因病情加重转出至ICU。",
    }
    with material_review():
        # (1) 自动模式明确超 24h（方案 B submit_datetime）直接判 non_compliant，不再降级
        late_out = evaluate_transfer_documentation(
            rule_id="LX0609-10-02-01",
            nondrug_order_error="",
            transfer_in_error="",
            transfer_out_error="",
            nondrug_order_rows=(order_1,),
            transfer_in_rows=(ti_late,),
            transfer_out_rows=(to_ok,),
            evaluation_horizon_datetime=datetime(2026, 10, 5, 10, 0, 0),
        )
        assert (late_out.final_state, late_out.reason_code) == ("non_compliant", "threshold_exceeded")

        # (2) 缺转出文书：覆盖未证 -> data_gap；覆盖已证 -> non_compliant
        gap_out = evaluate_transfer_documentation(
            rule_id="LX0609-10-02-02",
            nondrug_order_error="",
            transfer_in_error="",
            transfer_out_error="",
            nondrug_order_rows=(order_1,),
            transfer_in_rows=(ti_late,),
            transfer_out_rows=(),
            source_coverage_complete=False,
        )
        assert (gap_out.final_state, gap_out.reason_code) == ("data_gap", "candidate_scope_incomplete")

        proven_out = evaluate_transfer_documentation(
            rule_id="LX0609-10-02-02",
            nondrug_order_error="",
            transfer_in_error="",
            transfer_out_error="",
            nondrug_order_rows=(order_1,),
            transfer_in_rows=(ti_late,),
            transfer_out_rows=(),
            source_coverage_complete=True,
        )
        assert (proven_out.final_state, proven_out.reason_code) == ("non_compliant", "required_document_missing")

        # (3) 多转科（两入一出，即使间隔 < 24h）准确配对
        order_2 = {
            "document_id": "ORD-T2",
            "order_name": "转入呼吸科",
            "order_status": "执行",
            "prescribed_datetime": "2026-10-01 20:00:00",
        }
        ti_1 = {
            "document_id": "TI-A",
            "transferin_department": "ICU",
            "record_time": "2026-10-01 09:00:00",
            "record_content": "转入ICU监护。",
        }
        ti_2 = {
            "document_id": "TI-B",
            "transferin_department": "呼吸科",
            "record_time": "2026-10-01 21:00:00",
            "record_content": "病情平稳转入呼吸科继续抗感染。",
        }
        to_1 = {
            "document_id": "TO-A",
            "transferin_department": "ICU",
            "record_time": "2026-10-01 08:30:00",
            "record_content": "转出至ICU。",
        }
        multi_out = evaluate_transfer_documentation(
            rule_id="LX0609-10-02-02",
            nondrug_order_error="",
            transfer_in_error="",
            transfer_out_error="",
            nondrug_order_rows=(order_1, order_2),
            transfer_in_rows=(ti_1, ti_2),
            transfer_out_rows=(to_1,),
            source_coverage_complete=True,
        )
        assert multi_out.final_state == "non_compliant"
        assert multi_out.reason_code == "required_document_missing"
        assert len(multi_out.display_facts["event_checks"]) == 2
        assert multi_out.display_facts["event_checks"][0]["status"] == "compliant"
        assert multi_out.display_facts["event_checks"][1]["status"] == "non_compliant"


@pytest.mark.asyncio
async def test_chief_complaint_01_01_02_positive_pass_and_20_char_limit_in_cdm_auto():
    """01-01-02：已有完整入院记录与主诊断（diagnosis 主表，子表空）在 CDM 自动模式下放行正向违规与合规，保留 <=20 字校验。"""
    rows = {
        "admission_record": [{
            "document_id": "ADM-018",
            "chief_complaint": "右下腹痛2天",
            "history_of_present_illness": "患者2天前出现右下腹持续疼痛伴发热。",
            "record_content": "主诉：右下腹痛2天。现病史：2天前起病。",
        }],
        "diagnosis": [{
            "diagnosis_id": "DX-1",
            "diagnosis_type": "初步诊断",
            "diagnosis_no": "1",
            "diagnosis_name": "左侧腹股沟斜疝",
        }],
        "admission_record_diagnosis": [],
    }
    scopes = {k: _cdm_scope(rows=v, verified=False) for k, v in rows.items()}
    llm = _StubLLM([{
        "chief_signal_kind": "localized_symptom_or_sign",
        "chief_complaint_signals": ["右下腹痛"],
        "anatomic_relation": "conflicts",
        "laterality_relation": "conflicts",
        "symptom_relation": "conflicts",
        "disease_course_relation": "not_applicable",
        "disease_direction_relation": "conflicts",
        "medical_analysis": "主诉为右下腹痛，与第一诊断左侧腹股沟斜疝侧别矛盾。",
    }])
    with material.activate(_cdm_state(rows, scopes, publication_status="metadata_unavailable")), material_review():
        sess = _build_session(rule_ids=("LX0609-01-01-02",), rows_by_source=rows, scopes_by_source=scopes)
        exec_res = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=("LX0609-01-01-02",),
            decision_rule_ids=("LX0609-01-01-02",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=llm,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=("LX0609-01-01-02",),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
    assert reduced.final_state.value == "non_compliant"
    assert exec_res.decisions[0].positive_document_refs

    # 超过 20 字（不含标点空格）仍确定性判定 non_compliant
    rows_long = {
        **rows,
        "admission_record": [{
            "document_id": "ADM-LONG",
            "chief_complaint": "反复发作性右上腹持续性胀痛伴恶心呕吐发热寒战三天加重六小时",
            "record_content": "主诉：反复发作性右上腹持续性胀痛伴恶心呕吐发热寒战三天加重六小时。",
        }],
    }
    with material.activate(_cdm_state(rows_long, scopes, publication_status="metadata_unavailable")), material_review():
        sess_long = _build_session(rule_ids=("LX0609-01-01-02",), rows_by_source=rows_long, scopes_by_source=scopes)
        exec_long = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=("LX0609-01-01-02",),
            decision_rule_ids=("LX0609-01-01-02",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=sess_long.snapshot,
            evidence_materials=sess_long.materials,
        )
        reduced_long = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_long.decisions,
            expected_rule_ids=("LX0609-01-01-02",),
            snapshot=sess_long.snapshot,
            evidence_materials=sess_long.materials,
        )[0]
    assert reduced_long.final_state.value == "non_compliant"

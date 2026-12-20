"""LX0609 病理族（06-02-01/02/03）专项修复与反例回归单测（全合成样本，零 PHI）。"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from types import SimpleNamespace

import pytest
from sqlalchemy.engine import make_url

from app.database import connection as business
from app.services import case_material_snapshot as material
from app.services.clinical_source_contract import KEYS
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_tumor_pathology_execution import (
    execute_luxian_0609_native_tumor_pathology_rules,
)
from app.services.luxian_0609.pathology_documentation_extraction import (
    SCHEMA_VERSION as DOC_SCHEMA_VERSION,
)
from app.services.luxian_0609.pathology_report_completeness import (
    PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
    pathology_report_blocked,
)
from app.services.luxian_0609.pathology_trigger_absence import (
    SCHEMA_VERSION as ABSENCE_SCHEMA_VERSION,
    _extract_response_text,
    assess_sample_pathology_trigger_candidates,
)
from app.services.material_review import material_review, sample_without_pathology_trigger


IDENTITY = ("SYNTHETIC-I", "pdfp_SYNTHETIC", "pdfv_SYNTHETIC")
PATH_RULES = ("LX0609-06-02-01", "LX0609-06-02-02", "LX0609-06-02-03")


@pytest.fixture(autouse=True)
def _synthetic_business_source(monkeypatch, tmp_path):
    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path))
    engine = SimpleNamespace(url=make_url("postgresql://synthetic@invalid.test/synthetic"))
    monkeypatch.setattr(business, "engine", engine)
    return engine


def _make_sample_state(
    *,
    tables: Mapping[str, list[dict[str, Any]]] | None = None,
    documents: Sequence[dict[str, Any]] = (),
    admission_datetime: str = "2026-10-02 10:00:00",
    discharge_datetime: str = "2026-10-12 09:00:00",
) -> dict[str, Any]:
    base_tables: dict[str, list[dict[str, Any]]] = {
        "inpat_registration": [
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "admission_datetime": admission_datetime,
                "discharge_datetime": discharge_datetime,
            }
        ],
        "pathology_exam_master": [],
        "pathology_exam_report": [],
        "surgery_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
        "postsurg_firstcourse_record": [],
        "surgery_application": [],
        "anesthesia_record": [],
        "inpat_nondrug_order": [
            {
                "institute_id": IDENTITY[0],
                "patient_id": IDENTITY[1],
                "visit_id": IDENTITY[2],
                "order_name": "常规心电监护",
                "order_type": "护理",
                "order_status": "执行",
                "prescribed_datetime": "2026-10-02 11:00:00",
            }
        ],
    }
    if tables:
        for key, rows in tables.items():
            base_tables[key] = [
                {
                    "institute_id": IDENTITY[0],
                    "patient_id": IDENTITY[1],
                    "visit_id": IDENTITY[2],
                    **row,
                }
                for row in rows
            ]
    columns: dict[str, list[str]] = {}
    identity_cols: dict[str, list[str]] = {}
    for key in base_tables:
        extra = ["pathology_id"] if key in {"pathology_exam_master", "pathology_exam_report"} else []
        columns[key] = [*KEYS, *extra, "record_content", "order_name", "order_type", "order_status"]
        identity_cols[key] = list(KEYS)
    return {
        "protocol": material.PROTOCOL,
        "identity": list(IDENTITY),
        "binding": material.source_binding(IDENTITY),
        "schema": "pdfmat_012345abcdef",
        "tables": base_tables,
        "columns": columns,
        "read_contract": {"table_identity_columns": identity_cols},
        "validation_material": {
            "identity": list(IDENTITY),
            "schema": "pdfmat_012345abcdef",
            "documents": list(documents),
        },
    }


class _StubLLMClient:
    def __init__(self, responses: Sequence[Any]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []
        self.kwargs: list[dict[str, Any]] = []

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.kwargs.append(dict(kwargs))
        if not self._responses:
            raise RuntimeError("unexpected llm call")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict) and any(
            key in item for key in ("choices", "content", "text", "output_text", "response")
        ):
            return item
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            "_api_time": 0.05,
        }


async def _run_pathology_family(
    state: dict[str, Any],
    *,
    llm_client: Any = None,
    rule_ids: Sequence[str] = PATH_RULES,
    admission_datetime: str = "2026-10-02 10:00:00",
    discharge_datetime: str = "2026-10-12 09:00:00",
) -> tuple[dict[str, dict[str, Any]], int]:
    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        table_key = source_key.split(".")[0]
        rows = state["tables"].get(source_key, state["tables"].get(table_key, []))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=200,
        )

    horizon = {
        "institute_id": IDENTITY[0],
        "patient_id": IDENTITY[1],
        "visit_id": IDENTITY[2],
        "record_scene": "final",
        "evaluation_basis": "discharge_datetime",
        "resolution_status": "resolved",
        "evaluation_horizon": discharge_datetime[:10],
        "admission_datetime": admission_datetime,
        "discharge_datetime": discharge_datetime,
        "discharge_time_precision": "datetime",
    }
    with material.activate(state), material_review():
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=tuple(rule_ids),
            institute_id=IDENTITY[0],
            patient_id=IDENTITY[1],
            visit_id=IDENTITY[2],
            source_schema=state["schema"],
            created_at="2026-10-13T09:00:00+08:00",
            row_reader=reader,
            evaluation_horizon_snapshot=horizon,
        )
        exec_res = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=tuple(rule_ids),
            decision_rule_ids=tuple(rule_ids),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id=IDENTITY[0],
            patient_id=IDENTITY[1],
            visit_id=IDENTITY[2],
            source_schema=state["schema"],
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=tuple(rule_ids),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        published: dict[str, dict[str, Any]] = {}
        display_map = dict(exec_res.customer_display_facts)
        for item in reduced:
            published[item.rule_id] = finalize_luxian_0609_reduced_customer_result(
                decision=item,
                raw_customer_display_facts=display_map.get(item.rule_id),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
    return published, exec_res.llm_call_count


def test_pathology_report_status_shenhe_release_and_guardrails():
    with material_review():
        assert pathology_report_blocked(
            {
                "report_status": "审核",
                "report_datetime": "2026-09-14 10:20:23",
                "review_datetime": "2026-09-14 10:20:23",
                "reviewer": "审核医师A",
                "diagnosis": "(阑尾)：急性化脓性阑尾炎。",
            }
        ) is False
        # 仅有 report_status="审核" 但无审核/报告时间及审核人时仍 fail-closed。
        assert pathology_report_blocked({"report_status": "审核", "diagnosis": "合成诊断"}) is True
        # 同行存在作废/草稿文书状态时必须继续拦截。
        assert pathology_report_blocked(
            {
                "report_status": "审核",
                "document_status": "作废",
                "report_datetime": "2026-09-14 10:20:23",
                "review_datetime": "2026-09-14 10:20:23",
            }
        ) is True
        # 待审核/审核中/未审核必须继续拦截。
        for pending in ("待审核", "审核中", "未审核", "草稿"):
            assert pathology_report_blocked(
                {
                    "report_status": pending,
                    "report_datetime": "2026-09-14 10:20:23",
                    "review_datetime": "2026-09-14 10:20:23",
                }
            ) is True


@pytest.mark.asyncio
async def test_fast_path_excludes_blood_transfusion_ffp_and_cancelled_biopsy_zero_llm(monkeypatch):
    monkeypatch.setattr(
        "app.services.validation_material_source._captured_validation_material",
        lambda *_: {"schema": "pdfmat_012345abcdef"},
    )
    state = _make_sample_state(
        tables={
            "inpat_nondrug_order": [
                {
                    "order_name": "备O型Rh阳性新鲜冰冻血浆",
                    "order_type": "输血",
                    "order_status": "执行",
                    "prescribed_datetime": "2026-10-03 10:00:00",
                },
                {
                    "order_name": "(住院)局部切除组织活检检查与诊断",
                    "order_type": "检查",
                    "order_status": "撤销",
                    "prescribed_datetime": "2026-10-03 11:00:00",
                },
                {
                    "order_name": "常规心电监护",
                    "order_type": "护理",
                    "order_status": "执行",
                    "prescribed_datetime": "2026-10-02 11:00:00",
                },
            ]
        }
    )
    with material.activate(state), material_review():
        assert sample_without_pathology_trigger() is True
        assert assess_sample_pathology_trigger_candidates().fast_path_absent is True

    client = _StubLLMClient([])
    published, calls = await _run_pathology_family(state, llm_client=client)
    assert calls == 0
    for rule_id in PATH_RULES:
        assert published[rule_id]["status"] == "not_applicable"
        assert published[rule_id]["reason_code"] == "trigger_absent_complete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_kind", "snippet", "classification", "response_style"),
    [
        (
            "historical",
            "姓名：张三，电话13812345678，2026-07-11 骨髓活检：幼稚细胞增多。",
            "historical_prior_visit",
            "openai",
        ),
        (
            "refused",
            "建议行颈部包块穿刺活检术，家属表示拒绝检查。",
            "planned_suggested_or_refused",
            "content",
        ),
        (
            "textbook",
            "鉴别诊断：急性白血病起病急骤，骨髓涂片及活检可见原始细胞明显增高。",
            "textbook_or_unrelated",
            "output_text",
        ),
    ],
)
async def test_fallback_llm_confirms_absence_with_privacy_redaction_and_response_compat(
    monkeypatch, case_kind, snippet, classification, response_style
):
    monkeypatch.setattr(
        "app.services.validation_material_source._captured_validation_material",
        lambda *_: {"schema": "pdfmat_012345abcdef"},
    )
    state = _make_sample_state(
        tables={
            "first_course_record": [
                {
                    "document_id": "fc-1",
                    "document_title": "首次病程记录",
                    "record_time": "2026-10-02 15:00:00",
                    "record_content": snippet,
                }
            ]
        },
        admission_datetime="2026-10-02 10:00:00",
        discharge_datetime="2026-10-12 09:00:00",
    )
    body = json.dumps(
        {
            "schema_version": ABSENCE_SCHEMA_VERSION,
            "orders": [],
            "snippets": [{"id": "T1", "classification": classification}],
        },
        ensure_ascii=False,
    )
    if response_style == "openai":
        raw_resp: dict[str, Any] = {
            "choices": [{"finish_reason": "stop", "message": {"content": body}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 15, "total_tokens": 55},
        }
    elif response_style == "content":
        raw_resp = {"content": body}
    else:
        raw_resp = {"output_text": body}

    client = _StubLLMClient([raw_resp])
    published, calls = await _run_pathology_family(state, llm_client=client)
    assert calls == 1
    assert "13812345678" not in client.prompts[0]
    assert "张三" not in client.prompts[0]
    for rule_id in PATH_RULES:
        assert published[rule_id]["status"] == "not_applicable"
        assert published[rule_id]["reason_code"] == "trigger_absent_complete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "snippet", "llm_response"),
    [
        (
            "performed_this_visit",
            "2026-10-05 已行内镜下活检并送病理检查。",
            {
                "schema_version": ABSENCE_SCHEMA_VERSION,
                "orders": [],
                "snippets": [{"id": "T1", "classification": "current_visit_pathology_performed_or_sent"}],
            },
        ),
        (
            "temporal_boundary_rejects_in_visit_date_labeled_historical",
            "2026-10-05 骨髓活检：提示增生减低。",
            {
                "schema_version": ABSENCE_SCHEMA_VERSION,
                "orders": [],
                "snippets": [{"id": "T1", "classification": "historical_prior_visit"}],
            },
        ),
        (
            "unknown_classification",
            "提及病理结果待明确。",
            {
                "schema_version": ABSENCE_SCHEMA_VERSION,
                "orders": [],
                "snippets": [{"id": "T1", "classification": "unknown"}],
            },
        ),
        (
            "invalid_json",
            "建议必要时行活检。",
            "not valid json",
        ),
        (
            "llm_transport_error",
            "建议必要时行活检。",
            RuntimeError("upstream timeout"),
        ),
        (
            "missing_client",
            "建议必要时行活检。",
            None,
        ),
    ],
)
async def test_fallback_llm_fail_closed_counterexamples_stay_data_gap(
    monkeypatch, variant, snippet, llm_response
):
    monkeypatch.setattr(
        "app.services.validation_material_source._captured_validation_material",
        lambda *_: {"schema": "pdfmat_012345abcdef"},
    )
    state = _make_sample_state(
        tables={
            "first_course_record": [
                {
                    "document_id": "fc-1",
                    "document_title": "首次病程记录",
                    "record_time": "2026-10-05 16:00:00",
                    "record_content": snippet,
                }
            ]
        },
        admission_datetime="2026-10-02 10:00:00",
        discharge_datetime="2026-10-12 09:00:00",
    )
    client = None if llm_response is None else _StubLLMClient([llm_response])
    published, _calls = await _run_pathology_family(state, llm_client=client)
    for rule_id in PATH_RULES:
        assert published[rule_id]["status"] == "data_gap"
        assert published[rule_id]["reason_code"] == "source_empty"


def test_extract_response_text_supports_all_formats():
    assert _extract_response_text({"choices": [{"finish_reason": "stop", "message": {"content": "a"}}]}) == "a"
    assert _extract_response_text({"choices": [{"finish_reason": "length", "message": {"content": "a"}}]}) is None
    assert _extract_response_text({"content": "b"}) == "b"
    assert _extract_response_text({"text": "c"}) == "c"
    assert _extract_response_text({"output_text": "d"}) == "d"
    assert _extract_response_text({"response": "e"}) == "e"


@pytest.mark.asyncio
async def test_shenhe_report_end_to_end_compliant_01_03_and_missing_surgery_gap_02(monkeypatch):
    monkeypatch.setattr(
        "app.services.validation_material_source._captured_validation_material",
        lambda *_: {"schema": "pdfmat_012345abcdef"},
    )
    state = _make_sample_state(
        tables={
            "pathology_exam_master": [
                {
                    "document_id": "pm-1",
                    "pathology_exam_id": "EX-1",
                    "pathology_id": "P-1",
                    "specimen_name": "阑尾",
                    "request_datetime": "2026-09-10 15:30:00",
                }
            ],
            "pathology_exam_report": [
                {
                    "document_id": "pr-1",
                    "pathology_exam_id": "EX-1",
                    "pathology_id": "P-1",
                    "specimen_name": "阑尾",
                    "report_status": "审核",
                    "report_datetime": "2026-09-14 10:20:00",
                    "review_datetime": "2026-09-14 10:20:00",
                    "reviewer": "审核医师A",
                    "diagnosis": "(阑尾)：急性化脓性阑尾炎。",
                    "eye_findings": "带系膜阑尾一段。",
                }
            ],
            "postsurg_firstcourse_record": [
                {
                    "document_id": "ps-1",
                    "document_title": "术后首次病程记录",
                    "record_time": "2026-09-10 18:10:00",
                    "record_content": "手术方式：腹腔镜下阑尾切除术。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "dc-1",
                    "document_title": "术前记录",
                    "record_time": "2026-09-10 15:00:00",
                    "record_content": "术前准备完善，拟行手术治疗。",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "sc-1",
                    "document_title": "主任医师查房记录",
                    "record_time": "2026-09-16 09:30:00",
                    "record_content": "2026-09-14 病理检查提示(阑尾)：急性化脓性阑尾炎，今日已告知家属。",
                }
            ],
        },
        admission_datetime="2026-09-10 11:00:00",
        discharge_datetime="2026-09-17 09:00:00",
    )
    # 06-02-01 (substantive_formal_report) + 06-02-02 (not_documented in pre-op daily course) + 06-02-03 (documented in post-report senior course)
    client = _StubLLMClient(
        [
            {
                "schema_version": PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [
                    {
                        "report": "R1",
                        "state": "substantive_formal_report",
                        "quote": "急性化脓性阑尾炎",
                    }
                ],
            },
            {
                "schema_version": DOC_SCHEMA_VERSION,
                "events": [{"event": "P1", "state": "not_documented", "document": None, "quote": None}],
            },
            {
                "schema_version": DOC_SCHEMA_VERSION,
                "events": [
                    {
                        "event": "P1",
                        "state": "documented",
                        "document": "d1",
                        "quote": "2026-09-14 病理检查提示(阑尾)：急性化脓性阑尾炎",
                    }
                ],
            },
        ]
    )
    published, calls = await _run_pathology_family(
        state,
        llm_client=client,
        admission_datetime="2026-09-10 11:00:00",
        discharge_datetime="2026-09-17 09:00:00",
    )
    assert calls == 3  # 06-02-01 病理实质性核验 + 06-02-02 取材 + 06-02-03 结果
    assert published["LX0609-06-02-01"]["status"] == "compliant"
    assert published["LX0609-06-02-02"]["status"] == "data_gap"
    assert published["LX0609-06-02-02"]["reason_code"] == "source_empty"
    assert published["LX0609-06-02-03"]["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("report_datetime", "expected_status", "expected_reason"),
    [
        # 术后 3 天回报且完整病程均未记录 -> 确定非术中冰冻，允许认定 non_compliant。
        ("2026-09-02 11:40:00", "non_compliant", "requirement_violated"),
        # 手术当天回报且手术记录缺失 -> 可能属术中冰冻写入手术记录，保持保守 data_gap。
        ("2026-08-30 14:00:00", "data_gap", "candidate_scope_incomplete"),
    ],
)
async def test_06_02_03_postop_undocumented_vs_same_day_missing_surgery_guard(
    monkeypatch, report_datetime, expected_status, expected_reason
):
    monkeypatch.setattr(
        "app.services.validation_material_source._captured_validation_material",
        lambda *_: {"schema": "pdfmat_012345abcdef"},
    )
    state = _make_sample_state(
        tables={
            "pathology_exam_master": [
                {
                    "document_id": "pm-1",
                    "pathology_exam_id": "EX-1",
                    "pathology_id": "P-1",
                    "specimen_name": "右肺上叶",
                    "request_datetime": "2026-08-29 18:00:00",
                }
            ],
            "pathology_exam_report": [
                {
                    "document_id": "pr-1",
                    "pathology_exam_id": "EX-1",
                    "pathology_id": "P-1",
                    "specimen_name": "右肺上叶",
                    "report_status": "审核",
                    "report_datetime": report_datetime,
                    "review_datetime": report_datetime,
                    "reviewer": "审核医师B",
                    "diagnosis": "(右肺上叶)：肺叶切除标本，浸润性腺癌。",
                }
            ],
            "postsurg_firstcourse_record": [
                {
                    "document_id": "ps-1",
                    "document_title": "术后首次病程记录",
                    "record_time": "2026-08-30 12:15:00",
                    "record_content": "手术方式：胸腔镜右肺上叶切除术。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "dc-1",
                    "document_title": "日常病程记录",
                    "record_time": "2026-09-05 09:00:00",
                    "record_content": "患者术后恢复尚可，伤口干洁，继续抗感染治疗。",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "sc-1",
                    "document_title": "主任医师查房记录",
                    "record_time": "2026-09-10 09:00:00",
                    "record_content": "一般情况良好，准备拔除胸管。",
                }
            ],
        },
        admission_datetime="2026-08-19 09:00:00",
        discharge_datetime="2026-09-14 09:30:00",
    )
    client = _StubLLMClient(
        [
            {
                "schema_version": DOC_SCHEMA_VERSION,
                "events": [{"event": "P1", "state": "not_documented", "document": None, "quote": None}],
            }
        ]
    )
    published, calls = await _run_pathology_family(
        state,
        rule_ids=("LX0609-06-02-03",),
        llm_client=client,
        admission_datetime="2026-08-19 09:00:00",
        discharge_datetime="2026-09-14 09:30:00",
    )
    assert calls == 1
    assert published["LX0609-06-02-03"]["status"] == expected_status
    assert published["LX0609-06-02-03"]["reason_code"] == expected_reason

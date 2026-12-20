"""MEDQC-DEFECT-DECISION-FIX-01 三条质控规则缺陷判定链路最小整改永久回归测试。

严格使用全合成数据与确定性模型替身（零真实患者信息、零外部模型调用、零生产库连接），
覆盖任务规范第十节全部四类场景：
A. LX0609-06-02-01 病理报告完整性（空报告/待回报/待补充/按需LLM/多事件/跨命名空间键保护）
B. LX0609-04-04-03 麻醉方式冲突与局麻豁免 LLM 语义核验（含 CH-0404-G01、拟/实区分、既往/本次、多台手术、模型异常 fail-closed）
C. LX0609-06-02-02 病理取材情况判定链路（手术记录/日常病程正式合同、禁读上级查房、手术缺失保护、PDF 与 CDM 自动取材双模式）
D. 证据与调用安全（来源隔离、跨就诊隔离、正负号/小数点/比较符号引文保护、同会话缓存防重复调用）
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

import pytest
from sqlalchemy.engine import make_url

from app.database import connection as business
from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services import validation_material_source as vms
from app.services.clinical_source_contract import KEYS
from app.services.luxian_0609 import anesthesia_method_semantics as ane_sem
from app.services.luxian_0609 import native_surgery_document_execution as doc_exec
from app.services.luxian_0609 import native_tumor_pathology_execution as tumor_exec
from app.services.luxian_0609 import pathology_report_completeness as prc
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
from app.services.luxian_0609.pathology_documentation_extraction import (
    SCHEMA_VERSION as PATHO_DOC_SCHEMA,
)
from app.services.material_review import material_review

IDENTITY = ("INST_FIX01", "pdfp_FIX01_001", "pdfv_FIX01_001")


@pytest.fixture(autouse=True)
def _isolated_business_engine(monkeypatch, tmp_path):
    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path))
    monkeypatch.setattr(
        business,
        "engine",
        SimpleNamespace(url=make_url("postgresql://synthetic@invalid.test/synthetic")),
    )
    monkeypatch.setattr(
        vms,
        "_captured_validation_material",
        lambda *_args, **_kw: {"schema": "pdfmat_fix01_synth"},
    )


class _StubLLMClient:
    def __init__(self, responses: Sequence[Any]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []
        self.calls = 0

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        self.prompts.append(prompt)
        if not self._responses:
            raise AssertionError("unexpected extra llm call")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict) and "choices" in item:
            return item
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110},
            "_api_time": 0.02,
        }


def _make_pdf_state(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    identity: tuple[str, str, str] = IDENTITY,
    val_docs: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    base: dict[str, list[dict[str, Any]]] = {
        "inpat_registration": [
            {
                "admission_datetime": "2026-10-01 08:00:00+08:00",
                "discharge_datetime": "2026-10-10 10:00:00+08:00",
            }
        ],
        "inpat_nondrug_order": [
            {
                "order_id": "ord-1",
                "order_type": "护理",
                "order_name": "二级护理",
                "order_status": "执行",
                "prescribed_datetime": "2026-10-01 08:00:00+08:00",
            }
        ],
        "pathology_exam_master": [],
        "pathology_exam_report": [],
        "surgery_record": [],
        "anesthesia_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
        "postsurg_firstcourse_record": [],
        "surgery_application": [],
        "surgery_safecheck_record": [],
        "surgery_inventory_record": [],
        "surgery_risk_assessment": [],
        "presurg_summary": [],
        "presurg_discussion": [],
        "surgery_inform_consent": [],
        "discharge_record": [],
    }
    for k, rows in tables.items():
        base[k] = [dict(r) for r in rows]

    norm: dict[str, list[dict[str, Any]]] = {}
    cols: dict[str, list[str]] = {}
    id_cols: dict[str, list[str]] = {}
    for k, rows in base.items():
        norm[k] = [
            {"institute_id": identity[0], "patient_id": identity[1], "visit_id": identity[2], **r}
            for r in rows
        ]
        extra = [fk for r in norm[k] for fk in r.keys()]
        cols[k] = list(dict.fromkeys([*KEYS, *extra, "record_content"]))
        id_cols[k] = list(KEYS)
    return {
        "protocol": material.PROTOCOL,
        "identity": list(identity),
        "binding": material.source_binding(identity),
        "schema": "pdfmat_fix01_synth",
        "tables": norm,
        "columns": cols,
        "read_contract": {"table_identity_columns": id_cols},
        "validation_material": {
            "identity": list(identity),
            "schema": "pdfmat_fix01_synth",
            "documents": list(val_docs),
        },
    }


def _make_cdm_state(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    proven_complete: bool = False,
) -> dict[str, Any]:
    state = _make_pdf_state(tables, identity=("INST_CDM", "PAT_CDM_01", "VIS_CDM_01"))
    sources = {}
    for k, rows in state["tables"].items():
        desc = auto_scope.describe_source(state["columns"][k], rows, status="structure_ready")
        if proven_complete:
            desc["coverage"] = "complete"
            desc["can_judge_clinical_absence"] = True
            desc["status"] = "available" if rows else "empty"
            desc["publication"] = "verified"
        sources[k] = desc
    state["binding"] = "cdm-auto-v1:FIX01"
    state["schema"] = "cdm"
    state.pop("validation_material", None)
    state["automatic_material"] = {
        "protocol": auto_scope.PROTOCOL,
        "sources": sources,
        "publication": {"status": "metadata_available" if proven_complete else "metadata_unavailable", "rows": {}},
    }
    return state


async def _run_pathology(
    state: dict[str, Any],
    *,
    rule_ids: Sequence[str],
    llm_client: Any = None,
) -> tuple[dict[str, dict[str, Any]], int]:
    inst, pat, vis = state["identity"]
    horizon = {
        "institute_id": inst,
        "patient_id": pat,
        "visit_id": vis,
        "record_scene": "final",
        "evaluation_basis": "discharge_datetime",
        "resolution_status": "resolved",
        "evaluation_horizon": "2026-10-10",
        "admission_datetime": "2026-10-01 08:00:00",
        "discharge_datetime": "2026-10-10 10:00:00",
        "discharge_time_precision": "datetime",
    }
    with material.activate(state), material_review():
        sess = build_luxian_0609_evidence_read_session(
            selected_rule_ids=tuple(rule_ids),
            institute_id=inst,
            patient_id=pat,
            visit_id=vis,
            source_schema=state["schema"],
            created_at="2026-10-12T09:00:00+08:00",
            row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
                source_key=source_key,
                rows=state["tables"].get(source_key.split(".")[0], []),
                truncated=False,
                limit_rows=200,
            ),
            evaluation_horizon_snapshot=horizon,
        )
        res = await tumor_exec.execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=tuple(rule_ids),
            decision_rule_ids=tuple(rule_ids),
            wrapper_rules=(),
            evidence_payload=None,
            institute_id=inst,
            patient_id=pat,
            visit_id=vis,
            source_schema=state["schema"],
            llm_client=llm_client,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res.decisions,
            expected_rule_ids=tuple(rule_ids),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        facts_map = dict(res.customer_display_facts)
        out = {
            item.rule_id: finalize_luxian_0609_reduced_customer_result(
                decision=item,
                raw_customer_display_facts=facts_map.get(item.rule_id),
                evidence_snapshot=sess.snapshot,
                evidence_materials=sess.materials,
            )
            for item in reduced
        }
    return out, res.llm_call_count


async def _run_040403(
    state: dict[str, Any],
    *,
    llm_client: Any = None,
) -> tuple[dict[str, Any], int]:
    inst, pat, vis = state["identity"]
    with material.activate(state), material_review():
        sess = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-04-04-03",),
            institute_id=inst,
            patient_id=pat,
            visit_id=vis,
            source_schema=state["schema"],
            created_at="2026-10-12T09:00:00+08:00",
            row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
                source_key=source_key,
                rows=state["tables"].get(source_key.split(".")[0], []),
                truncated=False,
                limit_rows=200,
            ),
        )
        res = await doc_exec.execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-04-03",),
            decision_rule_ids=("LX0609-04-04-03",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=llm_client,
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res.decisions,
            expected_rule_ids=("LX0609-04-04-03",),
            snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )[0]
        pub = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(res.customer_display_facts).get("LX0609-04-04-03"),
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
        )
    return pub, res.llm_call_count


# ===========================================================================
# A. P0-1: LX0609-06-02-01 病理报告完整性
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_label", "report_row"),
    [
        (
            "timestamp_only_all_blank",
            {"pathology_id": "p1", "report_datetime": "2026-10-04 10:00:00+08:00", "diagnosis": "", "record_content": ""},
        ),
        (
            "timestamp_with_pending_text",
            {"pathology_id": "p2", "report_datetime": "2026-10-04 10:00:00+08:00", "diagnosis": "", "record_content": "报告未出，待回报"},
        ),
        (
            "no_timestamp_placeholder_to_supplement",
            {"pathology_id": "p3", "report_datetime": "", "diagnosis": "", "record_content": "病理报告单（待补充，无病理诊断及镜下所见）。"},
        ),
        (
            "ch_060201_d01_exact_placeholder",
            {"pathology_id": "p-61d1", "report_datetime": "2026-10-04 10:00:00+08:00", "diagnosis": "", "specimen_name": "", "record_content": "病理报告单（待补充，无病理诊断及镜下所见）。"},
        ),
        (
            "draft_status_blocked",
            {"pathology_id": "p4", "report_datetime": "2026-10-04 10:00:00+08:00", "report_status": "草稿", "diagnosis": "慢性胆囊炎"},
        ),
        (
            "cancelled_status_blocked",
            {"pathology_id": "p5", "report_datetime": "2026-10-04 10:00:00+08:00", "report_status": "已取消", "diagnosis": "慢性胆囊炎"},
        ),
        (
            "revoked_document_status_blocked",
            {"pathology_id": "p6", "report_datetime": "2026-10-04 10:00:00+08:00", "document_status": "已撤销", "diagnosis": "慢性胆囊炎"},
        ),
    ],
)
async def test_p01_blank_pending_placeholder_or_blocked_report_never_compliant(case_label: str, report_row: dict[str, Any]):
    state = _make_pdf_state(
        {
            "pathology_exam_master": [{"pathology_id": report_row["pathology_id"], "specimen_name": "胆囊组织"}],
            "pathology_exam_report": [report_row],
        }
    )
    out, calls = await _run_pathology(state, rule_ids=("LX0609-06-02-01",), llm_client=_StubLLMClient([]))
    assert calls == 0
    assert out["LX0609-06-02-01"]["status"] == "data_gap"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_label", "report_row", "llm_state", "llm_quote"),
    [
        (
            "normal_full_report",
            {"pathology_id": "p1", "report_datetime": "2026-10-04 10:00:00+08:00", "diagnosis": "慢性胆囊炎。", "eye_findings": "灰红胆囊一只。"},
            "substantive_formal_report",
            "慢性胆囊炎。",
        ),
        (
            "empty_diagnosis_with_substantive_findings",
            {"pathology_id": "p2", "report_datetime": "2026-10-04 10:00:00+08:00", "diagnosis": "", "microscope_findings": "黏膜慢性炎细胞浸润，未见异型增生。"},
            "substantive_formal_report",
            "黏膜慢性炎细胞浸润",
        ),
        (
            "substantive_diagnosis_with_ihc_pending_note",
            {"pathology_id": "p3", "report_datetime": "2026-10-04 10:00:00+08:00", "diagnosis": "（胃窦）中分化腺癌，免疫组化结果待回报。"},
            "substantive_with_pending_addon",
            "（胃窦）中分化腺癌",
        ),
    ],
)
async def test_p01_formal_substantive_report_verified_via_llm(
    case_label: str, report_row: dict[str, Any], llm_state: str, llm_quote: str
):
    state = _make_pdf_state(
        {
            "pathology_exam_master": [{"pathology_id": report_row["pathology_id"], "specimen_name": "组织"}],
            "pathology_exam_report": [report_row],
        }
    )
    client = _StubLLMClient(
        [
            {
                "schema_version": prc.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [{"report": "R1", "state": llm_state, "quote": llm_quote}],
            }
        ]
    )
    out, calls = await _run_pathology(state, rule_ids=("LX0609-06-02-01",), llm_client=client)
    assert calls == 1
    assert out["LX0609-06-02-01"]["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("llm_reply", "expected_status"),
    [
        (
            {
                "schema_version": prc.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [{"report": "R1", "state": "placeholder_or_in_process", "quote": "标本已接收，切片制作中"}],
            },
            "data_gap",
        ),
        (
            {
                "schema_version": prc.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [{"report": "R1", "state": "substantive_formal_report", "quote": "标本已接收，切片制作中"}],
            },
            "compliant",
        ),
        (RuntimeError("llm timeout"), "data_gap"),
        ("invalid-json", "data_gap"),
        (
            {
                "schema_version": prc.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [{"report": "R1", "state": "substantive_formal_report", "quote": "伪造不存在的病理诊断"}],
            },
            "data_gap",
        ),
    ],
)
async def test_p01_ambiguous_prose_only_report_uses_llm_and_fails_closed(llm_reply: Any, expected_status: str):
    state = _make_pdf_state(
        {
            "pathology_exam_master": [{"pathology_id": "p-amb", "specimen_name": "胃窦组织"}],
            "pathology_exam_report": [
                {
                    "pathology_id": "p-amb",
                    "report_datetime": "2026-10-04 10:00:00+08:00",
                    "diagnosis": "",
                    "record_content": "标本已接收，切片制作中，正式结论另行发放。",
                }
            ],
        }
    )
    responses = [llm_reply] if isinstance(llm_reply, Exception) else [llm_reply, llm_reply]
    client = _StubLLMClient(responses)
    out, calls = await _run_pathology(state, rule_ids=("LX0609-06-02-01",), llm_client=client)
    assert calls >= 1
    assert out["LX0609-06-02-01"]["status"] == expected_status


@pytest.mark.asyncio
async def test_p01_request_only_multi_event_partial_missing_and_namespace_isolation():
    # 1. 仅申请无报告 -> data_gap（0 次模型调用）
    st_req = _make_pdf_state({"pathology_exam_master": [{"pathology_id": "p1", "specimen_name": "组织"}]})
    out_req, calls_req = await _run_pathology(st_req, rule_ids=("LX0609-06-02-01",), llm_client=_StubLLMClient([]))
    assert calls_req == 0
    assert out_req["LX0609-06-02-01"]["status"] == "data_gap"

    # 2. 多事件部分缺失（E1有效，E2缺失）-> 不得用E1覆盖E2 -> data_gap
    st_multi = _make_pdf_state(
        {
            "pathology_exam_master": [
                {"pathology_id": "p1", "specimen_name": "胆囊"},
                {"pathology_id": "p2", "specimen_name": "淋巴结", "record_content": "已完成病理检查。"},
            ],
            "pathology_exam_report": [{"pathology_id": "p1", "diagnosis": "慢性胆囊炎。"}],
        }
    )
    sub_client = lambda: _StubLLMClient(
        [
            {
                "schema_version": prc.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [{"report": "R1", "state": "substantive_formal_report", "quote": "慢性胆囊炎。"}],
            }
        ]
    )
    out_multi, _ = await _run_pathology(st_multi, rule_ids=("LX0609-06-02-01",), llm_client=sub_client())
    assert out_multi["LX0609-06-02-01"]["status"] == "data_gap"

    # 3. 不同业务键命名空间（pathology_exam_id vs pathology_id）不得错误关联 -> data_gap
    st_ns = _make_pdf_state(
        {
            "pathology_exam_master": [{"pathology_exam_id": "SAME-1", "specimen_name": "胆囊"}],
            "pathology_exam_report": [{"pathology_id": "SAME-1", "diagnosis": "慢性胆囊炎。"}],
        }
    )
    out_ns, _ = await _run_pathology(st_ns, rule_ids=("LX0609-06-02-01",), llm_client=sub_client())
    assert out_ns["LX0609-06-02-01"]["status"] == "data_gap"


# ===========================================================================
# B. P0-2: LX0609-04-04-03 麻醉方式冲突与局麻豁免 LLM 语义核验
# ===========================================================================


@pytest.mark.asyncio
async def test_p02_ch_0404_g01_conflict_blocked_via_llm_and_offline_guard():
    state = _make_pdf_state(
        {
            "surgery_record": [
                {
                    "document_id": "sr-0404g1",
                    "surgery_name": "体表肿物切除术",
                    "anesthesia_method": "局部麻醉",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:40:00+08:00",
                    "record_time": "2026-10-03 12:00:00+08:00",
                    "record_content": "在全身麻醉下行体表肿物切除术，麻醉满意，术中生命体征平稳。",
                }
            ]
        }
    )
    client = _StubLLMClient(
        [
            {
                "schema_version": ane_sem.SCHEMA_VERSION,
                "events": [
                    {
                        "event": "S1",
                        "method_category": "non_local",
                        "quote": "在全身麻醉下行体表肿物切除术",
                    }
                ],
            }
        ]
    )
    pub, calls = await _run_040403(state, llm_client=client)
    assert calls == 1
    assert pub["status"] == "data_gap"
    assert pub["reason_code"] == "association_failed"

    # 无模型客户端时同样 fail-closed，绝不错误放行局麻豁免。
    pub_offline, calls_offline = await _run_040403(state, llm_client=None)
    assert calls_offline == 0
    assert pub_offline["status"] == "data_gap"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_label", "prose", "llm_cat", "llm_quote", "expected_status"),
    [
        (
            "consistent_local",
            "在局部浸润麻醉下行体表脂肪瘤切除术，过程顺利。",
            "local_only",
            "在局部浸润麻醉下行体表脂肪瘤切除术",
            "not_applicable",
        ),
        (
            "no_label_intubation_non_local",
            "经口气管插管静脉复合诱导下行肿物切除术，生命体征平稳。",
            "non_local",
            "经口气管插管静脉复合诱导下行肿物切除术",
            "data_gap",
        ),
        (
            "planned_local_converted_to_general",
            "术前拟行局部麻醉，术中因患者疼痛不耐受改为静脉全身麻醉完成手术。",
            "non_local",
            "改为静脉全身麻醉完成手术",
            "data_gap",
        ),
        (
            "historical_general_current_local",
            "既往2020年全麻下行胆囊切除术，本次在局部浸润麻醉下行体表脂肪瘤切除术。",
            "local_only",
            "本次在局部浸润麻醉下行体表脂肪瘤切除术",
            "not_applicable",
        ),
        (
            "prose_no_method_mentioned",
            "患者无麻醉药物过敏史，本次体表肿物切除顺利，缝合切口。",
            "no_method_mentioned",
            None,
            "not_applicable",
        ),
        (
            "prose_ambiguous_or_conflict",
            "术中麻醉方式记录矛盾，难以确认具体方式。",
            "ambiguous_or_conflict",
            "术中麻醉方式记录矛盾",
            "data_gap",
        ),
    ],
)
async def test_p02_anesthesia_semantic_scenarios(
    case_label: str, prose: str, llm_cat: str, llm_quote: str | None, expected_status: str
):
    state = _make_pdf_state(
        {
            "surgery_record": [
                {
                    "document_id": f"sr-{case_label}",
                    "surgery_name": "体表肿物切除术",
                    "anesthesia_method": "局部麻醉",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:40:00+08:00",
                    "record_time": "2026-10-03 12:00:00+08:00",
                    "record_content": prose,
                }
            ]
        }
    )
    client = _StubLLMClient(
        [
            {
                "schema_version": ane_sem.SCHEMA_VERSION,
                "events": [{"event": "S1", "method_category": llm_cat, "quote": llm_quote}],
            }
        ]
    )
    pub, calls = await _run_040403(state, llm_client=client)
    assert calls == 1
    assert pub["status"] == expected_status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_kind", "responses"),
    [
        ("timeout", [TimeoutError("llm request timed out")]),
        ("exception", [RuntimeError("upstream 503")]),
        ("invalid_json", ["not-json", "still-not-json"]),
        (
            "truncated",
            [
                {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}], "usage": {"prompt_tokens": 20, "completion_tokens": 20, "total_tokens": 40}},
                {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}], "usage": {"prompt_tokens": 20, "completion_tokens": 20, "total_tokens": 40}},
            ],
        ),
        (
            "ungrounded_quote",
            [
                {"schema_version": ane_sem.SCHEMA_VERSION, "events": [{"event": "S1", "method_category": "local_only", "quote": "模型自行编造的局麻引文"}]},
                {"schema_version": ane_sem.SCHEMA_VERSION, "events": [{"event": "S1", "method_category": "local_only", "quote": "模型自行编造的局麻引文"}]},
            ],
        ),
    ],
)
async def test_p02_llm_failures_never_grant_local_exemption(failure_kind: str, responses: list[Any]):
    state = _make_pdf_state(
        {
            "surgery_record": [
                {
                    "document_id": "sr-fail",
                    "surgery_name": "体表肿物切除术",
                    "anesthesia_method": "局部麻醉",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:40:00+08:00",
                    "record_time": "2026-10-03 12:00:00+08:00",
                    "record_content": "在局部浸润麻醉下行肿物切除术。",
                }
            ]
        }
    )
    pub, calls = await _run_040403(state, llm_client=_StubLLMClient(responses))
    assert calls >= 1
    assert pub["status"] == "data_gap"
    assert pub["reason_code"] == "semantic_extraction_unresolved"


@pytest.mark.asyncio
async def test_p02_multi_surgery_same_visit_isolates_conflicted_local_session():
    # 同一次住院 2 台手术：第1台结构化写局麻但正文写全麻；第2台全麻且有麻醉单 -> 绝不掩盖第1台冲突！
    state = _make_pdf_state(
        {
            "surgery_record": [
                {
                    "document_id": "sr-1",
                    "surgery_name": "体表肿物切除术",
                    "anesthesia_method": "局部麻醉",
                    "surgery_begin_time": "2026-10-02 09:00:00+08:00",
                    "surgery_end_time": "2026-10-02 09:30:00+08:00",
                    "record_time": "2026-10-02 12:00:00+08:00",
                    "record_content": "在全身麻醉下行体表肿物切除术，过程顺利。",
                },
                {
                    "document_id": "sr-2",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-10-04 09:00:00+08:00",
                    "surgery_end_time": "2026-10-04 10:30:00+08:00",
                    "record_time": "2026-10-04 13:00:00+08:00",
                    "record_content": "全麻下行胆囊切除术。",
                },
            ],
            "anesthesia_record": [
                {
                    "document_id": "ane-2",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-10-04 09:00:00+08:00",
                    "record_time": "2026-10-04 10:40:00+08:00",
                    "record_content": "麻醉方式：全身麻醉\n手术开始时间：2026-10-04 09:00:00+08:00\n过程平稳。",
                }
            ],
        }
    )
    client = _StubLLMClient(
        [
            {
                "schema_version": ane_sem.SCHEMA_VERSION,
                "events": [{"event": "S1", "method_category": "non_local", "quote": "在全身麻醉下行体表肿物切除术"}],
            }
        ]
    )
    pub, calls = await _run_040403(state, llm_client=client)
    assert calls == 1
    assert pub["status"] == "data_gap"
    assert pub["reason_code"] == "association_failed"


# ===========================================================================
# C. P1-1: LX0609-06-02-02 病理取材情况判定链路（PDF & CDM 双模式）
# ===========================================================================


@pytest.mark.asyncio
async def test_p11_surgery_record_present_undocumented_vs_documented_pdf_and_cdm():
    base_tables = {
        "surgery_record": [
            {
                "document_id": "sr-62d1",
                "surgery_name": "腹腔镜胆囊切除术",
                "anesthesia_method": "全身麻醉",
                "surgery_begin_time": "2026-10-02 09:00:00+08:00",
                "surgery_end_time": "2026-10-02 10:00:00+08:00",
                "record_time": "2026-10-02 14:00:00+08:00",
                "record_content": "全麻下常规分离胆囊三角，夹闭切断胆囊管及胆囊动脉，顺行剥离胆囊床，止血彻底，关闭切口。",
            }
        ],
        "pathology_exam_master": [{"pathology_id": "p-62d1", "specimen_name": "胆囊组织"}],
        "pathology_exam_report": [
            {
                "pathology_id": "p-62d1",
                "specimen_name": "胆囊组织",
                "diagnosis": "慢性胆囊炎",
                "report_datetime": "2026-10-04 10:00:00+08:00",
            }
        ],
    }
    not_doc_resp = [{"schema_version": PATHO_DOC_SCHEMA, "events": [{"event": "P1", "state": "not_documented", "document": None, "quote": None}]}]

    # 1. PDF 模式完整手术记录未记取材 -> non_compliant
    out_pdf, calls_pdf = await _run_pathology(_make_pdf_state(base_tables), rule_ids=("LX0609-06-02-02",), llm_client=_StubLLMClient(not_doc_resp))
    assert calls_pdf == 1
    assert out_pdf["LX0609-06-02-02"]["status"] == "non_compliant"
    assert out_pdf["LX0609-06-02-02"]["reason_code"] == "requirement_violated"

    # 2. CDM 自动取材未证明覆盖（coverage=unknown）-> 保持 data_gap，绝不误判临床缺陷！
    out_cdm_unproven, _ = await _run_pathology(_make_cdm_state(base_tables, proven_complete=False), rule_ids=("LX0609-06-02-02",), llm_client=_StubLLMClient(not_doc_resp))
    assert out_cdm_unproven["LX0609-06-02-02"]["status"] == "data_gap"

    # 3. CDM 自动取材具备真实已核验完整覆盖证明 -> 允许判定 non_compliant
    out_cdm_proven, _ = await _run_pathology(_make_cdm_state(base_tables, proven_complete=True), rule_ids=("LX0609-06-02-02",), llm_client=_StubLLMClient(not_doc_resp))
    assert out_cdm_proven["LX0609-06-02-02"]["status"] == "non_compliant"

    # 4. 合法取材已记录 -> PDF 与 CDM 模式均正常 compliant
    doc_tables = {
        **base_tables,
        "surgery_record": [
            {
                **base_tables["surgery_record"][0],
                "record_content": "全麻下切除胆囊，将胆囊标本常规固定送病理检查。",
            }
        ],
    }
    doc_resp = [{"schema_version": PATHO_DOC_SCHEMA, "events": [{"event": "P1", "state": "documented", "document": "d1", "quote": "将胆囊标本常规固定送病理检查"}]}]
    for st in (_make_pdf_state(doc_tables), _make_cdm_state(doc_tables, proven_complete=False)):
        out_ok, _ = await _run_pathology(st, rule_ids=("LX0609-06-02-02",), llm_client=_StubLLMClient(doc_resp))
        assert out_ok["LX0609-06-02-02"]["status"] == "compliant"


@pytest.mark.asyncio
async def test_p11_nonsurgical_biopsy_excludes_senior_course_and_protects_incomplete_daily_or_missing_surgery():
    # 1. 非手术活检，仅禁止来源 senior_course_record 写了取材，daily_course_record 完整但未写 -> non_compliant，且查房文本绝不入 prompt
    biopsy_tables = {
        "pathology_exam_master": [{"pathology_id": "p-b1", "specimen_name": "胃窦组织"}],
        "pathology_exam_report": [
            {"pathology_id": "p-b1", "specimen_name": "胃窦组织", "diagnosis": "慢性胃炎", "report_datetime": "2026-10-04 10:00:00+08:00"}
        ],
        "daily_course_record": [
            {"document_id": "dc-1", "record_time": "2026-10-02 16:00:00+08:00", "record_content": "今日饮食可，无腹痛腹胀，继续抑酸护胃治疗。"}
        ],
        "senior_course_record": [
            {"document_id": "sc-1", "record_time": "2026-10-03 09:00:00+08:00", "record_content": "主任医师查房：昨日胃镜下已取胃窦活检组织2块送病理检查。"}
        ],
    }
    client = _StubLLMClient([{"schema_version": PATHO_DOC_SCHEMA, "events": [{"event": "P1", "state": "not_documented", "document": None, "quote": None}]}])
    out_biopsy, calls = await _run_pathology(_make_pdf_state(biopsy_tables), rule_ids=("LX0609-06-02-02",), llm_client=client)
    assert calls == 1
    assert "主任医师查房" not in client.prompts[0]
    assert out_biopsy["LX0609-06-02-02"]["status"] == "non_compliant"

    # 2. 存在已实施手术证据但手术记录缺失 -> 保持 data_gap / source_empty
    missing_surg_tables = {
        **biopsy_tables,
        "postsurg_firstcourse_record": [
            {"document_id": "ps-1", "record_time": "2026-10-02 18:00:00+08:00", "record_content": "术后首次病程记录：已完成腹腔镜胃部分切除术。"}
        ],
    }
    out_ms, _ = await _run_pathology(
        _make_pdf_state(missing_surg_tables),
        rule_ids=("LX0609-06-02-02",),
        llm_client=_StubLLMClient([{"schema_version": PATHO_DOC_SCHEMA, "events": [{"event": "P1", "state": "not_documented", "document": None, "quote": None}]}]),
    )
    assert out_ms["LX0609-06-02-02"]["status"] == "data_gap"
    assert out_ms["LX0609-06-02-02"]["reason_code"] == "source_empty"

    # 3. 日常病程为空（未取得应阅读的文书）或暂扣（held）-> 保持 data_gap
    for bad_daily in (
        [],
        [{"document_id": "dc-held", "validation_material_state": "held", "record_time": "2026-10-02 16:00:00+08:00", "record_content": "今日平稳。"}],
    ):
        bad_tables = {**biopsy_tables, "daily_course_record": bad_daily}
        out_bad, _ = await _run_pathology(
            _make_pdf_state(bad_tables),
            rule_ids=("LX0609-06-02-02",),
            llm_client=_StubLLMClient([{"schema_version": PATHO_DOC_SCHEMA, "events": [{"event": "P1", "state": "not_documented", "document": None, "quote": None}]}]),
        )
        assert out_bad["LX0609-06-02-02"]["status"] == "data_gap"

    # 4. 多个病理事件无法关联（未关联申请）-> data_gap
    unlinked_tables = {
        **biopsy_tables,
        "pathology_exam_master": [
            {"pathology_id": "p-b1", "specimen_name": "胃窦组织"},
            {"pathology_id": "p-unlinked", "specimen_name": "十二指肠组织"},
        ],
    }
    out_unlinked, _ = await _run_pathology(_make_pdf_state(unlinked_tables), rule_ids=("LX0609-06-02-02",), llm_client=_StubLLMClient([]))
    assert out_unlinked["LX0609-06-02-02"]["status"] == "data_gap"


# ===========================================================================
# D. 证据与调用安全（符号保真、缓存去重、跨病例隔离、来源隔离）
# ===========================================================================


def test_d_quote_grounding_preserves_signs_decimals_and_comparators():
    body = "术中予丙泊酚1.5mg/kg诱导，肌松监测TOF-0，SpO2≥98%，BP>90/60mmHg，+10ml补液。"
    doc = {"body": body, "original_body": body}
    assert ane_sem._restore_grounded_quote("丙泊酚1.5mg/kg诱导", doc) == "丙泊酚1.5mg/kg诱导"
    assert ane_sem._restore_grounded_quote("SpO2≥98%", doc) == "SpO2≥98%"
    # 严禁删除小数点、正负号或比较符号后伪装命中！
    assert ane_sem._restore_grounded_quote("丙泊酚15mg/kg诱导", doc) is None
    assert ane_sem._restore_grounded_quote("TOF0", doc) is None
    assert ane_sem._restore_grounded_quote("SpO298%", doc) is None
    assert ane_sem._restore_grounded_quote("BP90/60mmHg", doc) is None
    assert ane_sem._restore_grounded_quote("10ml补液", doc) is not None  # 子串本身存在；测试缺失正号跨词元篡改：
    assert ane_sem._restore_grounded_quote("，10ml补液", doc) is None


@pytest.mark.asyncio
async def test_d_anesthesia_semantics_cache_reuse_and_cross_visit_isolation():
    class _Holder:
        pass

    m1, m2 = _Holder(), _Holder()
    doc1 = ane_sem.AnesthesiaCandidateDocument(
        row_key=101,
        source_label="手术记录",
        surgery_name="体表肿物切除术",
        surgery_time="2026-10-03 09:00:00",
        body="在局部浸润麻醉下行体表肿物切除术。",
    )
    client = _StubLLMClient(
        [
            {"schema_version": ane_sem.SCHEMA_VERSION, "events": [{"event": "S1", "method_category": "local_only", "quote": "在局部浸润麻醉下行体表肿物切除术"}]},
            {"schema_version": ane_sem.SCHEMA_VERSION, "events": [{"event": "S1", "method_category": "non_local", "quote": "在全身麻醉下行体表肿物切除术"}]},
        ]
    )
    # 同会话两次调用仅发生 1 次物理 LLM 调用
    r1 = await ane_sem.verify_anesthesia_method_semantics(documents=[doc1], llm_client=client, materials=m1, snapshot_hash="h" * 64)
    r2 = await ane_sem.verify_anesthesia_method_semantics(documents=[doc1], llm_client=client, materials=m1, snapshot_hash="h" * 64)
    assert r1.llm_call_count == 1
    assert r2.llm_call_count == 0 and r2.cache_hit is True
    assert r1.verdicts[101].category == r2.verdicts[101].category == "local_only"

    # 不同就诊（不同 materials / snapshot_hash）严格隔离，绝不串用缓存
    doc2 = ane_sem.AnesthesiaCandidateDocument(
        row_key=101,
        source_label="手术记录",
        surgery_name="体表肿物切除术",
        surgery_time="2026-10-03 09:00:00",
        body="在全身麻醉下行体表肿物切除术。",
    )
    r3 = await ane_sem.verify_anesthesia_method_semantics(documents=[doc2], llm_client=client, materials=m2, snapshot_hash="z" * 64)
    assert r3.llm_call_count == 1 and r3.cache_hit is False
    assert r3.verdicts[101].category == "non_local"


# ===========================================================================
# E. R2 专项永久回归：P0-1 麻醉去正则直通 LLM、P0-2 病理全字段 LLM 核验、P1-1 CDM 发布证明白名单
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_label", "prose", "llm_cat", "llm_quote", "expected_status", "expected_reason"),
    [
        (
            "english_general_anesthesia",
            "General anesthesia was administered for this procedure.",
            "non_local",
            "General anesthesia was administered",
            "data_gap",
            "association_failed",
        ),
        (
            "abbreviation_GA_extubation",
            "本次手术采用GA，术毕拔管。",
            "non_local",
            "本次手术采用GA，术毕拔管",
            "data_gap",
            "association_failed",
        ),
        (
            "planned_nonlocal_actual_local",
            "术前拟行全身麻醉，因患者高龄评估后本次实际改行局部浸润麻醉完成手术。",
            "local_only",
            "本次实际改行局部浸润麻醉完成手术",
            "not_applicable",
            "eligibility_not_met",
        ),
    ],
)
async def test_r2_p01_anesthesia_bypasses_no_keyword_filter_and_fails_closed(
    case_label: str,
    prose: str,
    llm_cat: str,
    llm_quote: str,
    expected_status: str,
    expected_reason: str,
):
    """P0-1：英文、缩写（GA）与复杂拟/实表达必须无正则拦截直通 LLM，且无模型/超时严格 fail-closed。"""
    assert not hasattr(doc_exec, "_ANESTHESIA_TOPIC_CUE_PATTERN")
    assert not hasattr(doc_exec, "_prose_has_unverified_anesthesia_narrative")

    state = _make_pdf_state(
        {
            "surgery_record": [
                {
                    "document_id": f"sr-r2-{case_label}",
                    "surgery_name": "合成外科手术",
                    "anesthesia_method": "局部麻醉",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:40:00+08:00",
                    "record_time": "2026-10-03 12:00:00+08:00",
                    "record_content": prose,
                }
            ]
        }
    )
    client = _StubLLMClient(
        [
            {
                "schema_version": ane_sem.SCHEMA_VERSION,
                "events": [{"event": "S1", "method_category": llm_cat, "quote": llm_quote}],
            }
        ]
    )
    pub, calls = await _run_040403(state, llm_client=client)
    assert calls == 1
    assert (pub["status"], pub["reason_code"]) == (expected_status, expected_reason)

    # 超时与空客户端均严格 fail-closed 为 data_gap，绝不误豁免
    pub_timeout, calls_timeout = await _run_040403(state, llm_client=_StubLLMClient([TimeoutError("timeout")]))
    assert calls_timeout == 1
    assert pub_timeout["status"] == "data_gap"

    pub_none, calls_none = await _run_040403(state, llm_client=None)
    assert calls_none == 0
    assert pub_none["status"] == "data_gap"


@pytest.mark.asyncio
async def test_r2_p01_anesthesia_empty_prose_zero_llm_and_truncated_prose_fail_closed():
    """P0-1 边界：无正文纯结构化局麻保持 0 调用豁免；正文被截断时严格 fail-closed 且不调用 LLM。"""
    state_empty = _make_pdf_state(
        {
            "surgery_record": [
                {
                    "document_id": "sr-r2-empty",
                    "surgery_name": "体表肿物切除术",
                    "anesthesia_method": "局部麻醉",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:30:00+08:00",
                    "record_content": "",
                }
            ]
        }
    )
    pub_empty, calls_empty = await _run_040403(state_empty, llm_client=_StubLLMClient([]))
    assert calls_empty == 0
    assert pub_empty["status"] == "not_applicable"

    state_trunc = _make_pdf_state(
        {
            "surgery_record": [
                {
                    "document_id": "sr-r2-trunc",
                    "surgery_name": "体表肿物切除术",
                    "anesthesia_method": "局部麻醉",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:30:00+08:00",
                    "record_content": "手术经过略……",
                    "content_truncated": True,
                }
            ]
        }
    )
    pub_trunc, calls_trunc = await _run_040403(state_trunc, llm_client=_StubLLMClient([]))
    assert calls_trunc == 0
    assert pub_trunc["status"] == "data_gap"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("diag_text", "llm_state", "llm_quote", "expected_status"),
    [
        ("待定", "placeholder_or_in_process", "待定", "data_gap"),
        ("尚未出报告", "not_yet_issued", "尚未出报告", "data_gap"),
        ("正在制片中", "placeholder_or_in_process", "正在制片中", "data_gap"),
        ("未见恶性细胞。", "substantive_formal_report", "未见恶性细胞。", "compliant"),
        ("（胃窦）中分化腺癌，免疫组化待回报。", "substantive_with_pending_addon", "（胃窦）中分化腺癌", "compliant"),
    ],
)
async def test_r2_p02_structured_diagnosis_goes_through_unified_llm_and_fails_closed(
    diag_text: str, llm_state: str, llm_quote: str, expected_status: str
):
    """P0-2：结构化诊断中的自然语言占位与真实诊断统一交由 LLM 判断，且缺失/失败/空客户端均 fail-closed。"""
    state = _make_pdf_state(
        {
            "pathology_exam_master": [{"pathology_id": "p-r2", "specimen_name": "胃窦组织"}],
            "pathology_exam_report": [
                {
                    "pathology_id": "p-r2",
                    "report_datetime": "2026-10-04 10:00:00+08:00",
                    "diagnosis": diag_text,
                }
            ],
        }
    )
    client = _StubLLMClient(
        [
            {
                "schema_version": prc.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [{"report": "R1", "state": llm_state, "quote": llm_quote}],
            }
        ]
    )
    out, calls = await _run_pathology(state, rule_ids=("LX0609-06-02-01",), llm_client=client)
    assert calls == 1
    assert out["LX0609-06-02-01"]["status"] == expected_status

    # 无模型客户端 / 模型异常均严格 fail-closed，绝不默认判合规
    out_none, calls_none = await _run_pathology(state, rule_ids=("LX0609-06-02-01",), llm_client=None)
    assert calls_none == 0
    assert out_none["LX0609-06-02-01"]["status"] == "data_gap"

    out_err, calls_err = await _run_pathology(
        state, rule_ids=("LX0609-06-02-01",), llm_client=_StubLLMClient([TimeoutError("timeout")])
    )
    assert calls_err == 1
    assert out_err["LX0609-06-02-01"]["status"] == "data_gap"


@pytest.mark.asyncio
async def test_r2_p02_multifield_conflict_batching_and_session_cache():
    """P0-2：同报告多字段冲突联合送模拦截；多报告单次批调用；同会话复用不重复调用。"""
    # 1. 多字段冲突：diagnosis 写实质诊断，record_content 写报告作废 -> 联合送入 LLM 且判 uncertain_or_conflict -> data_gap
    conflict_state = _make_pdf_state(
        {
            "pathology_exam_master": [{"pathology_id": "p-conf", "specimen_name": "胃窦组织"}],
            "pathology_exam_report": [
                {
                    "pathology_id": "p-conf",
                    "report_datetime": "2026-10-04 10:00:00+08:00",
                    "diagnosis": "（胃窦）中分化腺癌",
                    "record_content": "该病理报告已作废，请重新取材送检。",
                }
            ],
        }
    )
    conflict_client = _StubLLMClient(
        [
            {
                "schema_version": prc.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [{"report": "R1", "state": "uncertain_or_conflict", "quote": None}],
            }
        ]
    )
    out_conf, calls_conf = await _run_pathology(
        conflict_state, rule_ids=("LX0609-06-02-01",), llm_client=conflict_client
    )
    assert calls_conf == 1
    assert "中分化腺癌" in conflict_client.prompts[0] and "已作废" in conflict_client.prompts[0]
    assert out_conf["LX0609-06-02-01"]["status"] == "data_gap"

    # 2. 同住院 2 份病理报告合并为 1 次批调用 + 同证据会话复用 0 次额外调用
    class _SessionHolder:
        snapshot_hash = "s" * 64

    holder = _SessionHolder()
    rows = [
        {"pathology_id": "p-b1", "diagnosis": "慢性胃炎。"},
        {"pathology_id": "p-b2", "diagnosis": "肠上皮化生。"},
    ]
    batch_client = _StubLLMClient(
        [
            {
                "schema_version": prc.PATHOLOGY_REPORT_SUBSTANCE_SCHEMA_VERSION,
                "reports": [
                    {"report": "R1", "state": "substantive_formal_report", "quote": "慢性胃炎。"},
                    {"report": "R2", "state": "substantive_formal_report", "quote": "肠上皮化生。"},
                ],
            }
        ]
    )
    r1 = await prc.verify_pathology_reports_substance(
        report_rows=rows, llm_client=batch_client, evidence_materials=holder, snapshot_hash="s" * 64
    )
    r2 = await prc.verify_pathology_reports_substance(
        report_rows=rows, llm_client=batch_client, evidence_materials=holder, snapshot_hash="s" * 64
    )
    assert r1.llm_call_count == 1 and r1.from_cache is False
    assert r2.llm_call_count == 0 and r2.from_cache is True
    assert batch_client.calls == 1
    assert r1.verdicts == r2.verdicts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pub_state", "global_pub_status", "row_override", "expected_status"),
    [
        ("verified", "metadata_available", None, "non_compliant"),
        ("receipt_verified", "metadata_available", None, "non_compliant"),
        ("failed", "metadata_available", None, "data_gap"),
        ("unknown", "metadata_available", None, "data_gap"),
        ("receipt_unverified", "metadata_available", None, "data_gap"),
        (None, "metadata_available", None, "data_gap"),
        ("", "metadata_available", None, "data_gap"),
        (123, "metadata_available", None, "data_gap"),
        ("partial_verified_future", "metadata_available", None, "data_gap"),
        ("verified", "metadata_unavailable", None, "data_gap"),
        ("verified", "failed", None, "data_gap"),
        ("verified", "metadata_available", {"status": "failed"}, "data_gap"),
    ],
)
async def test_r2_p11_cdm_publication_strict_positive_allowlist(
    pub_state: Any,
    global_pub_status: str,
    row_override: dict[str, Any] | None,
    expected_status: str,
):
    """P1-1：CDM 发布证明必须严格正向白名单校验，任何失败/未知/缺失/非字符串/未来枚举或全局矛盾一律阻断为 data_gap。"""
    base_tables = {
        "surgery_record": [
            {
                "document_id": "sr-r2-pub",
                "surgery_name": "腹腔镜胆囊切除术",
                "anesthesia_method": "全身麻醉",
                "surgery_begin_time": "2026-10-02 09:00:00+08:00",
                "surgery_end_time": "2026-10-02 10:00:00+08:00",
                "record_time": "2026-10-02 14:00:00+08:00",
                "record_content": "全麻下常规切除胆囊，止血彻底，关闭切口。",
            }
        ],
        "pathology_exam_master": [{"pathology_id": "p-r2-pub", "specimen_name": "胆囊组织"}],
        "pathology_exam_report": [
            {
                "pathology_id": "p-r2-pub",
                "specimen_name": "胆囊组织",
                "diagnosis": "慢性胆囊炎",
                "report_datetime": "2026-10-04 10:00:00+08:00",
            }
        ],
    }
    state = _make_cdm_state(base_tables, proven_complete=True)
    for src in ("surgery_record", "daily_course_record"):
        state["automatic_material"]["sources"][src]["publication"] = pub_state
    state["automatic_material"]["publication"]["status"] = global_pub_status
    if row_override is not None:
        state["automatic_material"]["publication"]["rows"]["surgery_record"] = row_override

    not_doc_resp = [
        {"schema_version": PATHO_DOC_SCHEMA, "events": [{"event": "P1", "state": "not_documented", "document": None, "quote": None}]}
    ]
    out, _ = await _run_pathology(state, rule_ids=("LX0609-06-02-02",), llm_client=_StubLLMClient(not_doc_resp))
    assert out["LX0609-06-02-02"]["status"] == expected_status

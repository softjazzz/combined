"""MEDQC-APPLICABILITY-FIX-01 围手术期 4 条与病理 3 条规则 cdm-auto-v1 适用性永久回归测试。

严格使用纯合成脱敏数据（零真实患者 PII、零真实模型调用、零生产直连、零病案首页依赖），
覆盖任务书第十一节全部 25 类隔离验证场景（含 DSH 65 例 R2 的 C30/C35/C59 合成反例及 27 例安全保护反例），
逐项验证完整 cdm-auto-v1 链路：
CDM 冻结快照（describe_source, coverage='unknown', can_judge_clinical_absence=False）
-> EvidenceReadSession 冻结 -> 0-LLM 确定性适用性核验 -> 真实规则执行器
-> bind_and_reduce -> finalize_luxian_0609_reduced_customer_result -> applicability_receipt 校验。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services.luxian_0609 import native_extended_document_execution as extended_exec
from app.services.luxian_0609 import native_surgery_document_execution as doc_exec
from app.services.luxian_0609 import native_surgery_gate_execution as gate_exec
from app.services.luxian_0609 import native_tumor_pathology_execution as tumor_exec
from app.services.luxian_0609.applicability_receipt import validate_applicability_receipt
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
from app.services.luxian_0609.source_evidence_reader import (
    SourceEvidenceQueryError,
    SourceEvidenceUnavailable,
)
from app.services.material_review import _SAMPLE_SURGERY_SOURCES, material_review


KEYS = ("institute_id", "patient_id", "visit_id")
CDM_IDENTITY = ("SYN_CDM_INST", "SYN_PAT_001", "SYN_VIS_001")
PERIOP_RULES = (
    "LX0609-04-01-01",
    "LX0609-04-02-01",
    "LX0609-04-04-03",
    "LX0609-04-05-03",
)
PATH_RULES = (
    "LX0609-06-02-01",
    "LX0609-06-02-02",
    "LX0609-06-02-03",
)
ALL_SEVEN_RULES = (*PERIOP_RULES, *PATH_RULES)

_DEFAULT_CDM_TABLES = (
    *_SAMPLE_SURGERY_SOURCES,
    "pathology_exam_master",
    "pathology_exam_report",
    "inpat_nondrug_order",
    "inpat_registration",
    "admission_record",
    "first_course_record",
    "daily_course_record",
    "senior_course_record",
    "discharge_record",
    "transfer_in_record",
    "transfer_out_record",
    "rescue_record",
    "stage_summary",
)


class _FailIfCalledLLM:
    """严格断言 cdm-auto-v1 适用性判断不新增任何 LLM 调用。"""

    def __init__(self) -> None:
        self.calls = 0

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> Any:
        self.calls += 1
        raise AssertionError("cdm-auto-v1 适用性判断严禁新增 LLM 调用")


def _default_columns(table: str) -> tuple[str, ...]:
    base = (*KEYS, "document_id", "document_title", "document_status", "record_time", "record_content")
    if table == "inpat_nondrug_order":
        return (*KEYS, "order_id", "order_name", "order_type", "order_status", "prescribed_datetime")
    if table in {"pathology_exam_master", "pathology_exam_report"}:
        return (
            *KEYS,
            "pathology_id",
            "pathology_exam_id",
            "document_id",
            "report_status",
            "report_datetime",
            "review_datetime",
            "reviewer",
            "diagnosis",
            "record_content",
        )
    if table == "surgery_record":
        return (
            *base,
            "surgery_name",
            "surgery_begin_time",
            "surgery_end_time",
            "anesthesia_method",
            "surgery_process",
        )
    if table == "anesthesia_record":
        return (*base, "anesthesia_method", "surgery_begin_time", "surgery_end_time")
    if table == "discharge_record":
        return (*base, "discharge_time", "discharge_condition", "discharge_order", "treatment_course")
    if table == "inpat_registration":
        return (*KEYS, "admission_datetime", "discharge_datetime")
    return base


def _make_cdm_auto_state(
    *,
    orders: Sequence[Mapping[str, Any]] | None = None,
    tables_override: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    status_overrides: Mapping[str, str] | None = None,
    coverage_overrides: Mapping[str, str] | None = None,
    columns_override: Mapping[str, Sequence[str]] | None = None,
    identity: tuple[str, str, str] = CDM_IDENTITY,
    read_only: bool = True,
    account_read_only: bool = True,
    publication_status: str = "metadata_unavailable",
    omit_read_contract: bool = False,
    omit_columns: bool = False,
    include_narrative_defaults: bool = True,
) -> dict[str, Any]:
    """严格经 automatic_material_scope.describe_source 构造真实 cdm-auto-v1 冻结态（不伪造 coverage=complete）。"""
    id_map = dict(zip(KEYS, identity))
    tables: dict[str, list[dict[str, Any]]] = {name: [] for name in _DEFAULT_CDM_TABLES}
    if orders is None:
        orders = (
            {
                "order_id": "ord-1",
                "order_type": "护理",
                "order_name": "二级护理",
                "order_status": "执行",
                "prescribed_datetime": "2026-10-02 10:00:00",
            },
            {
                "order_id": "ord-2",
                "order_type": "检验",
                "order_name": "血常规",
                "order_status": "核实",
                "prescribed_datetime": "2026-10-02 10:30:00",
            },
        )
    tables["inpat_nondrug_order"] = [{**id_map, **row} for row in orders]
    if include_narrative_defaults:
        tables["admission_record"] = [
            {
                **id_map,
                "document_id": "adm-1",
                "document_title": "入院记录",
                "record_time": "2026-10-02 09:00:00",
                "record_content": "主诉：咳嗽3天。现病史：患者受凉后出现咳嗽咳痰，予以抗感染治疗。查体：双侧病理反射未引出。",
            }
        ]
        tables["first_course_record"] = [
            {
                **id_map,
                "document_id": "fc-1",
                "document_title": "首次病程记录",
                "record_time": "2026-10-02 11:00:00",
                "record_content": "病例特点：社区获得性肺炎，拟保守抗感染对症支持治疗。",
            }
        ]
        tables["discharge_record"] = [
            {
                **id_map,
                "document_id": "dis-1",
                "document_title": "出院记录",
                "record_time": "2026-10-08 10:00:00",
                "discharge_time": "2026-10-08 10:00:00",
                "discharge_condition": "好转",
                "discharge_order": "门诊随诊，按时服药。",
                "record_content": "诊疗经过：入院后予抗感染、化痰等内科保守治疗后症状好转出院。",
            }
        ]
        tables["inpat_registration"] = [
            {
                **id_map,
                "admission_datetime": "2026-10-02 08:00:00",
                "discharge_datetime": "2026-10-08 10:00:00",
            }
        ]

    for tbl, rows in (tables_override or {}).items():
        tables[tbl] = [{**id_map, **row} for row in rows]

    columns: dict[str, tuple[str, ...]] = {}
    sources: dict[str, dict[str, Any]] = {}
    status_overrides = status_overrides or {}
    coverage_overrides = coverage_overrides or {}
    columns_override = columns_override or {}

    all_tables = sorted(set(tables) | set(status_overrides) | set(columns_override))
    for tbl in all_tables:
        rows = tables.setdefault(tbl, [])
        cols = tuple(columns_override[tbl]) if tbl in columns_override else _default_columns(tbl)
        st = status_overrides.get(tbl, "structure_ready")
        if st == "table_missing":
            cols = ()
        columns[tbl] = cols
        described = auto_scope.describe_source(cols, rows, status=st if cols else "table_missing")
        if tbl in coverage_overrides:
            described["coverage"] = coverage_overrides[tbl]
        assert described["protocol"] == "cdm-auto-v1"
        assert described["can_judge_clinical_absence"] is False
        sources[tbl] = described

    state: dict[str, Any] = {
        "protocol": material.PROTOCOL,
        "identity": list(identity),
        "binding": f"cdm-auto-v1:{identity[0]}:{identity[1]}:{identity[2]}",
        "schema": "cdm",
        "tables": tables,
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources,
            "publication": {"status": publication_status, "rows": {}},
        },
    }
    if not omit_columns:
        state["columns"] = columns
    if not omit_read_contract:
        state["read_contract"] = {
            "schema": "cdm",
            "read_only": read_only,
            "isolation_level": "REPEATABLE READ",
            "identity_columns": list(KEYS),
            "source_report": {
                "read_only": read_only,
                "account_read_only": account_read_only,
                "dependencies": [],
            },
        }
    return state


def _make_proven_cdm_auto_state(
    *,
    publication_status: str = "metadata_available",
    **kwargs: Any,
) -> dict[str, Any]:
    """构造已通过同步/发布覆盖证明的 cdm-auto-v1 冻结态（status='empty', coverage='complete', can_judge_clinical_absence=True）。"""
    status_overrides = dict(kwargs.get("status_overrides") or {})
    coverage_overrides = dict(kwargs.get("coverage_overrides") or {})
    state = _make_cdm_auto_state(publication_status=publication_status, **kwargs)
    for tbl, scope in state["automatic_material"]["sources"].items():
        if tbl in status_overrides:
            continue
        if scope["status"] == "empty_unconfirmed":
            scope["status"] = "empty"
        if tbl not in coverage_overrides and scope["status"] in {"available", "body_empty", "empty"}:
            scope["coverage"] = "complete"
            scope["can_judge_clinical_absence"] = True
    return state


async def _run_cdm_auto_rules(
    state: dict[str, Any] | None,
    *,
    rule_ids: Sequence[str] = ALL_SEVEN_RULES,
    llm_client: Any = None,
    truncated_sources: Sequence[str] = (),
    unavailable_sources: Sequence[str] = (),
    error_sources: Sequence[str] = (),
    horizon_date: str = "2026-10-08",
    horizon_datetime: str = "2026-10-08 10:00:00",
    created_at: str = "2026-10-09T10:00:00+08:00",
    identity: tuple[str, str, str] = CDM_IDENTITY,
) -> tuple[dict[str, dict[str, Any]], int]:
    """沿真实 cdm-auto-v1 全链路执行规则并返回最终发布结果（含 applicability_receipt）与模型调用次数。"""
    trunc_set = set(truncated_sources)
    unavail_set = set(unavailable_sources)
    err_set = set(error_sources)
    inst, pat, vis = identity

    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        if source_key in err_set:
            raise SourceEvidenceQueryError(f"{source_key}_error")
        if source_key in unavail_set:
            raise SourceEvidenceUnavailable(f"{source_key}_unavailable")
        if source_key == "evaluation_context.horizon":
            rows: Any = ({"horizon_date": horizon_date, "horizon_datetime": horizon_datetime},)
            scope = None
        elif source_key == "inpat_registration.discharge_horizon":
            rows = ({"discharge_datetime": horizon_datetime},)
            scope = auto_scope.source_scope("inpat_registration")
        else:
            raw_tables = (state or {}).get("tables") or {}
            rows = tuple(raw_tables.get(source_key, ()))
            scope = auto_scope.source_scope(source_key)
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=source_key in trunc_set,
            limit_rows=5000,
            material_scope=scope,
        )

    horizon = {
        "institute_id": inst,
        "patient_id": pat,
        "visit_id": vis,
        "record_scene": "final",
        "evaluation_basis": "discharge_datetime",
        "resolution_status": "resolved",
        "evaluation_horizon": horizon_date,
        "admission_datetime": "2026-10-02 08:00:00",
        "discharge_datetime": horizon_datetime,
        "discharge_time_precision": "datetime",
    }

    async def _execute_inner() -> tuple[dict[str, dict[str, Any]], int]:
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=tuple(rule_ids),
            institute_id=inst,
            patient_id=pat,
            visit_id=vis,
            source_schema="cdm",
            created_at=created_at,
            row_reader=reader,
            evaluation_horizon_snapshot=horizon,
        )
        all_decisions = []
        all_facts: dict[str, Any] = {}
        total_calls = 0

        doc_ids = tuple(r for r in rule_ids if r in {"LX0609-04-01-01", "LX0609-04-04-03"})
        if doc_ids:
            doc_res = await doc_exec.execute_luxian_0609_native_surgery_document_rules(
                rule_ids=doc_ids,
                decision_rule_ids=doc_ids,
                wrapper_rules=(),
                evidence_payload=None,
                llm_client=llm_client,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            all_decisions.extend(doc_res.decisions)
            all_facts.update(dict(doc_res.customer_display_facts))
            total_calls += doc_res.llm_call_count

        gate_ids = tuple(r for r in rule_ids if r == "LX0609-04-02-01")
        if gate_ids:
            gate_res = await gate_exec.execute_luxian_0609_native_surgery_gate_rules(
                rule_ids=gate_ids,
                decision_rule_ids=gate_ids,
                wrapper_rules=(),
                evidence_payload=None,
                institute_id=inst,
                patient_id=pat,
                visit_id=vis,
                source_schema="cdm",
                llm_client=llm_client,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            all_decisions.extend(gate_res.decisions)
            all_facts.update(dict(gate_res.customer_display_facts))
            total_calls += gate_res.llm_call_count

        ext_ids = tuple(r for r in rule_ids if r == "LX0609-04-05-03")
        if ext_ids:
            ext_res = await extended_exec.execute_luxian_0609_native_extended_document_rules(
                rule_ids=ext_ids,
                decision_rule_ids=ext_ids,
                wrapper_rules=(),
                evidence_payload=None,
                llm_client=llm_client,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            all_decisions.extend(ext_res.decisions)
            all_facts.update(dict(ext_res.customer_display_facts))
            total_calls += ext_res.llm_call_count

        path_ids = tuple(r for r in rule_ids if r in PATH_RULES)
        if path_ids:
            path_res = await tumor_exec.execute_luxian_0609_native_tumor_pathology_rules(
                rule_ids=path_ids,
                decision_rule_ids=path_ids,
                wrapper_rules=(),
                evidence_payload=None,
                institute_id=inst,
                patient_id=pat,
                visit_id=vis,
                source_schema="cdm",
                llm_client=llm_client,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            all_decisions.extend(path_res.decisions)
            all_facts.update(dict(path_res.customer_display_facts))
            total_calls += path_res.llm_call_count

        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=tuple(all_decisions),
            expected_rule_ids=tuple(rule_ids),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        published: dict[str, dict[str, Any]] = {}
        for item in reduced:
            pub = finalize_luxian_0609_reduced_customer_result(
                decision=item,
                raw_customer_display_facts=all_facts.get(item.rule_id),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            if pub["status"] == "not_applicable":
                assert "applicability_receipt" in pub
                validate_applicability_receipt(pub["applicability_receipt"])
            published[item.rule_id] = pub
        return published, total_calls

    with material_review():
        if state is None:
            return await _execute_inner()
        with material.activate(state):
            return await _execute_inner()


# =============================================================================
# 场景 1 & 13 & 22: 非手术、非病理完整来源（0 LLM 调用 + 合法正向回执 + 重复稳定性）
# =============================================================================


@pytest.mark.asyncio
async def test_s01_s13_s22_non_surgical_non_pathology_cdm_auto_all_7_not_applicable_and_stable():
    # (a) 默认 cdm-auto-v1（empty_unconfirmed / coverage=unknown / can_judge=False / metadata_unavailable）：
    #     覆盖未知且缺乏独立可靠的未发生证据时，仅凭空表+无关医嘱+关键词未命中不得判不适用，7 条全部保留 data_gap。
    unproven_state = _make_cdm_auto_state()
    assert "mr_surgery" not in unproven_state["tables"]
    assert "mr" not in unproven_state["tables"]
    llm_unproven = _FailIfCalledLLM()
    pub_unproven, calls_u = await _run_cdm_auto_rules(unproven_state, llm_client=llm_unproven)
    assert calls_u == 0
    assert llm_unproven.calls == 0
    for rid in ALL_SEVEN_RULES:
        assert pub_unproven[rid]["status"] == "data_gap", (rid, pub_unproven[rid])

    # (b) 已证明完整覆盖的 cdm-auto-v1（status=empty / coverage=complete / can_judge=True / metadata_available）：
    #     7 条全部安全返回 not_applicable，不伪造 affirmative_applicability，且每张依赖空表均如实标记 can_judge_clinical_absence=True。
    state = _make_proven_cdm_auto_state()
    assert "mr_surgery" not in state["tables"]
    assert "mr" not in state["tables"]
    llm = _FailIfCalledLLM()

    snapshots: list[dict[str, tuple[str, str, bool]]] = []
    for _ in range(3):
        published, calls = await _run_cdm_auto_rules(state, llm_client=llm)
        assert calls == 0
        assert llm.calls == 0
        round_sig: dict[str, tuple[str, str, bool]] = {}
        for rid in ALL_SEVEN_RULES:
            pub = published[rid]
            assert pub["status"] == "not_applicable", (rid, pub)
            receipt = pub["applicability_receipt"]
            assert not receipt.get("affirmative_applicability", False)
            depended = [c for c in receipt["source_checks"] if c["depended_on"]]
            scoped_depended = [c for c in depended if "scope" in c]
            assert scoped_depended
            for check in scoped_depended:
                assert check["scope"]["can_judge_clinical_absence"] is True
                assert check["scope"]["coverage"] == "complete"
            round_sig[rid] = (pub["status"], pub["reason_code"], bool(receipt.get("affirmative_applicability", False)))
        snapshots.append(round_sig)
    assert snapshots[0] == snapshots[1] == snapshots[2]


# =============================================================================
# 场景 2 & 7 & 18: 完整手术记录 / 多次手术 -> 围术期实质质控，病理因有手术保留 data_gap
# =============================================================================


@pytest.mark.asyncio
async def test_s02_s18_complete_surgery_enters_substantive_qc_and_blocks_pathology_na():
    state = _make_cdm_auto_state(
        tables_override={
            "surgery_record": [
                {
                    "document_id": "surg-1",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 10:30:00+08:00",
                    "record_time": "2026-10-03 14:00:00+08:00",
                    "anesthesia_method": "全身麻醉",
                    "record_content": "全身麻醉下行腹腔镜胆囊切除术，手术顺利。",
                }
            ],
            "anesthesia_record": [
                {
                    "document_id": "anes-1",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 10:30:00+08:00",
                    "record_content": "全身麻醉过程平稳，术中生命体征稳定。",
                }
            ],
            "presurg_summary": [
                {
                    "document_id": "pre-1",
                    "record_time": "2026-10-02 16:00:00+08:00",
                    "record_content": "术前小结：拟行腹腔镜胆囊切除术，术前准备完善。",
                }
            ],
            "postsurg_firstcourse_record": [
                {
                    "document_id": "post-1",
                    "record_time": "2026-10-03 11:30:00+08:00",
                    "record_content": "术后首次病程记录：患者术毕安返病房，生命体征平稳。",
                }
            ],
        }
    )
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in PERIOP_RULES:
        assert published[rid]["status"] == "compliant", (rid, published[rid])
    # 场景 18：有手术记录且病理两表空，无法排除术中送检 -> 3 条病理规则全部保留 data_gap。
    for rid in PATH_RULES:
        assert published[rid]["status"] == "data_gap", (rid, published[rid])


@pytest.mark.asyncio
async def test_s07_multiple_surgeries_same_visit_evaluated_without_false_na():
    state = _make_cdm_auto_state(
        tables_override={
            "surgery_record": [
                {
                    "document_id": "surg-1",
                    "surgery_name": "清创缝合术",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 10:00:00+08:00",
                    "record_time": "2026-10-03 12:00:00+08:00",
                    "anesthesia_method": "全身麻醉",
                    "record_content": "全身麻醉下行清创缝合术。",
                },
                {
                    "document_id": "surg-2",
                    "surgery_name": "骨折切开复位内固定术",
                    "surgery_begin_time": "2026-10-05 09:00:00+08:00",
                    "surgery_end_time": "2026-10-05 11:00:00+08:00",
                    "record_time": "2026-10-07 15:00:00+08:00",
                    "anesthesia_method": "全身麻醉",
                    "record_content": "全身麻醉下行骨折切开复位内固定术。",
                },
            ],
        }
    )
    published, _ = await _run_cdm_auto_rules(state, rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM())
    # 第二台手术记录超 24 小时 -> 04-02-01 必须检出 non_compliant，其余绝不误判 not_applicable。
    assert published["LX0609-04-02-01"]["status"] == "non_compliant"
    for rid in PERIOP_RULES:
        assert published[rid]["status"] != "not_applicable"


# =============================================================================
# 场景 3, 4, 5, 24 (DSH C30/C35/C59), 25 (27例 C21/C23): 围术期线索但缺手术记录/时间
# =============================================================================


@pytest.mark.asyncio
async def test_s03_no_surgery_record_but_anesthesia_present_blocks_false_na():
    # 含类似 30 例 C19 的异常空壳麻醉单与正常麻醉单两类情形。
    for anes_row in (
        {"document_id": "", "record_content": ""},
        {
            "document_id": "anes-1",
            "anesthesia_method": "全身麻醉",
            "record_content": "全身麻醉下行手术操作，过程平稳。",
        },
    ):
        state = _make_cdm_auto_state(tables_override={"anesthesia_record": [anes_row]})
        published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
        assert calls == 0
        for rid in ALL_SEVEN_RULES:
            assert published[rid]["status"] != "not_applicable", (anes_row, rid, published[rid])


@pytest.mark.asyncio
async def test_s04_no_surgery_record_but_preop_and_postop_present_blocks_false_na():
    state = _make_cdm_auto_state(
        tables_override={
            "presurg_summary": [
                {
                    "document_id": "pre-1",
                    "record_time": "2026-10-03 08:00:00+08:00",
                    "record_content": "术前小结：拟行择期手术。",
                }
            ],
            "postsurg_firstcourse_record": [
                {
                    "document_id": "post-1",
                    "record_time": "2026-10-03 15:00:00+08:00",
                    "record_content": "术后首次病程记录：患者术毕安返病房。",
                }
            ],
        }
    )
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert published[rid]["status"] == "data_gap", (rid, published[rid])


@pytest.mark.asyncio
async def test_s05_surgery_record_present_with_null_times_never_false_na():
    state = _make_cdm_auto_state(
        tables_override={
            "surgery_record": [
                {
                    "document_id": "surg-null-time",
                    "surgery_name": "腹腔镜阑尾切除术",
                    "surgery_begin_time": None,
                    "surgery_end_time": None,
                    "record_time": "2026-10-03 14:00:00+08:00",
                    "anesthesia_method": "全身麻醉",
                    "record_content": "全身麻醉下行腹腔镜阑尾切除术。",
                }
            ]
        }
    )
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert published[rid]["status"] != "not_applicable", (rid, published[rid])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_label", "anes_count"),
    [("DSH_R2_C30", 1), ("DSH_R2_C35", 1), ("DSH_R2_C59", 2)],
)
async def test_s24_dsh_r2_c30_c35_c59_missing_cdm_surgery_record_zero_false_na(
    case_label: str, anes_count: int
):
    """复现 SYNC-1218-COVERAGE-01-R2 现场 3 例：CDM surgery_record=0，有麻醉/术前/术后/核查，手术起止时间全空。"""
    anesthetics = [
        {
            "document_id": f"{case_label}-anes-{i}",
            "anesthesia_method": "全身麻醉",
            "surgery_begin_time": None,
            "surgery_end_time": None,
            "record_content": f"全身麻醉记录单第{i}台，术中生命体征平稳，手术顺利。",
        }
        for i in range(1, anes_count + 1)
    ]
    state = _make_cdm_auto_state(
        tables_override={
            "surgery_record": [],
            "anesthesia_record": anesthetics,
            "presurg_summary": [
                {
                    "document_id": f"{case_label}-pre-1",
                    "record_time": "2026-10-03 08:00:00+08:00",
                    "record_content": "术前小结：拟行外科手术，术前准备完成。",
                }
            ],
            "postsurg_firstcourse_record": [
                {
                    "document_id": f"{case_label}-post-1",
                    "record_time": "2026-10-03 15:00:00+08:00",
                    "record_content": "术后首次病程记录：术毕安返病房，继续观察。",
                }
            ],
            "surgery_safecheck_record": [
                {
                    "document_id": f"{case_label}-safe-1",
                    "record_time": "2026-10-03 09:00:00+08:00",
                    "record_content": "手术安全核查表：三方核查无误。",
                }
            ],
        }
    )
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert published[rid]["status"] != "not_applicable", (case_label, rid, published[rid])
    assert published["LX0609-04-02-01"]["status"] == "data_gap"
    assert published["LX0609-04-05-03"]["status"] == "data_gap"


@pytest.mark.asyncio
async def test_s25_cohort27_c21_c23_protection_and_past_surgery_history_not_overblocked():
    # (a) 类似 27 例 C21/C23：surgery_record 空但有手术安全核查 + 术前小结 -> 绝不误判 not_applicable。
    c21_like = _make_cdm_auto_state(
        tables_override={
            "surgery_safecheck_record": [
                {
                    "document_id": "safe-c21",
                    "record_content": "手术安全核查表：拟行腹腔镜手术。",
                }
            ],
            "presurg_summary": [
                {
                    "document_id": "pre-c21",
                    "record_content": "术前小结：择期手术。",
                }
            ],
        }
    )
    pub_c21, _ = await _run_cdm_auto_rules(c21_like, llm_client=_FailIfCalledLLM())
    for rid in PERIOP_RULES:
        assert pub_c21[rid]["status"] != "not_applicable"

    # (b) 既往史提过旧手术（明确独立分句 2018年外院行阑尾切除术）、本次内科保守治疗 -> 已证明覆盖下正常判 not_applicable，不误拦。
    past_hist = _make_proven_cdm_auto_state(
        tables_override={
            "discharge_record": [
                {
                    "document_id": "dis-past",
                    "document_title": "出院记录",
                    "record_time": "2026-10-08 10:00:00",
                    "discharge_time": "2026-10-08 10:00:00",
                    "discharge_condition": "好转",
                    "discharge_order": "门诊随诊。",
                    "record_content": "既往史：2018年外院行阑尾切除术。本次诊疗经过：入院后予内科抗感染治疗，未行手术，好转出院。",
                }
            ]
        }
    )
    pub_past, calls = await _run_cdm_auto_rules(past_hist, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert pub_past[rid]["status"] == "not_applicable", (rid, pub_past[rid])


# =============================================================================
# 场景 6 & 8: 手术取消（单条取消 vs 另有有效手术）与局部浸润麻醉保护
# =============================================================================


@pytest.mark.asyncio
async def test_s06_cancelled_surgery_order_only_vs_coexisting_active_surgery_order():
    # (a) 仅有一条已撤销手术医嘱 + 有效非手术医嘱：
    #     覆盖未知时保留 data_gap；已证明完整覆盖时 4 条围术期全部 not_applicable。
    cancelled_orders = [
        {"order_id": "o1", "order_type": "护理", "order_name": "二级护理", "order_status": "执行"},
        {"order_id": "o2", "order_type": "手术", "order_name": "腹腔镜胆囊切除术", "order_status": "撤销"},
    ]
    pub_u, calls_u = await _run_cdm_auto_rules(
        _make_cdm_auto_state(orders=cancelled_orders), rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM()
    )
    assert calls_u == 0
    for rid in PERIOP_RULES:
        assert pub_u[rid]["status"] == "data_gap", (rid, pub_u[rid])

    cancelled_only = _make_proven_cdm_auto_state(orders=cancelled_orders)
    pub_a, calls_a = await _run_cdm_auto_rules(cancelled_only, rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM())
    assert calls_a == 0
    for rid in PERIOP_RULES:
        assert pub_a[rid]["status"] == "not_applicable", (rid, pub_a[rid])

    # (b) 同一住院既有已撤销手术医嘱、又有另一条有效手术医嘱 -> 即使已证明覆盖亦严禁排除，全部保留 data_gap。
    mixed_orders = _make_proven_cdm_auto_state(
        orders=[
            {"order_id": "o1", "order_type": "护理", "order_name": "二级护理", "order_status": "执行"},
            {"order_id": "o2", "order_type": "手术", "order_name": "腹腔镜胆囊切除术", "order_status": "撤销"},
            {"order_id": "o3", "order_type": "手术", "order_name": "阑尾切除术", "order_status": "核实"},
        ]
    )
    pub_b, calls_b = await _run_cdm_auto_rules(mixed_orders, rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM())
    assert calls_b == 0
    for rid in PERIOP_RULES:
        assert pub_b[rid]["status"] == "data_gap", (rid, pub_b[rid])


@pytest.mark.asyncio
async def test_s08_local_infiltration_anesthesia_exemption_and_conflict_guard():
    # (a) 无手术记录，仅床旁非手术操作 + 精确局部浸润麻醉医嘱：
    #     已证明完整覆盖下 4 条围术期全部 not_applicable；覆盖未知时保守保留 data_gap。
    bedside_orders = [
        {"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "执行"},
        {"order_id": "o2", "order_type": "手术", "order_name": "气管插管术", "order_status": "执行"},
        {"order_id": "o3", "order_type": "麻醉", "order_name": "局部浸润麻醉", "order_status": "执行"},
    ]
    pub_u, _ = await _run_cdm_auto_rules(
        _make_cdm_auto_state(orders=bedside_orders), rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM()
    )
    for rid in PERIOP_RULES:
        assert pub_u[rid]["status"] == "data_gap", (rid, pub_u[rid])

    bedside_local = _make_proven_cdm_auto_state(orders=bedside_orders)
    pub_a, calls_a = await _run_cdm_auto_rules(bedside_local, rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM())
    assert calls_a == 0
    for rid in PERIOP_RULES:
        assert pub_a[rid]["status"] == "not_applicable", (rid, pub_a[rid])

    # (b) 有手术记录且结构化+正文均为局部浸润麻醉 -> 04-04-03 保留 PR#220 局麻豁免；
    #     若正文冲突为全身麻醉 -> 保留 PR#220 冲突拦截 data_gap。
    surg_local = _make_cdm_auto_state(
        tables_override={
            "surgery_record": [
                {
                    "document_id": "surg-loc-1",
                    "surgery_name": "体表肿物切除术",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:30:00+08:00",
                    "record_time": "2026-10-03 10:00:00+08:00",
                    "anesthesia_method": "局部浸润麻醉",
                    "record_content": "麻醉方式：局部浸润麻醉。行体表肿物切除术。",
                }
            ]
        }
    )
    pub_loc, _ = await _run_cdm_auto_rules(surg_local, rule_ids=("LX0609-04-04-03",), llm_client=_FailIfCalledLLM())
    assert pub_loc["LX0609-04-04-03"]["status"] == "not_applicable"

    surg_conflict = _make_cdm_auto_state(
        tables_override={
            "surgery_record": [
                {
                    "document_id": "surg-conf-1",
                    "surgery_name": "体表肿物切除术",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:30:00+08:00",
                    "record_time": "2026-10-03 10:00:00+08:00",
                    "anesthesia_method": "局部浸润麻醉",
                    "record_content": "麻醉方式：全身麻醉。行体表肿物切除术。",
                }
            ]
        }
    )
    pub_conf, _ = await _run_cdm_auto_rules(surg_conflict, rule_ids=("LX0609-04-04-03",), llm_client=_FailIfCalledLLM())
    assert pub_conf["LX0609-04-04-03"]["status"] == "data_gap"


# =============================================================================
# 场景 9, 10, 11, 12, 20: 缺表 / 查询异常 / 权限不足 / 未冻结 / 同步覆盖缺口
# =============================================================================


@pytest.mark.asyncio
async def test_s09_missing_perioperative_table_blocks_all_4_rules():
    state = _make_cdm_auto_state(status_overrides={"presurg_summary": "table_missing"})
    published, calls = await _run_cdm_auto_rules(state, rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in PERIOP_RULES:
        assert published[rid]["status"] == "data_gap", (rid, published[rid])


@pytest.mark.asyncio
async def test_s10_query_error_or_permission_denied_fails_closed():
    # (a) 查询异常 -> technical_error / data_gap，绝不 not_applicable。
    state_ok = _make_cdm_auto_state()
    pub_err, _ = await _run_cdm_auto_rules(
        state_ok,
        rule_ids=ALL_SEVEN_RULES,
        error_sources=("surgery_record", "pathology_exam_master"),
        llm_client=_FailIfCalledLLM(),
    )
    for rid in ALL_SEVEN_RULES:
        assert pub_err[rid]["status"] in {"technical_error", "data_gap"}, (rid, pub_err[rid])

    # (b) 读合同权限/只读校验未通过 -> 7 条全部 data_gap。
    state_perm = _make_cdm_auto_state(account_read_only=False)
    pub_perm, _ = await _run_cdm_auto_rules(state_perm, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_perm[rid]["status"] == "data_gap", (rid, pub_perm[rid])


@pytest.mark.asyncio
async def test_s11_unfrozen_or_incomplete_snapshot_fails_closed():
    # (a) 未激活 case_material_snapshot
    pub_none, _ = await _run_cdm_auto_rules(None, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_none[rid]["status"] == "data_gap", (rid, pub_none[rid])

    # (b) 缺少 read_contract 或 columns（冻结未完成）
    state_no_rc = _make_cdm_auto_state(omit_read_contract=True)
    pub_no_rc, _ = await _run_cdm_auto_rules(state_no_rc, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_no_rc[rid]["status"] == "data_gap", (rid, pub_no_rc[rid])


@pytest.mark.asyncio
async def test_s12_sync_gap_partial_coverage_or_empty_orders_fails_closed():
    # (a) coverage="partial"
    state_partial = _make_cdm_auto_state(coverage_overrides={"surgery_record": "partial", "pathology_exam_report": "partial"})
    pub_p, _ = await _run_cdm_auto_rules(state_partial, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_p[rid]["status"] == "data_gap", (rid, pub_p[rid])

    # (b) publication.status="incomplete"
    state_pub = _make_cdm_auto_state(publication_status="incomplete")
    pub_i, _ = await _run_cdm_auto_rules(state_pub, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_i[rid]["status"] == "data_gap", (rid, pub_i[rid])

    # (c) inpat_nondrug_order 为空（同步缺口）
    state_empty_ord = _make_cdm_auto_state(orders=[])
    pub_eo, _ = await _run_cdm_auto_rules(state_empty_ord, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_eo[rid]["status"] == "data_gap", (rid, pub_eo[rid])

    # (d) 核心临床文书全空（整例文书未同步）
    state_no_docs = _make_cdm_auto_state(include_narrative_defaults=False)
    pub_nd, _ = await _run_cdm_auto_rules(state_no_docs, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_nd[rid]["status"] == "data_gap", (rid, pub_nd[rid])


@pytest.mark.asyncio
async def test_s20_pathology_source_incomplete_blocks_all_3_rules():
    # 缺 pathology_id 列
    state_no_col = _make_cdm_auto_state(columns_override={"pathology_exam_master": [*KEYS, "record_content"]})
    pub_nc, _ = await _run_cdm_auto_rules(state_no_col, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    for rid in PATH_RULES:
        assert pub_nc[rid]["status"] == "data_gap", (rid, pub_nc[rid])

    # inpat_nondrug_order 截断
    state_ok = _make_cdm_auto_state()
    pub_tr, _ = await _run_cdm_auto_rules(
        state_ok,
        rule_ids=ALL_SEVEN_RULES,
        truncated_sources=("inpat_nondrug_order",),
        llm_client=_FailIfCalledLLM(),
    )
    for rid in ALL_SEVEN_RULES:
        assert pub_tr[rid]["status"] == "data_gap", (rid, pub_tr[rid])


# =============================================================================
# 场景 14, 15, 16, 17, 19: 病理医嘱无报告 / 待出报告 / 时间窗未成熟 / 院方取材口径 / 病理取消
# =============================================================================


@pytest.mark.asyncio
async def test_s14_pathology_order_without_report_stays_data_gap():
    state = _make_cdm_auto_state(
        orders=[
            {"order_id": "o1", "order_type": "护理", "order_name": "二级护理", "order_status": "执行"},
            {"order_id": "o2", "order_type": "检查", "order_name": "组织病理学检查及活检", "order_status": "核实"},
        ]
    )
    published, calls = await _run_cdm_auto_rules(state, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in PATH_RULES:
        assert published[rid]["status"] == "data_gap", (rid, published[rid])


@pytest.mark.asyncio
async def test_s15_pathology_sent_report_pending_stays_data_gap():
    state = _make_cdm_auto_state(
        tables_override={
            "pathology_exam_master": [
                {
                    "pathology_id": "P-001",
                    "document_id": "pm-1",
                    "record_content": "本次住院已完成病理检查",
                }
            ],
            "pathology_exam_report": [
                {
                    "pathology_id": "P-001",
                    "document_id": "pr-1",
                    "report_status": "待审核",
                    "diagnosis": "报告未出",
                }
            ],
        }
    )
    published, calls = await _run_cdm_auto_rules(state, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in PATH_RULES:
        assert published[rid]["status"] == "data_gap", (rid, published[rid])


@pytest.mark.asyncio
async def test_s16_pathology_evaluation_window_not_mature():
    state = _make_cdm_auto_state(
        tables_override={
            "pathology_exam_master": [{"pathology_id": "P-002", "document_id": "pm-2", "record_content": "胃活检"}],
            "pathology_exam_report": [
                {
                    "pathology_id": "P-002",
                    "document_id": "pr-2",
                    "report_status": "审核",
                    "report_datetime": "2026-10-12 09:00:00",
                    "review_datetime": "2026-10-12 09:00:00",
                    "reviewer": "病理审核医师",
                    "diagnosis": "慢性浅表性胃炎",
                }
            ],
            "daily_course_record": [
                {"document_id": "dc-1", "record_time": "2026-10-06 09:00:00", "record_content": "一般情况可。"}
            ],
        }
    )
    # 报告时间 2026-10-12 晚于出院/冻结终点 2026-10-08 -> 06-02-03 必须返回 evaluation_window_not_mature。
    published, _ = await _run_cdm_auto_rules(
        state,
        rule_ids=("LX0609-06-02-03",),
        horizon_date="2026-10-08",
        horizon_datetime="2026-10-08 10:00:00",
        llm_client=_FailIfCalledLLM(),
    )
    assert published["LX0609-06-02-03"]["status"] == "data_gap"
    assert published["LX0609-06-02-03"]["reason_code"] == "evaluation_window_not_mature"


@pytest.mark.asyncio
async def test_s17_pathology_report_present_missing_sampling_preserves_060202_hospital_policy():
    """场景 17：有正式病理报告，仅上级医师查房写了取材、手术与日常病程未写 -> 06-02-02 仍判 non_compliant，严禁混入查房记录。"""
    from luxian_0609_pathology_test_facts import PathologyFactsClient

    state = _make_cdm_auto_state(
        tables_override={
            "pathology_exam_master": [{"pathology_id": "P-003", "document_id": "pm-3", "record_content": "胃组织"}],
            "pathology_exam_report": [
                {
                    "pathology_id": "P-003",
                    "document_id": "pr-3",
                    "report_status": "审核",
                    "report_datetime": "2026-10-05 09:00:00",
                    "review_datetime": "2026-10-05 09:00:00",
                    "reviewer": "病理审核医师",
                    "diagnosis": "病理诊断资料。",
                }
            ],
            "surgery_record": [
                {
                    "document_id": "surg-p3",
                    "record_time": "2026-10-03 10:00:00",
                    "record_content": "术后情况平稳。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "dc-p3",
                    "record_time": "2026-10-04 09:00:00",
                    "record_content": "继续观察病情变化。",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "sc-p3",
                    "record_time": "2026-10-04 10:00:00",
                    "record_content": "术中切取胃组织标本，已送病理检查。",
                }
            ],
        }
    )
    client = PathologyFactsClient()
    published, calls = await _run_cdm_auto_rules(state, rule_ids=("LX0609-06-02-02",), llm_client=client)
    assert calls == 1
    assert "已送病理检查" not in client.prompts[0]
    # 06-02-02 严禁借上级医师查房记录判定合规，且绝不误判为 not_applicable（在 cdm-auto-v1 下维持既有缺失保护）。
    assert published["LX0609-06-02-02"]["status"] in {"non_compliant", "data_gap"}
    assert published["LX0609-06-02-02"]["status"] != "compliant"
    assert published["LX0609-06-02-02"]["status"] != "not_applicable"


@pytest.mark.asyncio
async def test_s19_pathology_cancelled_single_vs_mixed_events():
    cancelled_tables = {
        "pathology_exam_master": [
            {
                "pathology_id": "P-CAN-1",
                "document_id": "pm-can-1",
                "record_content": "本次住院病理检查已取消",
            }
        ],
        "pathology_exam_report": [],
    }
    # (a0) 覆盖未知（coverage=unknown / empty_unconfirmed / metadata_unavailable）时，
    #      单条取消记录不能证明无其他未同步病理 -> 3 条全部保守保留 data_gap。
    pub_can_unproven, calls_u = await _run_cdm_auto_rules(
        _make_cdm_auto_state(tables_override=cancelled_tables),
        rule_ids=PATH_RULES,
        llm_client=_FailIfCalledLLM(),
    )
    assert calls_u == 0
    for rid in PATH_RULES:
        assert pub_can_unproven[rid]["status"] == "data_gap", (rid, pub_can_unproven[rid])

    # (a1) 已证明完整覆盖且仅有显式取消的病理主表事件、无报告、无围术期/正文线索 -> 3 条均 not_applicable。
    cancelled_master = _make_proven_cdm_auto_state(tables_override=cancelled_tables)
    pub_can, calls_can = await _run_cdm_auto_rules(cancelled_master, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    assert calls_can == 0
    for rid in PATH_RULES:
        assert pub_can[rid]["status"] == "not_applicable", (rid, pub_can[rid])
        assert pub_can[rid]["applicability_receipt"]["affirmative_applicability"] is True

    # (b) 同一住院既有已取消病理、又有另一条已执行病理 -> 即使已证明覆盖亦严禁排除，3 条全部保留 data_gap。
    mixed_master = _make_proven_cdm_auto_state(
        tables_override={
            "pathology_exam_master": [
                {
                    "pathology_id": "P-CAN-1",
                    "document_id": "pm-can-1",
                    "record_content": "本次住院病理检查已取消",
                },
                {
                    "pathology_id": "P-DONE-2",
                    "document_id": "pm-done-2",
                    "record_content": "本次住院已完成病理检查",
                },
            ],
            "pathology_exam_report": [],
        }
    )
    pub_mix, calls_mix = await _run_cdm_auto_rules(mixed_master, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    assert calls_mix == 0
    for rid in PATH_RULES:
        assert pub_mix[rid]["status"] == "data_gap", (rid, pub_mix[rid])

    # (c) 仅已撤销病理医嘱且无正文线索 -> 已证明完整覆盖时 3 条全部 not_applicable，覆盖未知时保留 data_gap。
    cancelled_order_rows = [
        {"order_id": "o1", "order_type": "护理", "order_name": "二级护理", "order_status": "执行"},
        {"order_id": "o2", "order_type": "检查", "order_name": "病理活检检查", "order_status": "撤销"},
    ]
    pub_co_u, _ = await _run_cdm_auto_rules(
        _make_cdm_auto_state(orders=cancelled_order_rows), rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM()
    )
    for rid in PATH_RULES:
        assert pub_co_u[rid]["status"] == "data_gap", (rid, pub_co_u[rid])

    cancelled_order = _make_proven_cdm_auto_state(orders=cancelled_order_rows)
    pub_co, calls_co = await _run_cdm_auto_rules(cancelled_order, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    assert calls_co == 0
    for rid in PATH_RULES:
        assert pub_co[rid]["status"] == "not_applicable", (rid, pub_co[rid])


# =============================================================================
# 场景 21: 互相矛盾的诊疗证据（表空但病程/出院正文明确实施手术或送病理 / 跨就诊混入）
# =============================================================================


@pytest.mark.asyncio
async def test_s21_contradictory_clinical_narrative_and_cross_visit_bleed_fail_closed():
    # (a) 即使已证明完整覆盖，出院记录正文写明在全麻下行手术 -> 围术期 4 条与病理 3 条全部硬阻断 data_gap。
    contradict_periop = _make_proven_cdm_auto_state(
        tables_override={
            "discharge_record": [
                {
                    "document_id": "dis-contra-surg",
                    "document_title": "出院记录",
                    "record_time": "2026-10-08 10:00:00",
                    "discharge_time": "2026-10-08 10:00:00",
                    "discharge_condition": "好转",
                    "discharge_order": "门诊随诊。",
                    "record_content": "诊疗经过：入院后在全麻下行腹腔镜胆囊切除术，手术顺利，术毕安返病房。",
                }
            ]
        }
    )
    pub_cp, calls_cp = await _run_cdm_auto_rules(contradict_periop, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    assert calls_cp == 0
    for rid in ALL_SEVEN_RULES:
        assert pub_cp[rid]["status"] == "data_gap", (rid, pub_cp[rid])

    # (b) 病理两表空且无病理医嘱，但日常病程写明已送病理检查 -> 病理 3 条硬阻断 data_gap。
    contradict_path = _make_proven_cdm_auto_state(
        tables_override={
            "daily_course_record": [
                {
                    "document_id": "dc-contra-path",
                    "record_time": "2026-10-04 09:00:00",
                    "record_content": "昨日内镜下取活检标本已送病理检查，待病理报告回报。",
                }
            ]
        }
    )
    pub_cpath, calls_cpath = await _run_cdm_auto_rules(contradict_path, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    assert calls_cpath == 0
    for rid in PATH_RULES:
        assert pub_cpath[rid]["status"] == "data_gap", (rid, pub_cpath[rid])

    # (c) 跨就诊 visit_id 混入医嘱 -> 7 条全部硬阻断 data_gap。
    cross_visit = _make_proven_cdm_auto_state(
        orders=[
            {
                "institute_id": CDM_IDENTITY[0],
                "patient_id": CDM_IDENTITY[1],
                "visit_id": "OTHER_VISIT_999",
                "order_id": "o-other",
                "order_type": "护理",
                "order_name": "二级护理",
                "order_status": "执行",
            }
        ]
    )
    pub_cv, _ = await _run_cdm_auto_rules(cross_visit, rule_ids=ALL_SEVEN_RULES, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_cv[rid]["status"] == "data_gap", (rid, pub_cv[rid])


# =============================================================================
# R2 永久回归：Codex 独立复审 3 类根因反例 + 阳性/阴性对照（均 0 LLM 调用）
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "discharge_text",
    [
        "入院后在全麻下行腹腔镜胆囊切除术，手术顺利。",
        "既往体健，入院后在全麻下行腹腔镜胆囊切除术，手术顺利。",
        "本次住院已完成腹腔镜胆囊切除术。",
        "既往否认手术史，入院后行腹腔镜胆囊切除术。",
        "既往2018年外院行阑尾切除术，本次住院已完成胆囊切除术。",
        "2026年10月3日行腹腔镜胆囊切除术。",
        "既往行胆囊切除术，术后切口渗液。",
        "否认高血压病史，今日已完成手术治疗。",
        "拟择期行胆囊切除术，后急诊完成腹腔镜胆囊切除术。",
    ],
)
async def test_r2_01_codex_periop_clause_scope_blocks_false_na_even_under_proven_coverage(
    discharge_text: str,
):
    state = _make_proven_cdm_auto_state(
        tables_override={
            "discharge_record": [
                {
                    "document_id": "dis-r2-periop",
                    "document_title": "出院记录",
                    "record_time": "2026-10-08 10:00:00",
                    "discharge_time": "2026-10-08 10:00:00",
                    "discharge_condition": "好转",
                    "discharge_order": "门诊随诊。",
                    "record_content": discharge_text,
                }
            ]
        }
    )
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert published[rid]["status"] == "data_gap", (discharge_text, rid, published[rid])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "safe_discharge_text",
    [
        "既往史：2018年外院行阑尾切除术。本次住院未行手术治疗，予内科保守治疗好转出院。",
        "否认高血压、糖尿病、手术外伤史。入院后未行手术。",
        "患者无手术指征，暂不行手术治疗，予对症支持治疗后好转出院。",
        "拟择期行胆囊切除术，患者拒绝手术，遂内科保守治疗出院。",
        "查体：双侧病理反射未引出，病理征阴性。入院后予抗感染治疗好转出院。",
    ],
)
async def test_r2_01_negative_controls_under_proven_coverage_not_overblocked(
    safe_discharge_text: str,
):
    state = _make_proven_cdm_auto_state(
        tables_override={
            "discharge_record": [
                {
                    "document_id": "dis-r2-safe",
                    "document_title": "出院记录",
                    "record_time": "2026-10-08 10:00:00",
                    "discharge_time": "2026-10-08 10:00:00",
                    "discharge_condition": "好转",
                    "discharge_order": "门诊随诊。",
                    "record_content": safe_discharge_text,
                }
            ]
        }
    )
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert published[rid]["status"] == "not_applicable", (safe_discharge_text, rid, published[rid])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,tables_override",
    [
        (
            "record_content_path",
            {
                "discharge_record": [
                    {
                        "document_id": "dis-p1",
                        "document_title": "出院记录",
                        "record_time": "2026-10-08 10:00:00",
                        "discharge_time": "2026-10-08 10:00:00",
                        "discharge_condition": "好转",
                        "discharge_order": "门诊随诊。",
                        "record_content": "本次已送病理检查，报告待回。",
                    }
                ]
            },
        ),
        (
            "record_content_past_prefix_path",
            {
                "discharge_record": [
                    {
                        "document_id": "dis-p2",
                        "document_title": "出院记录",
                        "record_time": "2026-10-08 10:00:00",
                        "discharge_time": "2026-10-08 10:00:00",
                        "discharge_condition": "好转",
                        "discharge_order": "门诊随诊。",
                        "record_content": "既往无特殊，本次已送病理检查，报告待回。",
                    }
                ]
            },
        ),
        (
            "treatment_course_only_path",
            {
                "discharge_record": [
                    {
                        "document_id": "dis-p3",
                        "document_title": "出院记录",
                        "record_time": "2026-10-08 10:00:00",
                        "discharge_time": "2026-10-08 10:00:00",
                        "discharge_condition": "好转",
                        "discharge_order": "门诊随诊。",
                        "record_content": "本次住院经治疗后好转，嘱门诊随访。",
                        "treatment_course": "本次已送病理检查，报告待回。",
                    }
                ]
            },
        ),
        (
            "endoscopic_histology_pending",
            {
                "discharge_record": [
                    {
                        "document_id": "dis-p4",
                        "document_title": "出院记录",
                        "record_time": "2026-10-08 10:00:00",
                        "discharge_time": "2026-10-08 10:00:00",
                        "discharge_condition": "好转",
                        "discharge_order": "门诊随诊。",
                        "record_content": "本次胃镜下取胃窦组织送组织学检查，病理待回。",
                    }
                ]
            },
        ),
        (
            "positive_assist_exam_ihc",
            {
                "discharge_record": [
                    {
                        "document_id": "dis-p5",
                        "document_title": "出院记录",
                        "record_time": "2026-10-08 10:00:00",
                        "discharge_time": "2026-10-08 10:00:00",
                        "discharge_condition": "好转",
                        "discharge_order": "门诊随诊。",
                        "record_content": "本次住院好转出院。",
                        "positive_assist_exam": "免疫组化结果待回。",
                    }
                ]
            },
        ),
        (
            "discharge_order_path_followup",
            {
                "discharge_record": [
                    {
                        "document_id": "dis-p6",
                        "document_title": "出院记录",
                        "record_time": "2026-10-08 10:00:00",
                        "discharge_time": "2026-10-08 10:00:00",
                        "discharge_condition": "好转",
                        "discharge_order": "1周后门诊查病理结果。",
                        "record_content": "本次住院好转出院。",
                    }
                ]
            },
        ),
        (
            "exam_item_report_biopsy",
            {
                "exam_item_report": [
                    {
                        "document_id": "ex-p7",
                        "document_title": "胃镜报告",
                        "record_time": "2026-10-04 10:00:00",
                        "record_content": "胃镜检查完成。",
                        "exam_findings": "胃窦黏膜糜烂，钳取组织2块送检。",
                    }
                ]
            },
        ),
    ],
)
async def test_r2_02_codex_pathology_columns_and_broad_clues_block_all_3_path_rules(
    label: str,
    tables_override: dict[str, list[dict[str, Any]]],
):
    state = _make_proven_cdm_auto_state(tables_override=tables_override)
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in PATH_RULES:
        assert published[rid]["status"] == "data_gap", (label, rid, published[rid])


@pytest.mark.asyncio
async def test_r2_03_codex_missing_periop_tables_unproven_coverage_and_metadata_block_all_7():
    # (a) 即使其他表已证明覆盖，缺失 anesthesia_record 或 surgery_safecheck_record 均同时阻断围术期 4 条与病理 3 条。
    for missing_tbl in ("anesthesia_record", "surgery_safecheck_record"):
        st = _make_proven_cdm_auto_state(status_overrides={missing_tbl: "table_missing"})
        pub, calls = await _run_cdm_auto_rules(st, llm_client=_FailIfCalledLLM())
        assert calls == 0
        for rid in ALL_SEVEN_RULES:
            assert pub[rid]["status"] == "data_gap", (missing_tbl, rid, pub[rid])

    # (b) publication 非 metadata_available（含 metadata_unavailable / metadata_permission_unconfirmed / incomplete）-> 7 条全留 data_gap。
    for pub_status in (
        "metadata_unavailable",
        "metadata_permission_unconfirmed",
        "metadata_contract_unconfirmed",
        "incomplete",
        "partial",
        "error",
    ):
        st = _make_proven_cdm_auto_state(publication_status=pub_status)
        pub, calls = await _run_cdm_auto_rules(st, llm_client=_FailIfCalledLLM())
        assert calls == 0
        for rid in ALL_SEVEN_RULES:
            assert pub[rid]["status"] == "data_gap", (pub_status, rid, pub[rid])

    # (c) 任意单张围术期表或病理表处于 empty_unconfirmed / coverage=unknown / can_judge=False -> 阻断对应及关联规则。
    st_unconfirmed_anes = _make_proven_cdm_auto_state()
    st_unconfirmed_anes["automatic_material"]["sources"]["anesthesia_record"]["status"] = "empty_unconfirmed"
    pub_ua, _ = await _run_cdm_auto_rules(st_unconfirmed_anes, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_ua[rid]["status"] == "data_gap", (rid, pub_ua[rid])

    # (d) inpat_nondrug_order 自身 coverage=unknown / can_judge=False -> 7 条全留 data_gap（无关医嘱不能冒充未发生证明）。
    st_unknown_orders = _make_proven_cdm_auto_state(coverage_overrides={"inpat_nondrug_order": "unknown"})
    st_unknown_orders["automatic_material"]["sources"]["inpat_nondrug_order"]["can_judge_clinical_absence"] = False
    pub_uo, _ = await _run_cdm_auto_rules(st_unknown_orders, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_uo[rid]["status"] == "data_gap", (rid, pub_uo[rid])

    # (e) 出院记录正文/诊疗经过栏目不可用 -> 7 条保守保留 data_gap。
    st_missing_dis_cols = _make_proven_cdm_auto_state(
        columns_override={"discharge_record": (*KEYS, "document_id", "document_title", "record_time")}
    )
    pub_mc, _ = await _run_cdm_auto_rules(st_missing_dis_cols, llm_client=_FailIfCalledLLM())
    for rid in ALL_SEVEN_RULES:
        assert pub_mc[rid]["status"] == "data_gap", (rid, pub_mc[rid])


# =============================================================================
# R3 永久回归：Codex R2 三条未枚举术式反例 + 泛化未枚举术式 + 精准阴性对照 +
#              primary_material_manifest HELD 版本歧义 + 真实 case_material_capture 冻结链路
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "discharge_text",
    [
        # Codex R2 明确指出的 3 条反例
        "本次住院已行冠状动脉旁路移植术。",
        "本次住院已行人工晶体植入术。",
        "本次已行永久性心脏起搏器植入术。",
        # 未出现在任何既有关键词清单中的多种合成术式（检验结构化识别泛化性）
        "本次住院已行脑室腹腔分流术。",
        "入院后完成白内障超声乳化吸除术。",
        "本次住院行颈动脉内膜剥脱术。",
        "入院后实施主动脉腔内隔绝术。",
        "本次已完成经尿道前列腺电切术。",
        "本次住院已行经导管主动脉瓣置换术。",
        "入院后行人工晶体植入，过程顺利。",
        # 无法可靠区分普通操作与正式手术的未收录“...术” -> 保守保留 data_gap
        "本次住院行腰椎穿刺术。",
        # 既往手术史与本次未枚举术式共存
        "既往2018年外院行阑尾切除术，本次住院已行人工晶体植入术。",
    ],
)
async def test_r3_01_codex_and_unlisted_procedures_block_false_na_under_proven_coverage(
    discharge_text: str,
):
    state = _make_proven_cdm_auto_state(
        tables_override={
            "discharge_record": [
                {
                    "document_id": "dis-r3-surg",
                    "document_title": "出院记录",
                    "record_time": "2026-10-08 10:00:00",
                    "discharge_time": "2026-10-08 10:00:00",
                    "discharge_condition": "好转",
                    "discharge_order": "门诊随诊。",
                    "record_content": discharge_text,
                }
            ]
        }
    )
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert published[rid]["status"] == "data_gap", (discharge_text, rid, published[rid])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "safe_text",
    [
        # 不把所有含“术”“操作”“治疗”的普通表述无条件判为手术
        "本次住院采用微创技术理念指导康复治疗，未行手术，好转出院。",
        "本次住院行内科保守治疗及雾化吸入操作，好转出院。",
        # 明确取消的未枚举术式
        "因患者发热已取消人工晶体植入术，予内科保守治疗好转出院。",
        # 明确独立分句既往未枚举术式 + 本次否定
        "既往2018年外院行冠状动脉旁路移植术。本次住院未行手术治疗，予药物调整后好转出院。",
        # 官方目录确认的非手术床旁操作（气管插管术，无非局麻）
        "入院后行气管插管术，呼吸机辅助通气，未行外科手术。",
    ],
)
async def test_r3_02_non_surgical_prose_cancelled_and_catalog_bedside_ops_not_overblocked(
    safe_text: str,
):
    state = _make_proven_cdm_auto_state(
        tables_override={
            "discharge_record": [
                {
                    "document_id": "dis-r3-safe",
                    "document_title": "出院记录",
                    "record_time": "2026-10-08 10:00:00",
                    "discharge_time": "2026-10-08 10:00:00",
                    "discharge_condition": "好转",
                    "discharge_order": "门诊随诊。",
                    "record_content": safe_text,
                }
            ]
        }
    )
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert published[rid]["status"] == "not_applicable", (safe_text, rid, published[rid])


@pytest.mark.asyncio
async def test_r3_03_primary_material_manifest_held_version_ambiguity_blocks_all_7():
    """场景 6：多份手术文书因版本歧义 HELD 未进入 CDM -> 即使表空且标完整覆盖，7 条全部阻断 data_gap。"""
    state = _make_proven_cdm_auto_state()
    state["primary_material_manifest"] = {
        "contract": "clinical-primary-four-v1",
        "selection_id": "sel-held-01",
        "policy_hash": "a" * 64,
        "materials": [],
        "items": [
            {
                "document_type": "surgery_record",
                "selected_version": None,
                "selection_reason": "HELD",
                "state": "CONTENT_CONFLICT",
                "uncertain_fields": ["body"],
            }
        ],
        "coverage": {
            "surgery_record": {
                "coverage": "OBSERVED_WITH_HELD_UNPUBLISHED",
                "held_unpublished": True,
            }
        },
    }
    published, calls = await _run_cdm_auto_rules(state, llm_client=_FailIfCalledLLM())
    assert calls == 0
    for rid in ALL_SEVEN_RULES:
        assert published[rid]["status"] == "data_gap", (rid, published[rid])


@pytest.mark.asyncio
async def test_r3_04_real_case_material_capture_entry_end_to_end_and_persistence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
):
    """经真实 case_material_capture._capture_transaction 入口跑通：
    1) 真实 CDM 冻结空表（describe_source -> empty_unconfirmed/unknown/False）+ 现有行级发布元数据 -> 7 条如实保留 data_gap；
    2) 真实 CDM 冻结路径下事件级正向排除（04-04-03 局部浸润麻醉豁免、04-05-03 目录非手术操作）真实可达 not_applicable，
       并通过 applicability_receipt 校验与 CanonicalResultStore 落库+重启后管理员/医生双角色读回；
    3) 真实 CDM 冻结路径下完整手术与病理记录进入实质质控（compliant/non_compliant），不被错误降级。
    """
    from datetime import datetime, timezone
    import sqlalchemy as sa
    from sqlalchemy.orm import Session

    from app.database import clinical_connection as clinical
    from app.services import case_material_capture as capture_mod
    from app.services import cdm_publication_evidence as pub_mod
    from app.services import clinical_source_contract as contract_mod
    from app.services.bundles import assembly, current_view
    from app.services.qc_workspace.canonical_result_store import (
        CanonicalResultStore,
        envelope_item_from_rule_result,
    )
    from app.services.qc_workspace.result_role_projection import project_saved_result

    class _FakeTx:
        def __enter__(self) -> "_FakeTx":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

    class _FakeResult:
        def mappings(self) -> "_FakeResult":
            return self

        def all(self) -> list[Any]:
            return []

        def fetchall(self) -> list[Any]:
            return []

        def one_or_none(self) -> Any:
            return None

        def scalar_one(self) -> Any:
            return None

        def scalars(self) -> "_FakeResult":
            return self

    class _FakeConn:
        def __init__(self, engine: Any) -> None:
            self.engine = engine

        def execution_options(self, **kwargs: Any) -> "_FakeConn":
            return self

        def begin(self) -> _FakeTx:
            return _FakeTx()

        def begin_nested(self) -> _FakeTx:
            return _FakeTx()

        def exec_driver_sql(self, sql: str) -> None:
            return None

        def execute(self, stmt: Any, params: Any = None) -> _FakeResult:
            return _FakeResult()

        def __enter__(self) -> "_FakeConn":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

    class _FakeEngine:
        def connect(self) -> _FakeConn:
            return _FakeConn(self)

    class _FakeInspector:
        def __init__(self, col_map: dict[str, tuple[str, ...]]) -> None:
            self._col_map = col_map

        def has_table(self, table: str, schema: str | None = None) -> bool:
            return bool(self._col_map.get(table))

        def get_columns(self, table: str, schema: str | None = None) -> list[dict[str, str]]:
            return [{"name": c} for c in self._col_map.get(table, ())]

    def _capture_real_cdm_state(
        row_overrides: Mapping[str, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        id_map = dict(zip(KEYS, CDM_IDENTITY))
        col_map = {t: _default_columns(t) for t in _DEFAULT_CDM_TABLES}
        row_map: dict[str, list[dict[str, Any]]] = {t: [] for t in _DEFAULT_CDM_TABLES}
        row_map["inpat_nondrug_order"] = [
            {
                **id_map,
                "order_id": "ord-1",
                "order_type": "护理",
                "order_name": "二级护理",
                "order_status": "执行",
                "prescribed_datetime": "2026-10-02 10:00:00",
            }
        ]
        row_map["admission_record"] = [
            {
                **id_map,
                "document_id": "adm-1",
                "document_title": "入院记录",
                "record_time": "2026-10-02 09:00:00",
                "record_content": "主诉：咳嗽3天。现病史：予以抗感染治疗。",
            }
        ]
        row_map["first_course_record"] = [
            {
                **id_map,
                "document_id": "fc-1",
                "document_title": "首次病程记录",
                "record_time": "2026-10-02 11:00:00",
                "record_content": "病例特点：社区获得性肺炎，拟内科保守治疗。",
            }
        ]
        row_map["discharge_record"] = [
            {
                **id_map,
                "document_id": "dis-1",
                "document_title": "出院记录",
                "record_time": "2026-10-08 10:00:00",
                "discharge_time": "2026-10-08 10:00:00",
                "discharge_condition": "好转",
                "discharge_order": "门诊随诊。",
                "record_content": "诊疗经过：内科抗感染治疗后好转出院。",
            }
        ]
        row_map["inpat_registration"] = [
            {
                **id_map,
                "admission_datetime": "2026-10-02 08:00:00",
                "discharge_datetime": "2026-10-08 10:00:00",
            }
        ]
        for tbl, rows in row_overrides.items():
            row_map[tbl] = [{**id_map, **r} for r in rows]

        fake_engine = _FakeEngine()
        monkeypatch.setattr(clinical, "configured", lambda: True)
        monkeypatch.setattr(material, "source_binding", lambda identity: "cdm-auto-v1:real-capture-test")
        monkeypatch.setattr(capture_mod, "inspect", lambda conn: _FakeInspector(col_map))
        monkeypatch.setattr(
            contract_mod,
            "inspect_source",
            lambda conn, check_rows=False, primary_documents_only=True: {
                "ok": True,
                "read_only": True,
                "account_read_only": True,
                "schema": "cdm",
                "dependencies": [
                    {"table": t, "required": True, "status": "structure_ready", "missing_columns": []}
                    for t in col_map
                ],
            },
        )
        monkeypatch.setattr(
            assembly,
            "select_capture_records",
            lambda *, schema, table, institute_id, patient_id, visit_id, limit=10001: list(row_map.get(table, ())),
        )
        # 模拟真实 sync_delivery 仅对非空表返回行级回执、跳过 0 行表（与 cdm_publication_evidence.py:119 完全一致）
        monkeypatch.setattr(
            pub_mod,
            "read_publication",
            lambda conn, tables: {
                "status": "metadata_available",
                "target_epoch": "epoch-1",
                "rows": {
                    t: [{"status": "receipt_verified", "coverage": "unknown"} for _ in rs]
                    for t, rs in tables.items()
                    if rs
                },
            },
        )
        monkeypatch.setattr(current_view, "assemble_current_documents", lambda **kw: [])
        monkeypatch.setattr(
            "app.services.sichuan_qc_service.SichuanQCService._resolve_primary_diagnosis_context",
            staticmethod(lambda **kw: None),
        )
        from app.services import daily_material_projection as daily_proj
        from app.services import primary_material_projection as primary_proj

        monkeypatch.setattr(primary_proj, "enabled", lambda: False)
        monkeypatch.setattr(daily_proj, "enabled", lambda: False)

        captured = capture_mod._capture_transaction(
            (fake_engine, "cdm", False), CDM_IDENTITY, None
        )
        assert captured["automatic_material"]["protocol"] == auto_scope.PROTOCOL
        return captured

    # (1) 真实冻结链路：空围术期/病理表（即使已有行级 sync_delivery 元数据）仍为 empty_unconfirmed/unknown/False -> 7 条保留 data_gap。
    empty_captured = _capture_real_cdm_state({})
    assert empty_captured["automatic_material"]["sources"]["surgery_record"]["status"] == "empty_unconfirmed"
    assert empty_captured["automatic_material"]["sources"]["surgery_record"]["coverage"] == "unknown"
    assert empty_captured["automatic_material"]["sources"]["surgery_record"]["can_judge_clinical_absence"] is False
    pub_empty, calls_e = await _run_cdm_auto_rules(empty_captured, llm_client=_FailIfCalledLLM())
    assert calls_e == 0
    for rid in ALL_SEVEN_RULES:
        assert pub_empty[rid]["status"] == "data_gap", (rid, pub_empty[rid])

    # (2) 真实冻结链路：事件级正向豁免（04-04-03 局麻豁免）真实可达 not_applicable + 落库与双角色读回；
    #     同时当 surgery_record 有行而 postsurg_firstcourse_record 仍为 empty_unconfirmed 时，04-05-03 保守保持 data_gap。
    local_anes_captured = _capture_real_cdm_state(
        {
            "surgery_record": [
                {
                    "document_id": "surg-real-local",
                    "surgery_name": "体表肿物切除术",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 09:30:00+08:00",
                    "record_time": "2026-10-03 10:00:00+08:00",
                    "anesthesia_method": "局部浸润麻醉",
                    "record_content": "局部浸润麻醉下行体表肿物切除术，过程顺利。",
                }
            ]
        }
    )
    assert local_anes_captured["automatic_material"]["sources"]["anesthesia_record"]["status"] == "empty_unconfirmed"
    pub_local, calls_l = await _run_cdm_auto_rules(
        local_anes_captured,
        rule_ids=("LX0609-04-04-03", "LX0609-04-05-03"),
        llm_client=_FailIfCalledLLM(),
    )
    assert calls_l == 0
    assert pub_local["LX0609-04-04-03"]["status"] == "not_applicable"
    assert pub_local["LX0609-04-04-03"]["reason_code"] == "eligibility_not_met"
    assert pub_local["LX0609-04-04-03"]["applicability_receipt"]["affirmative_applicability"] is True
    assert pub_local["LX0609-04-05-03"]["status"] == "data_gap"

    # 真实 CanonicalResultStore SQLite 落库、重启引擎并验证管理员/医生双角色读回。
    import app.services.custom_qc_workspace_service as workspace_module

    db_file = tmp_path / "r3_real_capture_store.db"
    sq_engine = sa.create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    table = workspace_module._record_result_envelopes_table().to_metadata(
        sa.MetaData(), schema=None
    )
    table.metadata.create_all(sq_engine)
    store = CanonicalResultStore(table)
    case_coords = {
        "record_id": CDM_IDENTITY[2],
        "institute_id": CDM_IDENTITY[0],
        "patient_id": CDM_IDENTITY[1],
        "visit_id": CDM_IDENTITY[2],
    }
    items_to_save = [
        {**case_coords, "rule_id": "LX0609-04-04-03", **pub_local["LX0609-04-04-03"]},
        {**case_coords, "rule_id": "LX0609-04-05-03", **pub_local["LX0609-04-05-03"]},
    ]
    job_row = {
        "id": "r3-e2e-job",
        "parent_job_id": "r3-e2e-job",
        "created_by": "r3_e2e_test",
        "filters_json": json.dumps(
            {
                "rule_set_key": "luxian_0609_qc_v1",
                "rule_set_version": "2026-06-09",
                "rule_ids": ["LX0609-04-04-03", "LX0609-04-05-03"],
                "scoped_customer_rule_ids": ["LX0609-04-04-03", "LX0609-04-05-03"],
                "record_refs": [
                    {
                        "institute_id": CDM_IDENTITY[0],
                        "patient_id": CDM_IDENTITY[1],
                        "visit_id": CDM_IDENTITY[2],
                    }
                ],
            },
            ensure_ascii=False,
        ),
    }
    with Session(sq_engine) as sess:
        store.replace_for_job(
            sess,
            job_row=job_row,
            items=items_to_save,
            now=datetime.now(timezone.utc),
            projector=lambda x: envelope_item_from_rule_result(x, hmac_key="r3-test-key"),
            projection_key="r3-test-key",
        )
        sess.commit()
    sq_engine.dispose()

    sq_engine2 = sa.create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    table2 = workspace_module._record_result_envelopes_table().to_metadata(
        sa.MetaData(), schema=None
    )
    store2 = CanonicalResultStore(table2)
    with Session(sq_engine2) as sess2:
        loaded = store2.load_selected(
            sess2,
            root_job_id="r3-e2e-job",
            job_id="r3-e2e-job",
            institute_id=CDM_IDENTITY[0],
            patient_id=CDM_IDENTITY[1],
            visit_id=CDM_IDENTITY[2],
            rule_set_key="luxian_0609_qc_v1",
            rule_set_version="2026-06-09",
        )
        admin_proj = project_saved_result({"items": loaded["items"]}, restricted=False, single_record=True)
        doctor_proj = project_saved_result({"items": loaded["items"]}, restricted=True, single_record=True)
        admin_by = {x["rule_id"]: x for x in admin_proj["items"]}
        assert admin_by["LX0609-04-04-03"]["status"] == "not_applicable"
        assert admin_by["LX0609-04-04-03"]["reason_code"] == "eligibility_not_met"
        assert admin_by["LX0609-04-05-03"]["status"] == "data_gap"
        assert len(doctor_proj["items"]) == 0
    sq_engine2.dispose()

    # (3) 真实冻结链路：完整手术记录与病理报告正常进入实质质控（compliant），不被错误降级。
    substantive_captured = _capture_real_cdm_state(
        {
            "surgery_record": [
                {
                    "document_id": "surg-real-full",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 10:30:00+08:00",
                    "record_time": "2026-10-03 14:00:00+08:00",
                    "anesthesia_method": "全身麻醉",
                    "record_content": "全身麻醉下行腹腔镜胆囊切除术，手术顺利。",
                }
            ],
            "anesthesia_record": [
                {
                    "document_id": "anes-real-full",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-10-03 09:00:00+08:00",
                    "surgery_end_time": "2026-10-03 10:30:00+08:00",
                    "record_time": "2026-10-03 11:00:00+08:00",
                    "record_content": "全身麻醉记录单，麻醉满意，术中生命体征平稳。",
                }
            ],
            "pathology_exam_master": [
                {
                    "pathology_id": "P-REAL-1",
                    "document_id": "pm-real-1",
                    "record_content": "已完成胆囊标本病理检查",
                }
            ],
            "pathology_exam_report": [
                {
                    "pathology_id": "P-REAL-1",
                    "document_id": "pr-real-1",
                    "report_status": "已审核",
                    "report_datetime": "2026-10-05 16:00:00+08:00",
                    "review_datetime": "2026-10-05 16:30:00+08:00",
                    "reviewer": "王病理",
                    "diagnosis": "慢性胆囊炎",
                    "record_content": "病理诊断：慢性胆囊炎。",
                }
            ],
        }
    )
    pub_sub, _ = await _run_cdm_auto_rules(
        substantive_captured,
        rule_ids=("LX0609-04-04-03", "LX0609-06-02-01"),
        llm_client=_FailIfCalledLLM(),
    )
    assert pub_sub["LX0609-04-04-03"]["status"] == "compliant"
    assert pub_sub["LX0609-06-02-01"]["status"] == "compliant"


# =============================================================================
# 场景 23: PDF 取材模式（pdf-material-v1）原有行为完全保持不变
# =============================================================================


@pytest.mark.asyncio
async def test_s23_pdf_material_v1_original_behavior_strictly_preserved(monkeypatch: pytest.MonkeyPatch):
    from app.services import validation_material_source as vms
    from test_luxian_0609_perioperative_family_remediation import (
        _make_submitted_state,
        _run_all_four_rules,
    )

    monkeypatch.setattr(vms, "_captured_validation_material", lambda *args: True)
    pdf_state = _make_submitted_state(
        orders=[
            {"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "新开"},
            {"order_id": "o2", "order_type": "护理", "order_name": "二级护理", "order_status": "执行"},
        ]
    )
    results, calls = await _run_all_four_rules(pdf_state, llm_client=_FailIfCalledLLM(), monkeypatch=monkeypatch)
    assert calls == 0
    for rid in PERIOP_RULES:
        assert results[rid][0] == "not_applicable", (rid, results[rid])

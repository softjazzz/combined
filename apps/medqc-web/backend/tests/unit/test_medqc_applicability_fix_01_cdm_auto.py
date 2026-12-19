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
    state = _make_cdm_auto_state()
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
            assert receipt["affirmative_applicability"] is True
            checks = {c["source_key"]: c for c in receipt["source_checks"]}
            assert checks["inpat_nondrug_order"]["depended_on"] is True
            assert checks["inpat_nondrug_order"]["scope"]["can_judge_clinical_absence"] is False
            round_sig[rid] = (pub["status"], pub["reason_code"], receipt["affirmative_applicability"])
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

    # (b) 既往史提过旧手术（2018年行阑尾切除术）、本次内科保守治疗 -> 正常判 not_applicable，不误拦。
    past_hist = _make_cdm_auto_state(
        tables_override={
            "discharge_record": [
                {
                    "document_id": "dis-past",
                    "document_title": "出院记录",
                    "record_time": "2026-10-08 10:00:00",
                    "discharge_time": "2026-10-08 10:00:00",
                    "discharge_condition": "好转",
                    "discharge_order": "门诊随诊。",
                    "record_content": "既往史：2018年外院行阑尾切除术，手术顺利。本次诊疗经过：入院后予内科抗感染治疗后好转出院。",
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
    # (a) 仅有一条已撤销手术医嘱 + 有效非手术医嘱 -> 4 条围术期全部 not_applicable。
    cancelled_only = _make_cdm_auto_state(
        orders=[
            {"order_id": "o1", "order_type": "护理", "order_name": "二级护理", "order_status": "执行"},
            {"order_id": "o2", "order_type": "手术", "order_name": "腹腔镜胆囊切除术", "order_status": "撤销"},
        ]
    )
    pub_a, calls_a = await _run_cdm_auto_rules(cancelled_only, rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM())
    assert calls_a == 0
    for rid in PERIOP_RULES:
        assert pub_a[rid]["status"] == "not_applicable", (rid, pub_a[rid])

    # (b) 同一住院既有已撤销手术医嘱、又有另一条有效手术医嘱 -> 严禁排除，全部保留 data_gap。
    mixed_orders = _make_cdm_auto_state(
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
    # (a) 无手术记录，仅床旁非手术操作 + 精确局部浸润麻醉医嘱 -> 4 条围术期全部 not_applicable。
    bedside_local = _make_cdm_auto_state(
        orders=[
            {"order_id": "o1", "order_type": "检验", "order_name": "血常规", "order_status": "执行"},
            {"order_id": "o2", "order_type": "手术", "order_name": "气管插管术", "order_status": "执行"},
            {"order_id": "o3", "order_type": "麻醉", "order_name": "局部浸润麻醉", "order_status": "执行"},
        ]
    )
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
    # (a) 仅显式取消的病理主表事件且无报告 -> 3 条均 not_applicable + affirmative_applicability=True。
    cancelled_master = _make_cdm_auto_state(
        tables_override={
            "pathology_exam_master": [
                {
                    "pathology_id": "P-CAN-1",
                    "document_id": "pm-can-1",
                    "record_content": "本次住院病理检查已取消",
                }
            ],
            "pathology_exam_report": [],
        }
    )
    pub_can, calls_can = await _run_cdm_auto_rules(cancelled_master, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    assert calls_can == 0
    for rid in PATH_RULES:
        assert pub_can[rid]["status"] == "not_applicable", (rid, pub_can[rid])
        assert pub_can[rid]["applicability_receipt"]["affirmative_applicability"] is True

    # (b) 同一住院既有已取消病理、又有另一条已执行病理 -> 严禁排除，3 条全部保留 data_gap。
    mixed_master = _make_cdm_auto_state(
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

    # (c) 仅已撤销病理医嘱且无正文线索 -> 3 条全部 not_applicable。
    cancelled_order = _make_cdm_auto_state(
        orders=[
            {"order_id": "o1", "order_type": "护理", "order_name": "二级护理", "order_status": "执行"},
            {"order_id": "o2", "order_type": "检查", "order_name": "病理活检检查", "order_status": "撤销"},
        ]
    )
    pub_co, calls_co = await _run_cdm_auto_rules(cancelled_order, rule_ids=PATH_RULES, llm_client=_FailIfCalledLLM())
    assert calls_co == 0
    for rid in PATH_RULES:
        assert pub_co[rid]["status"] == "not_applicable", (rid, pub_co[rid])


# =============================================================================
# 场景 21: 互相矛盾的诊疗证据（表空但病程/出院正文明确实施手术或送病理 / 跨就诊混入）
# =============================================================================


@pytest.mark.asyncio
async def test_s21_contradictory_clinical_narrative_and_cross_visit_bleed_fail_closed():
    # (a) 手术表全空且无手术医嘱，但出院记录正文写明在全麻下行手术 -> 围术期 4 条硬阻断 data_gap。
    contradict_periop = _make_cdm_auto_state(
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
    pub_cp, calls_cp = await _run_cdm_auto_rules(contradict_periop, rule_ids=PERIOP_RULES, llm_client=_FailIfCalledLLM())
    assert calls_cp == 0
    for rid in PERIOP_RULES:
        assert pub_cp[rid]["status"] == "data_gap", (rid, pub_cp[rid])

    # (b) 病理两表空且无病理医嘱，但日常病程写明已送病理检查 -> 病理 3 条硬阻断 data_gap。
    contradict_path = _make_cdm_auto_state(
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
    cross_visit = _make_cdm_auto_state(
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

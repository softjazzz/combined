"""运行病历质控 55 条规则适配、精确时点/未来隔离、luxian_0609 运行态修补与五条件缓存单测。"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.core.settings import get_settings
from app.services.case_identity import CaseRef
from app.services.luxian_0609.customer_renderer import ensure_seven_state_fields
from app.services.luxian_0609.evaluation_horizon import (
    build_record_evaluation_horizon_snapshot,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609_rule_master import load_luxian_0609_rule_master
from app.services.running_qc import (
    DOCUMENTS,
    RunningCaseSnapshot,
    build_rule_cache_key,
    build_running_case_snapshot,
    compute_running_maturity_signature,
    evaluate_running_case,
)
from app.services.running_qc_cache import (
    InMemoryRunningQcCache,
    RunningQcCacheKey,
    SQLAlchemyRunningQcCache,
    SQLiteRunningQcCache,
    is_cacheable_running_result,
)
from app.services.running_qc_rules import (
    RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS,
    RUNNING_ALL_FORMAL_55_RULE_IDS,
    RUNNING_BLOCKED_RULE_IDS,
    RUNNING_EXECUTABLE_RULE_IDS,
    RUNNING_GROUP_A_RULE_IDS,
    RUNNING_GROUP_B_RULE_IDS,
    RUNNING_GROUP_C_RULE_IDS,
    RUNNING_GROUP_D_RULE_IDS,
    RUNNING_GROUP_E_RULE_IDS,
    RUNNING_PHASE1_ADAPTED_RULE_IDS,
    RUNNING_TERMINAL_ONLY_RULE_IDS,
    build_running_rules_matrix,
    filter_running_executable_rule_ids,
    load_running_qc_rule_adaptations,
    partition_running_rule_ids,
)

REF = CaseRef("SYN_HOSP_01", "SYN_PAT_01", "SYN_VIS_01")


class OfflineLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        raise AssertionError("unexpected LLM call in deterministic test")


# ==================== 1. 55 条规则运行态权威清单与过滤 ====================


def test_running_qc_55_rules_matrix_integrity_and_master_unchanged() -> None:
    master = load_luxian_0609_rule_master()
    default_active = {
        e.rule_id
        for e in master
        if e.implementation_status == "active"
        and e.phase_status == "phase_1_target"
        and e.release_scope == "default"
    }
    assert len(default_active) == 55

    adaptations = load_running_qc_rule_adaptations()
    assert len(adaptations) == 55
    assert {a.rule_id for a in adaptations} == default_active
    assert len(RUNNING_GROUP_A_RULE_IDS) == 3
    assert len(RUNNING_GROUP_B_RULE_IDS) == 4
    assert len(RUNNING_GROUP_C_RULE_IDS) == 17
    assert len(RUNNING_PHASE1_ADAPTED_RULE_IDS) == 24
    assert len(RUNNING_GROUP_D_RULE_IDS) == 25
    assert len(RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS) == 16
    assert len(RUNNING_BLOCKED_RULE_IDS) == 9
    assert len(RUNNING_GROUP_E_RULE_IDS) == 6
    assert RUNNING_TERMINAL_ONLY_RULE_IDS == (
        "LX0609-08-01-01",
        "LX0609-08-01-02",
        "LX0609-08-01-04",
        "LX0609-08-01-05",
        "LX0609-08-02-01",
        "LX0609-08-02-02",
    )

    # 校验矩阵输出供 /api/v1/qc/running/rules-matrix 直接序列化
    matrix = build_running_rules_matrix()
    assert matrix["group_counts"] == {"A": 3, "B": 4, "C": 17, "D": 25, "E": 6}
    assert matrix["status_counts"] == {
        "adapted": 24,
        "adapted_with_contract": 16,
        "blocked": 9,
        "terminal_only": 6,
    }
    assert matrix["catalog_summary"]["formal_active_rules"] == 55
    assert matrix["catalog_summary"]["running_executable_total"] == 40
    assert len(matrix["rules"]) == 55
    for row in matrix["rules"]:
        assert row["required_source_keys"]
        assert row["minimal_data_fields"]
        if row["status"] == "blocked":
            assert row["blocker_reason"]
            assert row["running_executable"] is False
            assert row["in_running_score_denominator"] is False
        elif row["status"] == "terminal_only":
            assert row["running_executable"] is False
            assert row["in_running_score_denominator"] is False
        else:
            assert row["running_executable"] is True
            assert row["in_running_score_denominator"] is True


def test_filter_running_executable_excludes_terminal_paused_and_blocked() -> None:
    master = load_luxian_0609_rule_master()
    all_master_ids = [e.rule_id for e in master]
    paused_ids = {e.rule_id for e in master if e.phase_status != "phase_1_target"}

    filtered = filter_running_executable_rule_ids(all_master_ids)
    assert set(filtered) == set(RUNNING_EXECUTABLE_RULE_IDS)
    assert not set(filtered).intersection(RUNNING_TERMINAL_ONLY_RULE_IDS)
    assert not set(filtered).intersection(paused_ids)
    assert not set(filtered).intersection(RUNNING_BLOCKED_RULE_IDS)

    part = partition_running_rule_ids(all_master_ids, include_contract_rules=False)
    assert set(part["executable"]) == set(RUNNING_PHASE1_ADAPTED_RULE_IDS)
    assert len(part["executable"]) == 24
    assert set(part["excluded_terminal_only"]) == set(RUNNING_TERMINAL_ONLY_RULE_IDS)
    assert set(part["excluded_blocked"]) == set(RUNNING_BLOCKED_RULE_IDS)
    assert set(part["excluded_contract"]) == set(RUNNING_ADAPTED_WITH_CONTRACT_RULE_IDS)
    assert paused_ids.issubset(set(part["excluded_paused"]))


# ==================== 2. 精确时点、未来信息隔离与四态区分 ====================


@pytest.mark.asyncio
async def test_running_b_group_exact_cutoff_s06_s04_s02_and_overdue_not_masked() -> None:
    settings = get_settings()
    admission = "2026-04-10T08:00:00+08:00"

    # (1) 未到期（15:59:59 < 16:00:00）：01-02-01 (8h) 与 02-01-02 (72h) 均归为 S06，即使覆盖仅到 14:00 也不误判 S04/S02
    case_before = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T15:59:59+08:00",
        admission=admission,
        documents={
            # 注入未来 17:00 后补首程与未来出院记录，验证严格未来隔离！
            "first_course_record": [
                {
                    "document_id": "fc_future",
                    "record_time": "2026-04-10 17:00:00",
                    "case_characteristic": "未来后补首程正文内容，不应进入15:59评价。",
                }
            ],
            "discharge_record": [
                {
                    "document_id": "dis_future",
                    "discharge_time": "2026-04-15 10:00:00",
                    "record_content": "未来出院记录，禁止泄露。",
                }
            ],
        },
        complete_sources=(),
        coverage_through_by_source={
            src: "2026-04-10T14:00:00+08:00" for src in DOCUMENTS
        },
    )
    res_before = await evaluate_running_case(
        case_before,
        rule_ids=["LX0609-01-02-01", "LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    by_id = {r["rule_id"]: r for r in res_before["results"]}
    for rid in ("LX0609-01-02-01", "LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"):
        assert by_id[rid]["business_status_code"] == "S06", f"{rid} expected S06, got {by_id[rid]}"
        assert by_id[rid]["reason_code"] == "evaluation_window_not_mature"

    # (2) 恰好到达 8h 期限（16:00:00）但来源覆盖仅到 14:00:00 -> 01-02-01 必须为 S04（不能判缺件 S02！）
    case_partial_cov = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T16:00:00+08:00",
        admission=admission,
        documents={},
        complete_sources=DOCUMENTS,
        coverage_through_by_source={"first_course_record": "2026-04-10T14:00:00+08:00"},
    )
    res_partial = await evaluate_running_case(
        case_partial_cov,
        rule_ids=["LX0609-01-02-01"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_partial["results"][0]["business_status_code"] == "S04"

    # (3) 到达 8h 期限且覆盖完整至 16:00:00，仍无首程 -> 真实缺件 S02
    case_complete_missing = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T16:00:00+08:00",
        admission=admission,
        documents={},
        complete_sources=DOCUMENTS,
    )
    res_missing = await evaluate_running_case(
        case_complete_missing,
        rule_ids=["LX0609-01-02-01"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_missing["results"][0]["business_status_code"] == "S02"

    # (4) 17:00 补写首程（已超 8h 时限），即使其他无关来源（如 daily_course_record）未完整覆盖，
    # 明确超时证据不得被掩盖，仍须准确判定 S02（threshold_exceeded）！
    case_late_doc = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T18:00:00+08:00",
        admission=admission,
        documents={
            "first_course_record": [
                {
                    "document_id": "fc_late_1",
                    "record_time": "2026-04-10 17:00:00",
                    "case_characteristic": "患者因反复咳嗽咳痰加重三天伴发热入院进一步治疗。",
                }
            ]
        },
        complete_sources=("first_course_record",),
        coverage_through_by_source={
            "admission_record": "2026-04-10T14:00:00+08:00",
            "daily_course_record": "2026-04-10T14:00:00+08:00",
            "senior_course_record": "2026-04-10T14:00:00+08:00",
        },
    )
    res_late = await evaluate_running_case(
        case_late_doc,
        rule_ids=["LX0609-01-02-01"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_late["results"][0]["business_status_code"] == "S02"
    assert res_late["results"][0]["reason_code"] == "threshold_exceeded"


# ==================== 3. luxian_0609 运行态最小精准修补验证 ====================


@pytest.mark.asyncio
async def test_running_patch_04_05_01_staged_days_no_2359_degradation() -> None:
    """04-05-01 在 running 场景按精确 horizon_datetime 分段判断第 1/2/3 天，不退化为 23:59。"""

    settings = get_settings()
    admission = "2026-04-09T08:00:00+08:00"
    surgery_doc = {
        "document_id": "srg_1",
        "surgery_name": "腹腔镜胆囊切除术",
        "surgeon": "李明",
        "surgery_begin_time": "2026-04-10 08:30:00+08:00",
        "surgery_end_time": "2026-04-10 10:00:00+08:00",
        "anesthesia_method": "全身麻醉",
        "record_content": "全麻下行腹腔镜胆囊切除术，术程顺利。",
    }
    preop_round = {
        "document_id": "dc_preop",
        "document_title": "术前李明医师查房记录",
        "author_name": "李明",
        "record_time": "2026-04-09 16:00:00",
        "record_content": "术者李明术前查看患者，核对手术指征及术前准备完善。",
    }
    postop_24h_round = {
        "document_id": "dc_postop_d0",
        "document_title": "术后李明医师查房记录",
        "author_name": "李明",
        "record_time": "2026-04-10 18:00:00",
        "record_content": "术者李明术后查看患者，生命体征平稳，切口无渗血。",
    }
    all_postop_sources = (
        *DOCUMENTS,
        "surgery_record",
        "postsurg_firstcourse_record",
    )

    # (a) 术后第 1 天下午 16:00（2026-04-11 16:00）：D1 尚未结束，绝不退化为 23:59 误判缺 D1 病程！
    case_d1_midday = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-11T16:00:00+08:00",
        admission=admission,
        documents={
            "surgery_record": [surgery_doc],
            "daily_course_record": [preop_round, postop_24h_round],
        },
        complete_sources=all_postop_sources,
    )
    res_d1_midday = await evaluate_running_case(
        case_d1_midday,
        rule_ids=["LX0609-04-05-01"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_d1_midday["results"][0]["business_status_code"] == "S06"

    # (b) 术后第 2 天零点（2026-04-12 00:00:00）：D1（2026-04-11）已届满且无 D1 病程 -> 立即判 S02！
    case_d1_missing = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-12T00:00:00+08:00",
        admission=admission,
        documents={
            "surgery_record": [surgery_doc],
            "daily_course_record": [preop_round, postop_24h_round],
        },
        complete_sources=all_postop_sources,
    )
    res_d1_missing = await evaluate_running_case(
        case_d1_missing,
        rule_ids=["LX0609-04-05-01"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_d1_missing["results"][0]["business_status_code"] == "S02"

    # (c) 2026-04-12 00:00:00 且 D1 有病程，但 D2/D3 尚未届满 -> S06（不提前判全部 3 天合规）
    d1_course = {
        "document_id": "dc_d1",
        "record_time": "2026-04-11 09:00:00",
        "record_content": "术后第1天查房，患者一般情况良好，腹部软，无压痛反跳痛。",
    }
    case_d1_ok = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-12T00:00:00+08:00",
        admission=admission,
        documents={
            "surgery_record": [surgery_doc],
            "daily_course_record": [preop_round, postop_24h_round, d1_course],
        },
        complete_sources=all_postop_sources,
    )
    res_d1_ok = await evaluate_running_case(
        case_d1_ok,
        rule_ids=["LX0609-04-05-01"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_d1_ok["results"][0]["business_status_code"] == "S06"

    # (d) 2026-04-14 00:00:00 且 D1/D2/D3 全部有病程 -> S01 合规
    d2_course = {
        "document_id": "dc_d2",
        "record_time": "2026-04-12 09:00:00",
        "record_content": "术后第2天查房，患者已排气，进少量流质饮食，切口干燥。",
    }
    d3_course = {
        "document_id": "dc_d3",
        "record_time": "2026-04-13 09:00:00",
        "record_content": "术后第3天查房，恢复良好，继续抗感染对症支持治疗。",
    }
    case_all_ok = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-14T00:00:00+08:00",
        admission=admission,
        documents={
            "surgery_record": [surgery_doc],
            "daily_course_record": [preop_round, postop_24h_round, d1_course, d2_course, d3_course],
        },
        complete_sources=all_postop_sources,
    )
    res_all_ok = await evaluate_running_case(
        case_all_ok,
        rule_ids=["LX0609-04-05-01"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_all_ok["results"][0]["business_status_code"] == "S01"


@pytest.mark.asyncio
async def test_running_patch_04_04_03_and_04_05_03_just_finished_surgery_grace() -> None:
    """04-04-03 与 04-05-03 在 running 场景透出 horizon，避免刚结束手术未归档误报 S02。"""

    settings = get_settings()
    admission = "2026-04-09T08:00:00+08:00"
    surgery_doc = {
        "document_id": "srg_recent",
        "surgery_name": "腹腔镜阑尾切除术",
        "surgeon": "王强",
        "surgery_begin_time": "2026-04-10 13:00:00+08:00",
        "surgery_end_time": "2026-04-10 14:30:00+08:00",
        "anesthesia_method": "全身麻醉",
        "record_content": "全麻下行腹腔镜阑尾切除术，术中顺利。",
    }
    complete_set = (
        *DOCUMENTS,
        "surgery_record",
        "anesthesia_record",
        "postsurg_firstcourse_record",
        "consent_form",
        "surgery_inform_consent",
        "surgery_safecheck_record",
    )

    # 手术刚结束 1.5 小时（16:00）：尚在归档缓冲窗内 -> S06，不误报 S02
    case_just_finished = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T16:00:00+08:00",
        admission=admission,
        documents={"surgery_record": [surgery_doc]},
        complete_sources=complete_set,
    )
    res_recent = await evaluate_running_case(
        case_just_finished,
        rule_ids=["LX0609-04-04-03", "LX0609-04-05-03"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    by_id = {r["rule_id"]: r for r in res_recent["results"]}
    assert by_id["LX0609-04-04-03"]["business_status_code"] == "S06"
    assert by_id["LX0609-04-05-03"]["business_status_code"] == "S06"

    # 手术结束已满 26 小时（次日 16:30）仍无麻醉单/术后首程且覆盖完整 -> 真实缺件 S02
    case_overdue = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-11T16:30:00+08:00",
        admission=admission,
        documents={"surgery_record": [surgery_doc]},
        complete_sources=complete_set,
    )
    res_overdue = await evaluate_running_case(
        case_overdue,
        rule_ids=["LX0609-04-04-03", "LX0609-04-05-03"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    by_id_overdue = {r["rule_id"]: r for r in res_overdue["results"]}
    assert by_id_overdue["LX0609-04-04-03"]["business_status_code"] == "S02"
    assert by_id_overdue["LX0609-04-05-03"]["business_status_code"] == "S02"


@pytest.mark.asyncio
async def test_running_patch_02_01_04_truncates_severity_interval_by_horizon_datetime() -> None:
    """02-01-04 在 running 场景严格按 horizon_datetime 截断病重医嘱生效区间。"""

    settings = get_settings()
    admission = "2026-04-09T08:00:00+08:00"
    sources = (*DOCUMENTS, "inpat_nondrug_order", "inpat_nondrug_order.severity_order")

    # 病重医嘱于 10 日 18:00 开立，10 日 16:00 截断时该医嘱尚未发生 -> 不得提前触发违规！
    case_before_order = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T16:00:00+08:00",
        admission=admission,
        documents={
            "inpat_nondrug_order": [
                {
                    "order_id": "ord_sev_future",
                    "order_type": "护理",
                    "order_name": "告病重",
                    "order_status": "执行中",
                    "prescribed_datetime": "2026-04-10 18:00:00",
                    "planned_start_datetime": "2026-04-10 18:00:00",
                }
            ]
        },
        complete_sources=sources,
    )
    res_before_order = await evaluate_running_case(
        case_before_order,
        rule_ids=["LX0609-02-01-04"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_before_order["results"][0]["business_status_code"] == "S03"

    # 病重医嘱于 10 日 10:00 开立，11 日 16:00 截断（仅 30h < 2天），尚无病程 -> S06 未到期
    case_immature = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-11T16:00:00+08:00",
        admission=admission,
        documents={
            "inpat_nondrug_order": [
                {
                    "order_id": "ord_sev_1",
                    "order_type": "护理",
                    "order_name": "告病重",
                    "order_status": "执行中",
                    "prescribed_datetime": "2026-04-10 10:00:00",
                    "planned_start_datetime": "2026-04-10 10:00:00",
                }
            ]
        },
        complete_sources=sources,
    )
    res_immature = await evaluate_running_case(
        case_immature,
        rule_ids=["LX0609-02-01-04"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_immature["results"][0]["business_status_code"] == "S06"

    # 病重医嘱于 10 日 10:00 开立（15 日才停止，未来停止时间须被剥离），至 13 日 12:00 仍无任何查房 -> S02 超期
    case_exceeded = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-13T12:00:00+08:00",
        admission=admission,
        documents={
            "inpat_nondrug_order": [
                {
                    "order_id": "ord_sev_1",
                    "order_type": "护理",
                    "order_name": "告病重",
                    "order_status": "停止",
                    "prescribed_datetime": "2026-04-10 10:00:00",
                    "planned_start_datetime": "2026-04-10 10:00:00",
                    "planned_end_datetime": "2026-04-15 09:00:00",
                }
            ]
        },
        complete_sources=sources,
    )
    res_exceeded = await evaluate_running_case(
        case_exceeded,
        rule_ids=["LX0609-02-01-04"],
        llm_client=OfflineLLM(),
        settings=settings,
    )
    assert res_exceeded["results"][0]["business_status_code"] == "S02"


def test_evidence_snapshot_provider_running_cutoff_filter_leaves_final_untouched() -> None:
    """验证 evidence_snapshot_provider.py 的 cutoff 过滤仅在 running 生效，绝不影响 final。"""

    from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows

    def reader(*, source_key, institute_id, patient_id, visit_id, source_schema):
        if source_key == "inpat_registration":
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=[
                    {
                        "admission_datetime": "2026-04-10 08:00:00",
                        "discharge_datetime": "2026-04-15 10:00:00",
                    }
                ],
                truncated=False,
                limit_rows=1,
            )
        if source_key == "first_course_record":
            return SnapshotSourceRows.create(
                source_key=source_key,
                rows=[
                    {
                        "document_id": "fc_past",
                        "record_time": "2026-04-10 12:00:00",
                        "case_characteristic": "既往有效首程内容足够长度。",
                    },
                    {
                        "document_id": "fc_future",
                        "record_time": "2026-04-10 18:00:00",
                        "case_characteristic": "未来补写首程内容足够长度。",
                    },
                ],
                truncated=False,
                limit_rows=10,
            )
        return SnapshotSourceRows.create(
            source_key=source_key, rows=[], truncated=False, limit_rows=1
        )

    # running 场景 cutoff=16:00：未来 18:00 文书被过滤，未来 04-15 出院时间被剥离
    (running_horizon,) = build_record_evaluation_horizon_snapshot(
        [{**REF.as_dict(), "scope": "running", "admission_datetime": "2026-04-10 08:00:00"}],
        task_frozen_date="2026-04-10",
    )
    running_horizon["running_as_of"] = "2026-04-10T16:00:00+08:00"
    running_session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-01-02-01",),
        **REF.as_dict(),
        source_schema=None,
        created_at="2026-04-10T08:00:00+00:00",
        evaluation_as_of_date="2026-04-10",
        evaluation_horizon_snapshot=running_horizon,
        row_reader=reader,
    )
    fc_rows_running = running_session.materials.rows("first_course_record")
    assert [r["document_id"] for r in fc_rows_running] == ["fc_past"]
    reg_rows_running = running_session.materials.rows("inpat_registration")
    assert reg_rows_running[0]["discharge_datetime"] is None

    # final 场景：两行文书与出院时间 100% 原样保留！
    (final_horizon,) = build_record_evaluation_horizon_snapshot(
        [
            {
                **REF.as_dict(),
                "scope": "final",
                "admission_datetime": "2026-04-10 08:00:00",
                "discharge_datetime": "2026-04-15 10:00:00",
            }
        ],
        task_frozen_date="2026-04-16",
    )
    final_session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-01-02-01",),
        **REF.as_dict(),
        source_schema=None,
        created_at="2026-04-16T00:00:00+00:00",
        evaluation_horizon_snapshot=final_horizon,
        row_reader=reader,
    )
    fc_rows_final = final_session.materials.rows("first_course_record")
    assert [r["document_id"] for r in fc_rows_final] == ["fc_past", "fc_future"]
    reg_rows_final = final_session.materials.rows("inpat_registration")
    assert reg_rows_final[0]["discharge_datetime"] == "2026-04-15 10:00:00"


# ==================== 4. 严格五条件规则级结果复用缓存 ====================


def test_cache_rejects_non_terminal_states_and_accepts_s01_s02_s03() -> None:
    assert is_cacheable_running_result({"rule_id": "LX0609-01-01-01", "status": "compliant"}) is True
    assert is_cacheable_running_result({"rule_id": "LX0609-01-01-01", "status": "non_compliant"}) is True
    assert is_cacheable_running_result({"rule_id": "LX0609-02-01-04", "status": "not_applicable", "reason_code": "trigger_absent_complete"}) is True

    # S04 / S05 / S06 / S07 一律禁止缓存！
    assert is_cacheable_running_result({"rule_id": "LX0609-01-01-01", "status": "data_gap", "reason_code": "source_empty"}) is False
    assert is_cacheable_running_result({"rule_id": "LX0609-01-01-01", "status": "technical_error", "reason_code": "model_timeout"}) is False
    assert is_cacheable_running_result({"rule_id": "LX0609-01-01-01", "status": "uncertain", "reason_code": "evidence_conflict"}) is False
    # 即使底层 status 是 not_applicable，只要 reason_code 是 evaluation_window_not_mature（S06），严禁缓存！
    assert is_cacheable_running_result({"rule_id": "LX0609-02-01-02", "status": "not_applicable", "reason_code": "evaluation_window_not_mature"}) is False


def test_cache_five_conditions_isolation_and_maturity_busting(tmp_path: Path) -> None:
    admission = "2026-04-10T08:00:00+08:00"
    body = "于入院前数天开始出现咳嗽咳痰伴低热，休息后未见明显缓解，今日来院就诊。"

    base_case = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T15:59:59+08:00",
        admission=admission,
        source_id="src_a",
        documents={
            "admission_record": [
                {
                    "document_id": "adm_1",
                    "record_time": "2026-04-10 10:00:00",
                    "history_of_present_illness": body,
                    "chief_complaint": "咳嗽3天",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "fc_1",
                    "record_time": "2026-04-10 11:00:00",
                    "case_characteristic": "患者老年男性，因咳嗽伴低热3天入院，查体双肺呼吸音粗。",
                }
            ],
        },
        complete_sources=DOCUMENTS,
    )

    k_base = build_rule_cache_key(base_case, "LX0609-12-01-01", model_name="m1", engine_version="v1")

    # 条件 1：不同住院（visit_id 或 source_id）必击穿
    other_visit = build_running_case_snapshot(
        ref=CaseRef("SYN_HOSP_01", "SYN_PAT_01", "SYN_VIS_02"),
        cutoff="2026-04-10T15:59:59+08:00",
        admission=admission,
        source_id="src_a",
        documents=base_case.documents,
        complete_sources=DOCUMENTS,
    )
    assert build_rule_cache_key(other_visit, "LX0609-12-01-01", model_name="m1", engine_version="v1").digest != k_base.digest

    # 条件 2：不同 engine_version 必击穿
    assert build_rule_cache_key(base_case, "LX0609-12-01-01", model_name="m1", engine_version="v2").digest != k_base.digest

    # 条件 3：新增无关文书（consultation_record）不击穿 12-01-01；修改依赖文书（first_course_record）必击穿！
    with_unrelated = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T15:59:59+08:00",
        admission=admission,
        source_id="src_a",
        documents={
            **base_case.documents,
            "consultation_record": [
                {
                    "document_id": "cons_1",
                    "record_time": "2026-04-10 14:00:00",
                    "record_content": "心内科会诊意见：建议完善心电图检查。",
                }
            ],
        },
        complete_sources=DOCUMENTS,
    )
    assert build_rule_cache_key(with_unrelated, "LX0609-12-01-01", model_name="m1", engine_version="v1").digest == k_base.digest

    with_modified_dep = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T15:59:59+08:00",
        admission=admission,
        source_id="src_a",
        documents={
            **base_case.documents,
            "first_course_record": [
                {
                    "document_id": "fc_1",
                    "version": "2",
                    "record_time": "2026-04-10 11:00:00",
                    "case_characteristic": "修订后的病例特点内容。",
                }
            ],
        },
        complete_sources=DOCUMENTS,
    )
    assert build_rule_cache_key(with_modified_dep, "LX0609-12-01-01", model_name="m1", engine_version="v1").digest != k_base.digest

    # 条件 4：含 LLM 规则变更 model_name 必击穿
    k_llm_m1 = build_rule_cache_key(base_case, "LX0609-01-01-02", model_name="qwen-v1")
    k_llm_m2 = build_rule_cache_key(base_case, "LX0609-01-01-02", model_name="qwen-v2")
    assert k_llm_m1.model_prompt_digest != k_llm_m2.model_prompt_digest
    assert k_llm_m1.digest != k_llm_m2.digest

    # 条件 5：无任何文书变化，但时点跨过 8h 到期时刻（15:59:59 -> 16:00:00），maturity_signature 必变化！
    case_empty_before = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T15:59:59+08:00",
        admission=admission,
        documents={},
        complete_sources=DOCUMENTS,
    )
    case_empty_after = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T16:00:00+08:00",
        admission=admission,
        documents={},
        complete_sources=DOCUMENTS,
    )
    sig_before = compute_running_maturity_signature(case_empty_before, "LX0609-01-02-01")
    sig_after = compute_running_maturity_signature(case_empty_after, "LX0609-01-02-01")
    assert sig_before != sig_after

    # 三种存储后端一致性验证（InMemory / SQLite / SQLAlchemy）
    sqlite_cache = SQLiteRunningQcCache(tmp_path / "running_cache.sqlite3")
    sa_cache = SQLAlchemyRunningQcCache(f"sqlite:///{tmp_path / 'sa_cache.sqlite3'}")
    mem_cache = InMemoryRunningQcCache()
    try:
        for store in (mem_cache, sqlite_cache, sa_cache):
            assert store.get(k_base) is None
            assert store.put(k_base, {"rule_id": "LX0609-12-01-01", "status": "data_gap", "reason_code": "source_empty"}) is False
            assert store.put(k_base, {"rule_id": "LX0609-12-01-01", "status": "compliant"}, llm_call_count=1, total_tokens=320) is True
            hit = store.get(k_base)
            assert hit is not None
            assert hit.result["status"] == "compliant"
            st = store.stats()
            assert st.hits == 1 and st.misses == 1 and st.skipped_non_cacheable == 1
            assert st.skipped_llm_calls == 1 and st.estimated_saved_tokens == 320
            assert st.hit_rate == 0.5
    finally:
        sqlite_cache.close()
        sa_cache.close()


@pytest.mark.asyncio
async def test_evaluate_running_case_end_to_end_cache_reuse_and_deadline_invalidation() -> None:
    """端到端验证：次日增量复跑命中已完结终态缓存，同时对跨越到期时刻的规则强制重评。"""

    settings = get_settings()
    cache = InMemoryRunningQcCache()
    admission = "2026-04-10T08:00:00+08:00"
    docs = {
        "admission_record": [
            {
                "document_id": "adm_1",
                "record_time": "2026-04-10 10:00:00",
                "chief_complaint": "反复胸闷3天",
                "history_of_present_illness": "患者3天前活动后出现胸闷气短，持续数分钟可自行缓解，今日来院进一步诊治。",
            }
        ],
        "first_course_record": [
            {
                "document_id": "fc_1",
                "record_time": "2026-04-10 11:00:00",
                "case_characteristic": "老年女性，主因活动后胸闷3天入院，既往高血压病史5年，血压控制尚可。",
            }
        ],
    }

    # Day 1 16:00（入院 8h）：01-01-01(S01)、01-02-01(S01)、12-01-01(S01) 均入缓存；02-01-01(48h) 为 S06 不入缓存
    case_d1 = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-10T16:00:00+08:00",
        admission=admission,
        documents=docs,
        complete_sources=DOCUMENTS,
    )
    rules = ["LX0609-01-01-01", "LX0609-01-02-01", "LX0609-12-01-01", "LX0609-02-01-01"]
    res_d1 = await evaluate_running_case(
        case_d1, rule_ids=rules, llm_client=OfflineLLM(), settings=settings, cache=cache
    )
    by_d1 = {r["rule_id"]: r for r in res_d1["results"]}
    assert by_d1["LX0609-01-01-01"]["business_status_code"] == "S01"
    assert by_d1["LX0609-01-02-01"]["business_status_code"] == "S01"
    assert by_d1["LX0609-12-01-01"]["business_status_code"] == "S01"
    assert by_d1["LX0609-02-01-01"]["business_status_code"] == "S06"
    assert res_d1["cache_summary"]["hits"] == 0
    assert res_d1["cache_summary"]["misses"] == 4
    assert cache.stats().stores == 3
    assert cache.stats().skipped_non_cacheable == 1

    # Day 3 09:00（入院 49h，跨过 48h 查房时限，无任何新文书）：
    # - 01-02-01（8h已过且已合规）、12-01-01（内容规则已合规）命中缓存！
    # - 01-01-01（入院 8h 时 matured=False，入院 49h 时 matured=True，签名变化，重新验证后仍 S01 并缓存）
    # - 02-01-01（48h 已到期且无主治查房）强制重评并检出真实缺件 S02！
    case_d3 = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-12T09:00:00+08:00",
        admission=admission,
        documents=docs,
        complete_sources=DOCUMENTS,
    )
    res_d3 = await evaluate_running_case(
        case_d3, rule_ids=rules, llm_client=OfflineLLM(), settings=settings, cache=cache
    )
    by_d3 = {r["rule_id"]: r for r in res_d3["results"]}
    assert by_d3["LX0609-01-02-01"]["cache_hit"] is True
    assert by_d3["LX0609-12-01-01"]["cache_hit"] is True
    assert by_d3["LX0609-02-01-01"]["cache_hit"] is False
    assert by_d3["LX0609-02-01-01"]["business_status_code"] == "S02"

    # Day 4 09:00（全部 4 条均已形成确定性终态且无新文书）：4/4 全部命中缓存（100% 命中率）！
    case_d4 = build_running_case_snapshot(
        ref=REF,
        cutoff="2026-04-13T09:00:00+08:00",
        admission=admission,
        documents=docs,
        complete_sources=DOCUMENTS,
    )
    res_d4 = await evaluate_running_case(
        case_d4, rule_ids=rules, llm_client=OfflineLLM(), settings=settings, cache=cache
    )
    assert res_d4["cache_summary"]["hits"] == 4
    assert res_d4["cache_summary"]["misses"] == 0
    assert res_d4["cache_summary"]["hit_rate"] == 1.0

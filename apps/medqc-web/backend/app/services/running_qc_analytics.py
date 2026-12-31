"""运行病历质控每日统计分析与整改管理聚合引擎（纯确定性聚合，零 LLM 调用）。

严格落实 13 条统计口径保护：
1. 按每日业务日期、冻结名单、评价截止时间及当时有效结果统计；
2. 历史统计基于不可变每日快照，绝不用当前病历或当前归属反向覆盖历史；
3. 仅 S02 确定问题计入缺陷统计，S03–S07 绝不计入确定问题；
4. S04 数据不足、S05 人工复核、S06 未到评价时点、S07 技术异常分别统计，绝不混计为合规；
5. 明确每项指标分子、分母与简短口径说明，未完成及不可评价项目绝不虚增合规率；
6. 同一缺陷跨日持续存在仅计入当日存量，绝不按天重复计入新增或累计新增；
7. 区间统计明确区分：每日存量、区间新增、区间去重问题数、区间整改数；
8. 出院、转科、数据缺失、规则暂停、技术失败、未执行绝不直接认定为已整改；
9. 整改率严格基于明确可复核问题集合（已整改 / (已整改 + 持续未整改)），同时展示暂无法复核数；
10. 同业务日自动任务、人工复查、失败重试及重复运行防重，明确每日正式统计批次与补充复查版本关系；
11. 医生和科室归属具备可靠核验依据，未核实归属单独统计、绝不参与正式排名；
12. 推定在院试评（is_trial=True）与正式运行质控统计（is_trial=False）严格分开；
13. 仅读取运行病历质控（scene="running"）专属表，与终末质控统计/评分/导出完全隔离。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Callable, Mapping, Optional, Sequence
from sqlalchemy.orm import Session

from .luxian_0609_rule_master import load_luxian_0609_rule_master
from .running_qc_analytics_store import (
    RunningQCAnalyticsSnapshotStore,
    classify_aging_bucket,
    compute_age_days,
)
from .running_qc_tracking import RunningQCTrackingService, _parse_comparable_instant


UNVERIFIED_ATTRIBUTION_KEY = "__UNVERIFIED__"
UNVERIFIED_DEPT_LABEL = "未核实科室归属（不参与排名）"
UNVERIFIED_DOCTOR_LABEL = "未核实主管医生（不参与归责与排名）"

AGING_BUCKETS: tuple[tuple[str, str], ...] = (
    ("within_1d", "1天以内"),
    ("days_2_3", "2至3天"),
    ("days_4_7", "4至7天"),
    ("over_7d", "超过7天"),
)
AGING_BUCKET_LABELS: dict[str, str] = dict(AGING_BUCKETS)

UNVERIFIABLE_CAUSE_LABELS: dict[str, str] = {
    "discharged": "患者已出院",
    "transferred": "患者已转科",
    "data_gap": "资料/数据缺失",
    "rule_paused": "规则暂停执行",
    "technical_error": "技术异常/执行失败",
    "not_executed": "未执行评价",
    "manual_review": "需人工复核",
    "not_due": "未到评价时点",
    "other": "其他暂无法复核原因",
}

METRIC_DEFINITIONS: dict[str, dict[str, str]] = {
    "qc_coverage_rate": {
        "label": "质控覆盖率",
        "numerator": "已完成质控病历数（不含部分完成及失败）",
        "denominator": "应质控在院病历数",
        "formula": "已完成病历数 / 应质控病历数",
        "note": "部分完成与失败病历单独列示，不虚增覆盖率；分母为 0 时返回空值并显示不可计算。",
    },
    "confirmed_issue_case_rate": {
        "label": "确定问题病历占比",
        "numerator": "存在 S02 确定问题的病历数",
        "denominator": "已产出有效质控结果的病历数（已完成 + 部分完成）",
        "formula": "存在 S02 确定问题病历数 / 已有效质控病历数",
        "note": "仅计 S02 确定问题；未执行及整例失败病历不纳入分母，避免虚降问题率；分母为 0 时显示不可计算。",
    },
    "rule_decided_rate": {
        "label": "合规或确认缺陷占比",
        "numerator": "S01 合规项数 + S02 确认缺陷项数",
        "denominator": "已返回七态规则项数（S01 至 S07，不含未执行）",
        "formula": "(S01 + S02) / 已返回七态规则项数",
        "note": "按规则项统计，S03 不适用不代表失败。七态不完整、权限受限或分母为零时不可计算。",
    },
    "rule_defect_rate": {
        "label": "规则问题发生率",
        "numerator": "规则判定为 S02 确定问题次数",
        "denominator": "规则实际适用且有效评价次数（S01 合规 + S02 确定问题）",
        "formula": "S02 确定问题次数 / (S01 合规次数 + S02 确定问题次数)",
        "note": "S03 不适用、S04 数据不足、S05 人工复核、S06 未到时点、S07 技术异常与未执行均不计入分母，不混计为合规；分母为 0 时显示不可计算。",
    },
    "rectification_rate": {
        "label": "可复核整改率",
        "numerator": "明确复核确认已整改（S01）问题数",
        "denominator": "可复核待整改问题总数（明确已整改 + 持续未整改）",
        "formula": "已整改问题数 / (已整改问题数 + 持续未整改问题数)",
        "note": "基于明确可复核集合计算，严禁使用“今日已整改 / 今日问题总数”；分母为 0 时显示不可计算；出院、转科、缺数据、规则暂停与技术失败计入暂无法复核并单独展示，绝不直接计为已整改。",
    },
    "duration_metrics": {
        "label": "连续检出质控日数与距首次发现天数",
        "numerator": "连续检出质控日数（consecutive_days，含首尾检出日） / 距首次发现天数（age_days）",
        "denominator": "按稳定缺陷追踪键与锚点业务日计算",
        "formula": "连续检出质控日数 = 累计连续检出质控日个数；距首次发现天数 = 锚点日 - 首次发现日",
        "note": "例如 12/27 首次发现并连续检出至 12/30，连续检出质控日数为 4，距首次发现天数为 3，二者分开展示不混用。",
    },
    "range_metrics": {
        "label": "区间统计四维口径",
        "numerator": "期末存量 / 区间新增 / 区间去重问题数 / 区间整改数",
        "denominator": "按问题唯一期次 (病例 + 规则 + 缺陷对象 + 首次发现日) 去重",
        "formula": "同一持续缺陷跨日仅计入每日存量，不重复计入新增",
        "note": "明确区分当日存量、区间新增、区间去重问题数与区间整改数。",
    },
}


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _normalize_dept(value: Any) -> str:
    return (
        _safe_str(value)
        .replace("\u3000", " ")
        .replace("\t", " ")
        .replace("(", "（")
        .replace(")", "）")
    )


def _safe_rate(numerator: int, denominator: int) -> Optional[float]:
    if denominator <= 0:
        return None
    return round(float(numerator) / float(denominator), 4)


def _delta_val(curr: Optional[float | int], prev: Optional[float | int]) -> Optional[float | int]:
    if curr is None or prev is None:
        return None
    if isinstance(curr, float) or isinstance(prev, float):
        return round(float(curr) - float(prev), 4)
    return int(curr) - int(prev)


def _rule_master_index() -> dict[str, dict[str, str]]:
    try:
        entries = load_luxian_0609_rule_master()
        return {
            entry.rule_id.upper(): {
                "rule_id": entry.rule_id.upper(),
                "qc_point": entry.qc_point,
                "source_document": entry.source_document,
                "title": entry.title,
            }
            for entry in entries
        }
    except Exception:
        return {}


def _is_confirmed_s02_issue(issue: Mapping[str, Any]) -> bool:
    state = _safe_str(issue.get("issue_state")).lower()
    bcode = _safe_str(issue.get("business_status_code")).upper()
    return state in {"new", "persisting", "recurred"} and bcode == "S02"


def _is_new_s02_issue(issue: Mapping[str, Any]) -> bool:
    state = _safe_str(issue.get("issue_state")).lower()
    bcode = _safe_str(issue.get("business_status_code")).upper()
    return state in {"new", "recurred"} and bcode == "S02"


def _is_persisting_s02_issue(issue: Mapping[str, Any]) -> bool:
    state = _safe_str(issue.get("issue_state")).lower()
    bcode = _safe_str(issue.get("business_status_code")).upper()
    return state == "persisting" and bcode == "S02"


def _is_rectified_issue(issue: Mapping[str, Any]) -> bool:
    state = _safe_str(issue.get("issue_state")).lower()
    bcode = _safe_str(issue.get("business_status_code")).upper()
    return state == "rectified" and bcode in {"S01", ""}


def _is_unverifiable_issue(issue: Mapping[str, Any]) -> bool:
    return _safe_str(issue.get("issue_state")).lower() == "unverifiable"


def _episode_key(issue: Mapping[str, Any]) -> tuple[str, str]:
    track_id = _safe_str(issue.get("track_id")) or "|".join(
        (
            _safe_str(issue.get("institute_id")),
            _safe_str(issue.get("patient_id")),
            _safe_str(issue.get("visit_id")),
            _safe_str(issue.get("rule_id")).upper(),
            _safe_str(issue.get("issue_object_key"), default="case_singleton"),
        )
    )
    first_seen = _safe_str(issue.get("first_seen_date")) or _safe_str(issue.get("qc_date"))
    return (track_id, first_seen)


def _case_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        _safe_str(row.get("institute_id")),
        _safe_str(row.get("patient_id")),
        _safe_str(row.get("visit_id")),
    )


def resolve_date_range(
    *,
    preset: str = "latest",
    qc_date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    available_dates: Sequence[str] = (),
    latest_scheduled_date: Optional[str] = None,
) -> tuple[str, str, str]:
    """解析统计日期区间，默认定位最近一次凌晨自动质控业务日。"""
    sorted_dates = sorted({str(d)[:10] for d in available_dates if str(d).strip()})
    anchor = (
        _safe_str(latest_scheduled_date)[:10]
        if latest_scheduled_date
        else (sorted_dates[-1] if sorted_dates else date.today().isoformat())
    )
    norm_preset = _safe_str(preset, default="latest").lower()

    if norm_preset == "date" and qc_date:
        d = _safe_str(qc_date)[:10]
        return d, d, "date"
    if norm_preset == "custom" and start_date and end_date:
        s = _safe_str(start_date)[:10]
        e = _safe_str(end_date)[:10]
        return (s, e, "custom") if s <= e else (e, s, "custom")
    if start_date and end_date and norm_preset == "latest":
        s = _safe_str(start_date)[:10]
        e = _safe_str(end_date)[:10]
        return (s, e, "custom") if s <= e else (e, s, "custom")
    if qc_date and norm_preset == "latest":
        d = _safe_str(qc_date)[:10]
        return d, d, "date"

    anchor_dt = date.fromisoformat(anchor)
    if norm_preset == "7d":
        return (anchor_dt - timedelta(days=6)).isoformat(), anchor, "7d"
    if norm_preset == "30d":
        return (anchor_dt - timedelta(days=29)).isoformat(), anchor, "30d"
    if norm_preset == "this_month":
        first = anchor_dt.replace(day=1)
        return first.isoformat(), anchor, "this_month"
    if norm_preset == "last_month":
        first_this = anchor_dt.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        return first_prev.isoformat(), last_prev.isoformat(), "last_month"
    return anchor, anchor, "latest"


def _cohort_dates(
    cases_by_date: Mapping[str, Sequence[Mapping[str, Any]]], *, trial: bool
) -> list[str]:
    """看板与下钻共用可见病例对应的业务日，防止把纯试评日计入正式统计天数。"""
    return sorted(
        d for d, cases in cases_by_date.items()
        if any(bool(c.get("is_trial")) == trial for c in cases)
    )


def _legacy_case_trial(run: Mapping[str, Any], case: Mapping[str, Any]) -> bool:
    if run.get("is_trial"):
        return True
    if "is_trial" in case:
        return bool(case["is_trial"])
    return not case.get("verified_inpatient", _safe_str(case.get("roster_status"), default="VERIFIED").upper() == "VERIFIED")


def _daily_batch_fields(*, formal: bool, trial: bool) -> dict[str, Any]:
    """每日代表批次可以只含试评。混合批次按病例分流，绝不把整批算入正式。"""
    if formal and trial:
        label = "每日混合批次"
        relation = "正式与试评按病例分别统计"
    elif trial:
        label = "每日试评批次"
        relation = "仅计入试评统计，不纳入正式统计"
    else:
        label = "每日正式批次"
        relation = "当日唯一正式统计口径批次"
    return {
        "batch_role": "official" if formal else "trial",
        "batch_role_label": label,
        "version_relation": relation,
        "included_in_official_stats": formal,
        "included_in_trial_stats": trial,
    }


def select_official_daily_batches(
    runs: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """按 (source_id, institute_id, qc_date) 确定唯一凌晨代表批次（优先正式，纯试评日保留试评入口），严禁手动复查伪装成正式批次或跨机构/跨来源覆盖。

    规则：
    - 按 (source_id, institute_id, qc_date) 分组，保证同日多机构、多来源各自独立保留唯一正式统计批次（T14）；
    - 仅凌晨定时/官方批次（trigger_mode == 'scheduled' 或 batch_role in {'official', 'retry'}）可入选正式统计批次，
      严格区分正式队列（is_trial=False）与试评队列（is_trial=True），优先选择最新的正式 completed / partial_failed
      定时批次，严禁后续 failed 定时重试或试评批次覆盖已有有效正式批次（T09/T23）；
    - 当日仅有手动补充复查、无凌晨定时批次时，不纳入 official 正式统计字典，并在任务记录中明确标注“当日凌晨未执行”（T15）；
    - 其余同日重试/手动补充复查标记为非正式统计批次，仅在任务记录页签展示，绝不重复叠加统计。
    """
    by_scope_date: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for run in runs:
        d = _safe_str(run.get("qc_date"))[:10]
        if not d:
            continue
        src = _safe_str(run.get("source_id"))
        inst = _safe_str(run.get("institute_id"))
        by_scope_date[(src, inst, d)].append(dict(run))

    distinct_sources = {src for src, _, _ in by_scope_date.keys() if src}
    distinct_institutes = {inst for _, inst, _ in by_scope_date.keys()}
    multi_source = len(distinct_sources) > 1
    multi_inst = len(distinct_institutes) > 1

    official_by_scope: dict[str, dict[str, Any]] = {}
    annotated_tasks: list[dict[str, Any]] = []

    def _sort_key(r: Mapping[str, Any]) -> tuple[str, str, str]:
        return (
            _safe_str(r.get("finished_at") or r.get("updated_at") or r.get("started_at")),
            _safe_str(r.get("started_at")),
            _safe_str(r.get("id")),
        )

    for src, inst, qc_date in sorted(
        by_scope_date.keys(), key=lambda item: (item[2], item[1], item[0]), reverse=True
    ):
        day_runs = sorted(by_scope_date[(src, inst, qc_date)], key=_sort_key, reverse=True)
        scheduled = [
            r
            for r in day_runs
            if _safe_str((r.get("summary") or {}).get("batch_role")).lower() != "supplemental"
            and (
                _safe_str(r.get("trigger_mode")).lower() == "scheduled"
                or (not _safe_str(r.get("trigger_mode"))
                    and _safe_str((r.get("summary") or {}).get("batch_role")).lower() in {"official", "retry"})
            )
        ]

        official: Optional[dict[str, Any]] = None
        if scheduled:
            formal_sched = [r for r in scheduled if not bool(r.get("is_trial"))]
            trial_sched = [r for r in scheduled if bool(r.get("is_trial"))]
            formal_usable = [
                r
                for r in formal_sched
                if _safe_str(r.get("task_status")).lower() in {"completed", "partial_failed"}
            ]
            trial_usable = [
                r
                for r in trial_sched
                if _safe_str(r.get("task_status")).lower() in {"completed", "partial_failed"}
            ]
            if formal_usable:
                official = formal_usable[0]
            elif formal_sched:
                official = formal_sched[0]
            elif trial_usable:
                official = trial_usable[0]
            else:
                official = scheduled[0]

        if official is not None:
            if multi_source:
                key = f"{src}:{inst}:{qc_date}"
            elif multi_inst:
                key = f"{inst}:{qc_date}"
            else:
                key = qc_date
            official_by_scope[key] = official

        representative_id = _safe_str((official or {}).get("id"))
        selected_trial = bool((official or {}).get("is_trial"))
        for idx, run in enumerate(day_runs):
            rid = _safe_str(run.get("id"))
            trig = _safe_str(run.get("trigger_mode"), default="scheduled").lower()
            st = _safe_str(run.get("task_status"), default="completed").lower()
            summary = run.get("summary") if isinstance(run.get("summary"), Mapping) else {}
            explicit_role = _safe_str(summary.get("batch_role")).lower()
            is_trial = bool(run.get("is_trial"))
            selected = bool(representative_id and rid == representative_id)
            role_fields: dict[str, Any] = {
                "included_in_official_stats": False,
                "included_in_trial_stats": False,
            }
            if selected:
                role_fields = _daily_batch_fields(formal=not is_trial, trial=is_trial)
            elif trig == "manual" or explicit_role == "supplemental":
                role_fields["batch_role"] = "supplemental"
                if representative_id:
                    role_fields["batch_role_label"] = "手动补充复查"
                    role_fields["version_relation"] = f"关联当日定时批次 {representative_id[:8]}，不重复计入当日汇总"
                else:
                    role_fields["batch_role_label"] = "手动补充复查（当日凌晨未执行）"
                    role_fields["version_relation"] = "当日凌晨自动批次未执行，仅记录手动补充复查，不作为正式统计批次"
            else:
                role_fields["batch_role"] = "retry" if st == "failed" or explicit_role == "retry" else "superseded"
                role_fields["batch_role_label"] = "失败重试（已替代）" if st == "failed" else "重复运行（已替代）"
                role_fields["version_relation"] = (
                    f"当日采用定时批次 {representative_id[:8]}，本批次不重复统计" if representative_id else "历史重试记录"
                )

            annotated_tasks.append(
                {
                    **run,
                    **role_fields,
                    "cohort_mode": "trial" if is_trial else "formal",
                    "official_run_id": None if selected_trial else (representative_id or None),
                    "related_run_id": None if selected else (representative_id or None),
                    "day_sequence": len(day_runs) - idx,
                }
            )

    return official_by_scope, annotated_tasks


def _project_fallback_cases_and_issues_from_legacy_run(
    run: Mapping[str, Any],
    tracks: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """当历史 run 未写入 071 冻结快照表时，基于 run.summary.case_snapshots 与 track.history 确定性投影。"""
    run_id = _safe_str(run.get("id"))
    qc_date = _safe_str(run.get("qc_date"))[:10]
    cutoff = _safe_str(run.get("evaluation_cutoff"))
    source_id = _safe_str(run.get("source_id"))
    inst_id = _safe_str(run.get("institute_id"))
    summary = run.get("summary") if isinstance(run.get("summary"), Mapping) else {}
    raw_cases = summary.get("case_snapshots") if isinstance(summary.get("case_snapshots"), Sequence) else []

    cases: list[dict[str, Any]] = []
    case_meta_by_tri: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw in raw_cases:
        if not isinstance(raw, Mapping):
            continue
        iid = _safe_str(raw.get("institute_id"), default=inst_id)
        pid = _safe_str(raw.get("patient_id"))
        vid = _safe_str(raw.get("visit_id"))
        if not (iid and pid and vid):
            continue
        dept = _safe_str(raw.get("department"))
        doc = _safe_str(raw.get("attending_doctor"))
        dept_verified = (
            bool(raw["department_verified"])
            if "department_verified" in raw
            else (
                bool(dept)
                and _safe_str(raw.get("department_confidence"), default="high").lower()
                not in {"unknown", "unverified", "low"}
            )
        )
        doc_verified = (
            bool(raw["doctor_verified"])
            if "doctor_verified" in raw
            else bool(doc)
        )
        roster_status = _safe_str(raw.get("roster_status"), default="VERIFIED").upper()
        verified_inpatient = (
            bool(raw["verified_inpatient"])
            if "verified_inpatient" in raw
            else roster_status == "VERIFIED"
        )
        is_trial = _legacy_case_trial(run, raw)
        entry = {
            "id": f"fallback:{run_id}:{iid}:{pid}:{vid}",
            "run_id": run_id,
            "source_id": source_id,
            "institute_id": iid,
            "qc_date": qc_date,
            "evaluation_cutoff": _safe_str(raw.get("evaluation_cutoff"), default=cutoff),
            "data_cutoff_time": run.get("data_cutoff_time"),
            "batch_role": "trial" if is_trial else "official",
            "is_official_batch": not is_trial,
            "patient_id": pid,
            "visit_id": vid,
            "patient_name": _safe_str(raw.get("patient_name")),
            "inpat_no": _safe_str(raw.get("inpat_no"), default=vid),
            "bed_no": _safe_str(raw.get("bed_no")) if raw.get("bed_reliable") else None,
            "bed_reliable": bool(raw.get("bed_reliable", False)),
            "roster_status": roster_status,
            "verified_inpatient": verified_inpatient,
            "is_trial": is_trial,
            "should_qc": roster_status not in {"OUT", "CONFLICT", "LEAVING"},
            "qc_execution_status": _safe_str(raw.get("qc_status"), default="completed"),
            "department": dept,
            "department_verified": dept_verified,
            "attending_doctor": doc,
            "doctor_verified": doc_verified,
            "admission_date": _safe_str(raw.get("admission_date")) or None,
            "los_days": raw.get("los_days"),
            "applicable_rule_count": raw.get("applicable_rule_count"),
            "evaluated_rule_count": raw.get("evaluated_rule_count"),
            "compliant_rule_count": raw.get("compliant_rule_count"),
            "confirmed_issue_rule_count": int(raw.get("confirmed_issue_rule_count") or 0),
            "not_applicable_rule_count": raw.get("not_applicable_rule_count"),
            "data_gap_rule_count": raw.get("data_gap_rule_count"),
            "manual_review_rule_count": raw.get("manual_review_rule_count"),
            "not_due_rule_count": raw.get("not_due_rule_count"),
            "technical_error_rule_count": raw.get("technical_error_rule_count"),
            "not_executed_rule_count": raw.get("not_executed_rule_count"),
            "rule_breakdown_available": all(
                raw.get(key) is not None for key in (
                    "compliant_rule_count", "confirmed_issue_rule_count", "not_applicable_rule_count",
                    "data_gap_rule_count", "manual_review_rule_count", "not_due_rule_count",
                    "technical_error_rule_count",
                )
            ),
            "confirmed_issue_count": int(raw.get("current_issue_count") or 0),
            "new_issue_count": int(raw.get("new_issue_count") or 0),
            "persisting_issue_count": int(raw.get("persisting_issue_count") or 0),
            "rectified_issue_count": int(raw.get("rectified_issue_count") or 0),
            "unverifiable_issue_count": int(raw.get("unverifiable_issue_count") or 0),
            "abnormal_reason": _safe_str(raw.get("abnormal_reason")),
            "rule_outcomes": list(raw.get("rule_outcomes") or []),
        }
        cases.append(entry)
        case_meta_by_tri[(iid, pid, vid)] = entry

    issues: list[dict[str, Any]] = []
    rule_master = _rule_master_index()
    for tr in tracks:
        tr_source = _safe_str(tr.get("source_id"))
        if tr_source and source_id and tr_source != source_id:
            continue
        tri = (
            _safe_str(tr.get("institute_id")),
            _safe_str(tr.get("patient_id")),
            _safe_str(tr.get("visit_id")),
        )
        # 严格限定本机构与本批次冻结病例三键，严禁旧批次回退时跨机构或跨批次混入其他病例问题
        if inst_id and tri[0] != inst_id:
            continue
        if tri not in case_meta_by_tri:
            continue

        history = [h for h in (tr.get("history") or []) if isinstance(h, Mapping)]
        cutoff_dt = _parse_comparable_instant(cutoff) if cutoff else None

        def _hist_sort_key(h: Mapping[str, Any]) -> tuple[float, str, str]:
            dt = _parse_comparable_instant(h.get("checked_at"))
            ts = dt.timestamp() if dt is not None else float("-inf")
            return (ts, _safe_str(h.get("checked_at")), _safe_str(h.get("run_id")))

        # 优先精确匹配 run_id；无精确匹配时仅允许当日无显式冲突 run_id 且带时区解析后明确 <= 批次截止时刻的记录
        exact_run_matches = [
            h for h in history if run_id and _safe_str(h.get("run_id")) == run_id
        ]
        if exact_run_matches:
            exact_run_matches.sort(key=_hist_sort_key)
            matched_hist = exact_run_matches[-1]
        else:
            same_day_untagged: list[Mapping[str, Any]] = []
            for h in history:
                if _safe_str(h.get("qc_date"))[:10] != qc_date:
                    continue
                if _safe_str(h.get("run_id")):
                    continue
                if cutoff:
                    h_dt = _parse_comparable_instant(h.get("checked_at"))
                    if cutoff_dt is None or h_dt is None or h_dt > cutoff_dt:
                        continue
                same_day_untagged.append(h)
            if not same_day_untagged:
                continue
            same_day_untagged.sort(key=_hist_sort_key)
            matched_hist = same_day_untagged[-1]
        cmeta = case_meta_by_tri.get(tri)
        state = _safe_str(matched_hist.get("track_status")).lower()
        bcode = _safe_str(matched_hist.get("business_status_code")).upper()
        if not bcode:
            bcode = "S01" if state == "rectified" else ("S04" if state == "unverifiable" else "S02")
        rule_id = _safe_str(tr.get("rule_id")).upper()
        rm = rule_master.get(rule_id) or {}
        first_seen = _safe_str(tr.get("first_seen_date"), default=qc_date)[:10]
        age_days = compute_age_days(first_seen, qc_date)
        ev = tr.get("evidence") if isinstance(tr.get("evidence"), Mapping) else {}
        # 严格按当次历史证据归属取值：
        # 1) 历史条目显式携带当次证据字段时直接读取，若当次无具体证据则标记 historical_evidence_unverifiable=True；
        # 2) 无内嵌证据字段的旧历史行，仅当 evidence_json 本身由本 run_id 写入（evidence_run_id == run_id）时采信，
        #    绝不因 S01/S07 更新了 latest_run_id 而借用首日旧缺陷引文
        has_embedded_hist_evidence = any(
            k in matched_hist
            for k in ("summary_text", "evidence_excerpt", "source_document", "remediation_suggestion")
        )
        evidence_authored_by_run = bool(
            run_id and _safe_str(ev.get("evidence_run_id")) == run_id
        )
        if has_embedded_hist_evidence:
            hist_summary = _safe_str(matched_hist.get("summary_text"))
            hist_excerpt = _safe_str(matched_hist.get("evidence_excerpt"))
            hist_source_doc = _safe_str(matched_hist.get("source_document")) or rm.get("source_document") or ""
            hist_remediation = _safe_str(matched_hist.get("remediation_suggestion"))
            hist_evidence_unverifiable = not bool(hist_summary or hist_excerpt)
        elif evidence_authored_by_run:
            hist_summary = _safe_str(tr.get("summary_text"))
            hist_excerpt = _safe_str(ev.get("evidence_excerpt"))
            hist_source_doc = _safe_str(ev.get("source_document")) or rm.get("source_document") or ""
            hist_remediation = _safe_str(ev.get("remediation_suggestion"))
            hist_evidence_unverifiable = not bool(hist_summary or hist_excerpt)
        else:
            hist_summary = ""
            hist_excerpt = ""
            hist_source_doc = rm.get("source_document") or ""
            hist_remediation = ""
            hist_evidence_unverifiable = True
        issues.append(
            {
                "id": f"fallback-issue:{run_id}:{tr.get('id')}",
                "run_id": run_id,
                "track_id": _safe_str(tr.get("id")),
                "source_id": source_id,
                "institute_id": tri[0],
                "qc_date": qc_date,
                "evaluation_cutoff": cutoff,
                "is_official_batch": True,
                "patient_id": tri[1],
                "visit_id": tri[2],
                "patient_name": (cmeta or {}).get("patient_name") or "",
                "inpat_no": (cmeta or {}).get("inpat_no") or tri[2],
                "bed_no": (cmeta or {}).get("bed_no"),
                "department": (cmeta or {}).get("department") or _safe_str(tr.get("department")),
                "department_verified": (cmeta or {}).get("department_verified", bool(_safe_str(tr.get("department")))),
                "attending_doctor": (cmeta or {}).get("attending_doctor") or _safe_str(tr.get("attending_doctor")),
                "doctor_verified": (cmeta or {}).get("doctor_verified", bool(_safe_str(tr.get("attending_doctor")))),
                "roster_status": (cmeta or {}).get("roster_status") or ("HIGH" if tr.get("is_trial") else "VERIFIED"),
                "is_trial": bool((cmeta or {}).get("is_trial", tr.get("is_trial"))),
                "rule_id": rule_id,
                "rule_name": _safe_str(tr.get("rule_name")) or rm.get("qc_point") or rule_id,
                "source_document": hist_source_doc,
                "issue_object_key": _safe_str(tr.get("issue_object_key"), default="case_singleton"),
                "issue_state": state,
                "previous_state": "",
                "business_status_code": bcode,
                "eval_status": _safe_str(matched_hist.get("eval_status")),
                "reason_code": _safe_str(matched_hist.get("reason_code")),
                "is_reviewable": state in {"persisting", "rectified"},
                "unverifiable_cause": "data_gap" if state == "unverifiable" else "",
                "first_seen_date": first_seen,
                "first_seen_at": _safe_str(tr.get("first_seen_at"), default=cutoff),
                "rectified_at": _safe_str(matched_hist.get("checked_at")) if state == "rectified" else None,
                "age_days": age_days,
                "aging_bucket": classify_aging_bucket(age_days),
                "consecutive_days": int(tr.get("consecutive_days") or 1),
                "historical_timeliness_defect": bool(matched_hist.get("historical_timeliness_defect", tr.get("historical_timeliness_defect"))),
                "missing_doc_resolved": bool(matched_hist.get("missing_doc_resolved", tr.get("missing_doc_resolved"))),
                "summary_text": hist_summary,
                "evidence_excerpt": hist_excerpt,
                "remediation_suggestion": hist_remediation,
                "historical_evidence_unverifiable": hist_evidence_unverifiable,
            }
        )
    return cases, issues


class RunningQCAnalyticsService:
    """运行病历质控每日统计分析与整改管理聚合服务（纯只读、零 LLM 调用）。"""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        tracking_service: Optional[RunningQCTrackingService] = None,
        snapshot_store: Optional[RunningQCAnalyticsSnapshotStore] = None,
        schema: Optional[str] = None,
    ):
        self._sessions = session_factory
        self._tracking = tracking_service or RunningQCTrackingService(session_factory, schema=schema)
        self._snapshots = snapshot_store or RunningQCAnalyticsSnapshotStore(session_factory, schema=schema)

    def _load_runs_and_snapshots(
        self,
        *,
        source_id: str,
        institute_id: Optional[str],
        scope_filter: Callable[[Mapping[str, Any]], bool],
        qc_date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> dict[str, Any]:
        # R4-P1：优先按正式任务类型（trigger_mode=scheduled）拉取每日正式候选批次，
        # 彻底防止大量同日手动复查把凌晨正式批次挤出查询窗口，再按需补充对应日期范围的手动批次。
        scheduled_runs = self._tracking.list_daily_runs(
            source_id=source_id,
            institute_id=institute_id,
            trigger_mode="scheduled",
            limit=200,
        )
        runs_by_id: dict[str, dict[str, Any]] = {
            _safe_str(r.get("id")): r for r in scheduled_runs if _safe_str(r.get("id"))
        }
        # 显式历史日期或日期区间查询不受最近 200 条限制（T24）
        if qc_date:
            exact_date = _safe_str(qc_date)[:10]
            try:
                prev_day = (date.fromisoformat(exact_date) - timedelta(days=1)).isoformat()
            except ValueError:
                prev_day = exact_date
            for trig in ("scheduled", "manual"):
                for r in self._tracking.list_daily_runs(
                    source_id=source_id,
                    institute_id=institute_id,
                    start_date=prev_day,
                    end_date=exact_date,
                    trigger_mode=trig,
                    limit=500,
                ):
                    rid = _safe_str(r.get("id"))
                    if rid and rid not in runs_by_id:
                        runs_by_id[rid] = r
        elif start_date or end_date:
            for trig in ("scheduled", "manual"):
                for r in self._tracking.list_daily_runs(
                    source_id=source_id,
                    institute_id=institute_id,
                    start_date=start_date,
                    end_date=end_date,
                    trigger_mode=trig,
                    limit=500,
                ):
                    rid = _safe_str(r.get("id"))
                    if rid and rid not in runs_by_id:
                        runs_by_id[rid] = r
        elif not runs_by_id:
            for r in self._tracking.list_daily_runs(
                source_id=source_id,
                institute_id=institute_id,
                trigger_mode="manual",
                limit=60,
            ):
                rid = _safe_str(r.get("id"))
                if rid and rid not in runs_by_id:
                    runs_by_id[rid] = r
        all_runs = list(runs_by_id.values())
        official_by_scope, annotated_tasks = select_official_daily_batches(all_runs)
        official_runs = list(official_by_scope.values())
        official_run_ids = [_safe_str(r.get("id")) for r in official_runs if _safe_str(r.get("id"))]

        stored_cases = self._snapshots.list_case_snapshots(
            run_ids=official_run_ids,
            source_id=source_id,
            institute_id=institute_id,
        )
        stored_issues = self._snapshots.list_issue_snapshots(
            run_ids=official_run_ids,
            source_id=source_id,
            institute_id=institute_id,
        )

        cases_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
        issues_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
        runs_with_stored_snapshots: set[str] = set()
        for row in stored_cases:
            cases_by_run[row["run_id"]].append(row)
            runs_with_stored_snapshots.add(row["run_id"])
        for row in stored_issues:
            issues_by_run[row["run_id"]].append(row)
            runs_with_stored_snapshots.add(row["run_id"])

        missing_runs = [r for r in official_runs if r["id"] not in cases_by_run]
        if missing_runs:
            legacy_tracks = self._tracking.list_tracks_for_scope(
                source_id=source_id,
                institute_id=institute_id,
            )
            for run in missing_runs:
                fb_cases, fb_issues = _project_fallback_cases_and_issues_from_legacy_run(
                    run, legacy_tracks
                )
                cases_by_run[run["id"]].extend(fb_cases)
                issues_by_run[run["id"]].extend(fb_issues)

        # 按调用方权限（机构/科室/医生）统一收窄每一天的冻结快照，杜绝越权泄露；多机构同日合并汇总
        official_by_date: dict[str, dict[str, Any]] = {}
        scoped_cases_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
        scoped_issues_by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
        dates_with_expanded_issues: set[str] = set()
        for run in official_runs:
            d = _safe_str(run.get("qc_date"))[:10]
            if not d:
                continue
            rid = run["id"]
            if d not in official_by_date:
                official_by_date[d] = run
            if rid in runs_with_stored_snapshots or bool(issues_by_run.get(rid)):
                dates_with_expanded_issues.add(d)
            day_cases = [c for c in cases_by_run.get(rid, []) if scope_filter(c)]
            day_issues = [i for i in issues_by_run.get(rid, []) if scope_filter(i)]
            scoped_cases_by_date[d].extend(day_cases)
            scoped_issues_by_date[d].extend(day_issues)

        latest_scheduled_date = next(
            (
                d
                for d in sorted(official_by_date.keys(), reverse=True)
                if _safe_str(official_by_date[d].get("trigger_mode")).lower() == "scheduled"
            ),
            None,
        )

        return {
            "official_by_date": official_by_date,
            "representatives_by_id": {run["id"]: run for run in official_runs},
            "annotated_tasks": annotated_tasks,
            "cases_by_date": dict(scoped_cases_by_date),
            "issues_by_date": dict(scoped_issues_by_date),
            "dates_with_expanded_issues": dates_with_expanded_issues,
            "available_dates": sorted(official_by_date.keys(), reverse=True),
            "latest_scheduled_date": latest_scheduled_date,
        }

    def _filter_cohort_and_dimension(
        self,
        cases: Sequence[Mapping[str, Any]],
        issues: Sequence[Mapping[str, Any]],
        *,
        cohort_mode: str,
        department: Optional[str] = None,
        doctor: Optional[str] = None,
        rule_id: Optional[str] = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        want_trial = _safe_str(cohort_mode, default="formal").lower() == "trial"

        def _match_case(row: Mapping[str, Any]) -> bool:
            if bool(row.get("is_trial")) != want_trial:
                return False
            if department:
                if department == UNVERIFIED_ATTRIBUTION_KEY:
                    if row.get("department_verified") and _safe_str(row.get("department")):
                        return False
                else:
                    if not row.get("department_verified") or _normalize_dept(row.get("department")) != _normalize_dept(department):
                        return False
            if doctor:
                if doctor == UNVERIFIED_ATTRIBUTION_KEY:
                    if row.get("doctor_verified") and _safe_str(row.get("attending_doctor")):
                        return False
                else:
                    if not row.get("doctor_verified") or _safe_str(row.get("attending_doctor")) != _safe_str(doctor):
                        return False
            return True

        filtered_cases = [dict(c) for c in cases if _match_case(c)]
        filtered_issues = [
            dict(i)
            for i in issues
            if _match_case(i)
            and (not rule_id or _safe_str(i.get("rule_id")).upper() == _safe_str(rule_id).upper())
        ]
        return filtered_cases, filtered_issues

    def _compute_single_day_metrics(
        self,
        qc_date: str,
        cases: Sequence[Mapping[str, Any]],
        issues: Sequence[Mapping[str, Any]],
        *,
        restricted_viewer: bool,
        rule_id: Optional[str] = None,
        allow_case_count_fallback: bool = True,
    ) -> dict[str, Any]:
        inpatient_cases = len(cases)
        should_qc_list = [c for c in cases if bool(c.get("should_qc", True))]
        should_qc_cases = len(should_qc_list)
        completed_cases = sum(1 for c in should_qc_list if _safe_str(c.get("qc_execution_status")) == "completed")
        partial_completed_cases = sum(1 for c in should_qc_list if _safe_str(c.get("qc_execution_status")) == "partial_failed")
        failed_cases = sum(1 for c in should_qc_list if _safe_str(c.get("qc_execution_status")) == "failed")
        not_run_cases = sum(1 for c in should_qc_list if _safe_str(c.get("qc_execution_status")) in {"not_run", "blocked", ""})
        effective_evaluated_cases = completed_cases + partial_completed_cases

        confirmed_issues_list = [i for i in issues if _is_confirmed_s02_issue(i)]
        new_issues_list = [i for i in issues if _is_new_s02_issue(i)]
        persisting_issues_list = [i for i in issues if _is_persisting_s02_issue(i)]
        rectified_issues_list = [i for i in issues if _is_rectified_issue(i)]
        unverifiable_issues_list = [i for i in issues if _is_unverifiable_issue(i)]

        effective_case_keys = {
            _case_key(c)
            for c in should_qc_list
            if _safe_str(c.get("qc_execution_status")) in {"completed", "partial_failed"}
        }
        issue_case_keys = {_case_key(i) for i in confirmed_issues_list}
        # 仅在未指定单规则筛选且确属未展开 issue 明细的旧快照时，才允许回退病例级全规则问题计数；
        # 严禁在单规则下钻时用病例全规则 confirmed_issue_count 污染单规则问题病历数。
        normalized_rule_id = _safe_str(rule_id).upper()
        if allow_case_count_fallback and not normalized_rule_id:
            for c in should_qc_list:
                if (
                    _case_key(c) in effective_case_keys
                    and int(c.get("confirmed_issue_count") or 0) > 0
                ):
                    issue_case_keys.add(_case_key(c))
        confirmed_issue_cases = len(issue_case_keys & effective_case_keys)

        confirmed_issue_total = len(confirmed_issues_list)
        today_new_issues = len(new_issues_list)
        persisting_issues = len(persisting_issues_list)
        today_rectified_issues = len(rectified_issues_list)
        unverifiable_issues = 0 if restricted_viewer else len(unverifiable_issues_list)

        reviewable_issues = today_rectified_issues + persisting_issues
        rectification_rate = _safe_rate(today_rectified_issues, reviewable_issues)

        unverifiable_by_cause: dict[str, int] = defaultdict(int)
        if not restricted_viewer:
            for item in unverifiable_issues_list:
                cause = _safe_str(item.get("unverifiable_cause"), default="other").lower()
                if cause not in UNVERIFIABLE_CAUSE_LABELS:
                    cause = "other"
                unverifiable_by_cause[cause] += 1

        # 汇总七态规则评价分布（单规则下钻时按该规则 rule_outcomes 精准聚合，绝不混入其他规则计数）
        if normalized_rule_id:
            seven_state_totals = {
                "S01_compliant": 0,
                "S02_confirmed_defect": 0,
                "S03_not_applicable": 0,
                "S04_data_gap": 0,
                "S05_manual_review": 0,
                "S06_not_due": 0,
                "S07_technical_error": 0,
                "not_executed": 0,
            }
            for c in should_qc_list:
                for outcome in c.get("rule_outcomes") or []:
                    if not isinstance(outcome, Mapping):
                        continue
                    if _safe_str(outcome.get("rule_id")).upper() != normalized_rule_id:
                        continue
                    bcode = _safe_str(outcome.get("business_status_code")).upper()
                    st = _safe_str(outcome.get("status")).lower()
                    if bcode == "S01" or st == "compliant":
                        seven_state_totals["S01_compliant"] += 1
                    elif bcode == "S02" or st == "non_compliant":
                        seven_state_totals["S02_confirmed_defect"] += 1
                    elif bcode == "S03" or st == "not_applicable":
                        seven_state_totals["S03_not_applicable"] += 1
                    elif not restricted_viewer and (bcode == "S04" or st == "data_gap"):
                        seven_state_totals["S04_data_gap"] += 1
                    elif not restricted_viewer and (bcode == "S05" or st in {"uncertain", "needs_manual_review"}):
                        seven_state_totals["S05_manual_review"] += 1
                    elif bcode == "S06" or st == "evaluation_window_not_mature":
                        seven_state_totals["S06_not_due"] += 1
                    elif not restricted_viewer and (bcode == "S07" or st in {"technical_error", "failed"}):
                        seven_state_totals["S07_technical_error"] += 1
                    elif not restricted_viewer and st == "not_executed":
                        seven_state_totals["not_executed"] += 1
        else:
            seven_state_totals = {
                "S01_compliant": sum(int(c.get("compliant_rule_count") or 0) for c in should_qc_list),
                "S02_confirmed_defect": sum(int(c.get("confirmed_issue_rule_count") or 0) for c in should_qc_list),
                "S03_not_applicable": sum(int(c.get("not_applicable_rule_count") or 0) for c in should_qc_list),
                "S04_data_gap": 0 if restricted_viewer else sum(int(c.get("data_gap_rule_count") or 0) for c in should_qc_list),
                "S05_manual_review": 0 if restricted_viewer else sum(int(c.get("manual_review_rule_count") or 0) for c in should_qc_list),
                "S06_not_due": sum(int(c.get("not_due_rule_count") or 0) for c in should_qc_list),
                "S07_technical_error": 0 if restricted_viewer else sum(int(c.get("technical_error_rule_count") or 0) for c in should_qc_list),
                "not_executed": 0 if restricted_viewer else sum(int(c.get("not_executed_rule_count") or 0) for c in should_qc_list),
            }

        seven_state_breakdown_available = bool(
            should_qc_list
            and not restricted_viewer
            and all(
                bool(c.get("rule_outcomes")) if normalized_rule_id else c.get("rule_breakdown_available", True)
                for c in should_qc_list
            )
        )
        # 受限视角隐藏部分状态，不能用脱敏后的零值反推分母。
        rule_returned_count = rule_decided_count = rule_decided_rate = None
        if seven_state_breakdown_available:
            rule_returned_count = sum(n for key, n in seven_state_totals.items() if key != "not_executed")
            rule_decided_count = seven_state_totals["S01_compliant"] + seven_state_totals["S02_confirmed_defect"]
            rule_decided_rate = _safe_rate(rule_decided_count, rule_returned_count)

        return {
            "qc_date": qc_date,
            "inpatient_cases": inpatient_cases,
            "should_qc_cases": should_qc_cases,
            "completed_cases": completed_cases,
            "partial_completed_cases": 0 if restricted_viewer else partial_completed_cases,
            "failed_cases": 0 if restricted_viewer else failed_cases,
            "not_run_cases": 0 if restricted_viewer else not_run_cases,
            "effective_evaluated_cases": effective_evaluated_cases,
            "qc_coverage_rate": _safe_rate(completed_cases, should_qc_cases),
            "confirmed_issue_cases": confirmed_issue_cases,
            "confirmed_issue_case_rate": _safe_rate(confirmed_issue_cases, effective_evaluated_cases),
            "confirmed_issue_total": confirmed_issue_total,
            "today_new_issues": today_new_issues,
            "persisting_issues": persisting_issues,
            "today_rectified_issues": today_rectified_issues,
            "unverifiable_issues": unverifiable_issues,
            "reviewable_issues": reviewable_issues,
            "rectification_rate": rectification_rate,
            "unverifiable_by_cause": dict(unverifiable_by_cause),
            "rule_returned_count": rule_returned_count,
            "rule_decided_count": rule_decided_count,
            "rule_decided_rate": rule_decided_rate,
            "seven_state_totals": seven_state_totals,
            "seven_state_breakdown_available": seven_state_breakdown_available,
        }

    def _compute_range_issue_summary(
        self,
        dates_in_range: Sequence[str],
        issues_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        *,
        restricted_viewer: bool,
    ) -> dict[str, Any]:
        """按口径 #6/#7/#8/#9 严格区分每日存量、区间新增、区间去重问题数、区间整改数与可复核整改率。"""
        sorted_dates = sorted(dates_in_range)
        if not sorted_dates:
            return {
                "daily_stock_open_issues": 0,
                "avg_daily_open_issues": 0.0,
                "range_new_issues": 0,
                "range_dedup_issues": 0,
                "range_rectified_issues": 0,
                "range_reviewable_issues": 0,
                "range_unverifiable_issues": 0,
                "range_rectification_rate": None,
            }

        daily_open_counts: list[int] = []
        new_episodes: set[tuple[str, str]] = set()
        dedup_s02_episodes: set[tuple[str, str]] = set()
        followup_latest_state: dict[tuple[str, str], str] = {}

        for d in sorted_dates:
            day_issues = issues_by_date.get(d) or []
            daily_open_counts.append(sum(1 for i in day_issues if _is_confirmed_s02_issue(i)))
            for item in day_issues:
                ek = _episode_key(item)
                if _is_confirmed_s02_issue(item):
                    dedup_s02_episodes.add(ek)
                if _is_new_s02_issue(item):
                    new_episodes.add(ek)
                if _is_rectified_issue(item):
                    followup_latest_state[ek] = "rectified"
                elif _is_persisting_s02_issue(item):
                    followup_latest_state[ek] = "persisting"
                elif _is_unverifiable_issue(item):
                    followup_latest_state[ek] = "unverifiable"

        rectified_eps = sum(1 for st in followup_latest_state.values() if st == "rectified")
        persisting_eps = sum(1 for st in followup_latest_state.values() if st == "persisting")
        unverifiable_eps = (
            0
            if restricted_viewer
            else sum(1 for st in followup_latest_state.values() if st == "unverifiable")
        )
        reviewable_eps = rectified_eps + persisting_eps

        return {
            "daily_stock_open_issues": daily_open_counts[-1] if daily_open_counts else 0,
            "avg_daily_open_issues": round(sum(daily_open_counts) / len(daily_open_counts), 2),
            "range_new_issues": len(new_episodes),
            "range_dedup_issues": len(dedup_s02_episodes),
            "range_rectified_issues": rectified_eps,
            "range_reviewable_issues": reviewable_eps,
            "range_unverifiable_issues": unverifiable_eps,
            "range_rectification_rate": _safe_rate(rectified_eps, reviewable_eps),
        }

    def _compute_rule_breakdown(
        self,
        dates_in_range: Sequence[str],
        cases_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        issues_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        *,
        prev_dates: Sequence[str],
        prev_cases_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        prev_issues_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        restricted_viewer: bool,
    ) -> list[dict[str, Any]]:
        rule_master = _rule_master_index()

        def _aggregate_window(
            win_dates: Sequence[str],
            c_map: Mapping[str, Sequence[Mapping[str, Any]]],
            i_map: Mapping[str, Sequence[Mapping[str, Any]]],
        ) -> dict[str, dict[str, Any]]:
            acc: dict[str, dict[str, Any]] = {}

            def _slot(rid: str, rname: str = "", sdoc: str = "") -> dict[str, Any]:
                key = rid.upper()
                if key not in acc:
                    rm = rule_master.get(key) or {}
                    acc[key] = {
                        "rule_id": key,
                        "rule_name": rname or rm.get("qc_point") or key,
                        "qc_point": rm.get("qc_point") or rname or key,
                        "source_document": sdoc or rm.get("source_document") or "其他文书",
                        "compliant_count": 0,
                        "confirmed_defect_count": 0,
                        "not_applicable_count": 0,
                        "data_gap_count": 0,
                        "manual_review_count": 0,
                        "not_due_count": 0,
                        "technical_error_count": 0,
                        "not_executed_count": 0,
                        "affected_patients": set(),
                        "dept_defects": defaultdict(int),
                        "dept_patients": defaultdict(set),
                        "unverified_dept_defects": 0,
                        "seen_outcome_keys": set(),
                    }
                else:
                    if rname and acc[key]["rule_name"] == key:
                        acc[key]["rule_name"] = rname
                    if sdoc and acc[key]["source_document"] == "其他文书":
                        acc[key]["source_document"] = sdoc
                return acc[key]

            for d in sorted(win_dates):
                for c in c_map.get(d) or []:
                    ckey = _case_key(c)
                    dept_ok = bool(c.get("department_verified")) and bool(_safe_str(c.get("department")))
                    dept_name = _normalize_dept(c.get("department")) if dept_ok else ""
                    for outcome in c.get("rule_outcomes") or []:
                        if not isinstance(outcome, Mapping):
                            continue
                        rid = _safe_str(outcome.get("rule_id")).upper()
                        if not rid:
                            continue
                        sl = _slot(
                            rid,
                            _safe_str(outcome.get("rule_name")),
                            _safe_str(outcome.get("source_document")),
                        )
                        bcode = _safe_str(outcome.get("business_status_code")).upper()
                        st = _safe_str(outcome.get("status")).lower()
                        sl["seen_outcome_keys"].add((d, ckey, rid))
                        if bcode == "S01" or st == "compliant":
                            sl["compliant_count"] += 1
                        elif bcode == "S02" or st == "non_compliant":
                            sl["confirmed_defect_count"] += 1
                            sl["affected_patients"].add(ckey)
                            if dept_ok:
                                sl["dept_defects"][dept_name] += 1
                                sl["dept_patients"][dept_name].add(ckey)
                            else:
                                sl["unverified_dept_defects"] += 1
                        elif bcode == "S03" or st == "not_applicable":
                            sl["not_applicable_count"] += 1
                        elif bcode == "S04" or st == "data_gap":
                            sl["data_gap_count"] += 1
                        elif bcode == "S05" or st in {"uncertain", "needs_manual_review"}:
                            sl["manual_review_count"] += 1
                        elif bcode == "S06" or st == "evaluation_window_not_mature":
                            sl["not_due_count"] += 1
                        elif bcode == "S07" or st in {"technical_error", "failed"}:
                            sl["technical_error_count"] += 1
                        elif st == "not_executed":
                            sl["not_executed_count"] += 1

                # 对未写 rule_outcomes 的精简快照，用当日 S02 issue 补齐确定问题统计
                for item in i_map.get(d) or []:
                    if not _is_confirmed_s02_issue(item):
                        continue
                    rid = _safe_str(item.get("rule_id")).upper()
                    if not rid:
                        continue
                    ckey = _case_key(item)
                    sl = _slot(
                        rid,
                        _safe_str(item.get("rule_name")),
                        _safe_str(item.get("source_document")),
                    )
                    if (d, ckey, rid) in sl["seen_outcome_keys"]:
                        continue
                    sl["confirmed_defect_count"] += 1
                    sl["affected_patients"].add(ckey)
                    if bool(item.get("department_verified")) and _safe_str(item.get("department")):
                        dn = _normalize_dept(item.get("department"))
                        sl["dept_defects"][dn] += 1
                        sl["dept_patients"][dn].add(ckey)
                    else:
                        sl["unverified_dept_defects"] += 1
            return acc

        curr_acc = _aggregate_window(dates_in_range, cases_by_date, issues_by_date)
        prev_acc = _aggregate_window(prev_dates, prev_cases_by_date, prev_issues_by_date) if prev_dates else {}

        rows: list[dict[str, Any]] = []
        for rid, sl in curr_acc.items():
            applicable_evaluated = sl["compliant_count"] + sl["confirmed_defect_count"]
            defect_rate = _safe_rate(sl["confirmed_defect_count"], applicable_evaluated)

            prev_sl = prev_acc.get(rid)
            prev_defects = prev_sl["confirmed_defect_count"] if prev_sl else (0 if prev_dates else None)
            prev_eval = (
                (prev_sl["compliant_count"] + prev_sl["confirmed_defect_count"])
                if prev_sl
                else (0 if prev_dates else 0)
            )
            prev_rate = _safe_rate(prev_defects or 0, prev_eval) if prev_sl else None

            dept_dist = [
                {
                    "department": dn,
                    "confirmed_defect_count": cnt,
                    "affected_patient_count": len(sl["dept_patients"][dn]),
                    "department_verified": True,
                }
                for dn, cnt in sorted(
                    sl["dept_defects"].items(), key=lambda kv: (-kv[1], kv[0])
                )
            ]
            if sl["unverified_dept_defects"] > 0:
                dept_dist.append(
                    {
                        "department": UNVERIFIED_DEPT_LABEL,
                        "department_key": UNVERIFIED_ATTRIBUTION_KEY,
                        "confirmed_defect_count": sl["unverified_dept_defects"],
                        "affected_patient_count": 0,
                        "department_verified": False,
                    }
                )

            rows.append(
                {
                    "rule_id": rid,
                    "rule_name": sl["rule_name"],
                    "qc_point": sl["qc_point"],
                    "source_document": sl["source_document"],
                    "applicable_evaluated_count": applicable_evaluated,
                    "compliant_count": sl["compliant_count"],
                    "confirmed_defect_count": sl["confirmed_defect_count"],
                    "affected_patient_count": len(sl["affected_patients"]),
                    "defect_rate": defect_rate,
                    "not_applicable_count": sl["not_applicable_count"],
                    "data_gap_count": 0 if restricted_viewer else sl["data_gap_count"],
                    "manual_review_count": 0 if restricted_viewer else sl["manual_review_count"],
                    "not_due_count": sl["not_due_count"],
                    "technical_error_count": 0 if restricted_viewer else sl["technical_error_count"],
                    "not_executed_count": 0 if restricted_viewer else sl["not_executed_count"],
                    "department_distribution": dept_dist,
                    "prev_confirmed_defect_count": prev_defects,
                    "delta_confirmed_defect_count": _delta_val(sl["confirmed_defect_count"], prev_defects),
                    "prev_defect_rate": prev_rate,
                    "delta_defect_rate": _delta_val(defect_rate, prev_rate),
                }
            )

        rows.sort(
            key=lambda r: (
                -int(r["confirmed_defect_count"]),
                -int(r["affected_patient_count"]),
                -(float(r["defect_rate"]) if r["defect_rate"] is not None else -1.0),
                r["rule_id"],
            )
        )
        for idx, row in enumerate(rows, 1):
            row["rank"] = idx
            row["is_top10"] = idx <= 10 and int(row["confirmed_defect_count"]) > 0
        return rows

    def _compute_entity_ranking(
        self,
        *,
        entity_kind: str,  # "department" | "doctor"
        dates_in_range: Sequence[str],
        cases_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        issues_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        restricted_viewer: bool,
        rule_id: Optional[str] = None,
        dates_with_expanded_issues: Optional[set[str]] = None,
    ) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
        sorted_dates = sorted(dates_in_range)
        end_date = sorted_dates[-1] if sorted_dates else ""

        def _extract_key(row: Mapping[str, Any]) -> tuple[str, bool, str]:
            if entity_kind == "department":
                ok = bool(row.get("department_verified")) and bool(_safe_str(row.get("department")))
                name = _normalize_dept(row.get("department")) if ok else UNVERIFIED_ATTRIBUTION_KEY
                return name, ok, (name if ok else UNVERIFIED_DEPT_LABEL)
            ok = bool(row.get("doctor_verified")) and bool(_safe_str(row.get("attending_doctor")))
            name = _safe_str(row.get("attending_doctor")) if ok else UNVERIFIED_ATTRIBUTION_KEY
            return name, ok, (name if ok else UNVERIFIED_DOCTOR_LABEL)

        grouped_cases: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        grouped_issues: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        entity_depts: dict[str, set[str]] = defaultdict(set)
        verified_map: dict[str, bool] = {}
        label_map: dict[str, str] = {}

        for d in sorted_dates:
            for c in cases_by_date.get(d) or []:
                ekey, ok, lbl = _extract_key(c)
                grouped_cases[ekey][d].append(dict(c))
                verified_map[ekey] = ok
                label_map[ekey] = lbl
                if entity_kind == "doctor" and c.get("department_verified") and _safe_str(c.get("department")):
                    entity_depts[ekey].add(_normalize_dept(c.get("department")))
            for i in issues_by_date.get(d) or []:
                ekey, ok, lbl = _extract_key(i)
                grouped_issues[ekey][d].append(dict(i))
                verified_map[ekey] = ok
                label_map[ekey] = lbl
                if entity_kind == "doctor" and i.get("department_verified") and _safe_str(i.get("department")):
                    entity_depts[ekey].add(_normalize_dept(i.get("department")))

        verified_rows: list[dict[str, Any]] = []
        unverified_row: Optional[dict[str, Any]] = None

        for ekey in sorted(set(grouped_cases.keys()) | set(grouped_issues.keys())):
            c_map = grouped_cases[ekey]
            i_map = grouped_issues[ekey]

            if len(sorted_dates) == 1:
                allow_fb = not bool(rule_id) and (
                    dates_with_expanded_issues is None or end_date not in dates_with_expanded_issues
                )
                day_m = self._compute_single_day_metrics(
                    end_date,
                    c_map.get(end_date, []),
                    i_map.get(end_date, []),
                    restricted_viewer=restricted_viewer,
                    rule_id=rule_id,
                    allow_case_count_fallback=allow_fb,
                )
                qc_cases = day_m["effective_evaluated_cases"]
                inpatient_cases = day_m["inpatient_cases"]
                should_qc_cases = day_m["should_qc_cases"]
                issue_cases = day_m["confirmed_issue_cases"]
                issue_rate = day_m["confirmed_issue_case_rate"]
                confirmed_total = day_m["confirmed_issue_total"]
                dedup_total = confirmed_total
                new_cnt = day_m["today_new_issues"]
                persisting_cnt = day_m["persisting_issues"]
                rectified_cnt = day_m["today_rectified_issues"]
                reviewable_cnt = day_m["reviewable_issues"]
                unverifiable_cnt = day_m["unverifiable_issues"]
                rect_rate = day_m["rectification_rate"]
            else:
                all_eval_cases: set[tuple[str, str, str]] = set()
                all_inpatient_cases: set[tuple[str, str, str]] = set()
                all_should_qc_cases: set[tuple[str, str, str]] = set()
                all_issue_cases: set[tuple[str, str, str]] = set()
                for d in sorted_dates:
                    for c in c_map.get(d) or []:
                        ck = _case_key(c)
                        all_inpatient_cases.add(ck)
                        if bool(c.get("should_qc", True)):
                            all_should_qc_cases.add(ck)
                            if _safe_str(c.get("qc_execution_status")) in {"completed", "partial_failed"}:
                                all_eval_cases.add(ck)
                    for i in i_map.get(d) or []:
                        if _is_confirmed_s02_issue(i):
                            all_issue_cases.add(_case_key(i))
                range_m = self._compute_range_issue_summary(
                    sorted_dates, i_map, restricted_viewer=restricted_viewer
                )
                end_allow_fb = not bool(rule_id) and (
                    dates_with_expanded_issues is None or end_date not in dates_with_expanded_issues
                )
                end_day_m = self._compute_single_day_metrics(
                    end_date,
                    c_map.get(end_date, []),
                    i_map.get(end_date, []),
                    restricted_viewer=restricted_viewer,
                    rule_id=rule_id,
                    allow_case_count_fallback=end_allow_fb,
                )
                inpatient_cases = len(all_inpatient_cases)
                should_qc_cases = len(all_should_qc_cases)
                qc_cases = len(all_eval_cases)
                issue_cases = len(all_issue_cases & all_eval_cases) if all_eval_cases else len(all_issue_cases)
                issue_rate = _safe_rate(issue_cases, qc_cases)
                confirmed_total = range_m["daily_stock_open_issues"]
                dedup_total = range_m["range_dedup_issues"]
                new_cnt = range_m["range_new_issues"]
                persisting_cnt = end_day_m["persisting_issues"]
                rectified_cnt = range_m["range_rectified_issues"]
                reviewable_cnt = range_m["range_reviewable_issues"]
                unverifiable_cnt = range_m["range_unverifiable_issues"]
                rect_rate = range_m["range_rectification_rate"]

            # 高频缺陷 TOP3（供医生统计与科室速览）
            rule_counts: dict[str, int] = defaultdict(int)
            rule_names: dict[str, str] = {}
            for d in sorted_dates:
                for item in i_map.get(d) or []:
                    if _is_confirmed_s02_issue(item):
                        rid = _safe_str(item.get("rule_id")).upper()
                        rule_counts[rid] += 1
                        if rid not in rule_names:
                            rule_names[rid] = _safe_str(item.get("rule_name"), default=rid)
            top_defects = [
                {"rule_id": rid, "rule_name": rule_names.get(rid, rid), "count": cnt}
                for rid, cnt in sorted(rule_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
            ]

            row_payload: dict[str, Any] = {
                "entity_key": ekey,
                "verified": verified_map[ekey],
                "rank": None,
                "inpatient_cases": inpatient_cases,
                "should_qc_cases": should_qc_cases,
                "qc_cases": qc_cases,
                "issue_cases": issue_cases,
                "issue_rate": issue_rate,
                "confirmed_issue_total": confirmed_total,
                "range_dedup_issues": dedup_total,
                "new_issues": new_cnt,
                "persisting_issues": persisting_cnt,
                "rectified_issues": rectified_cnt,
                "reviewable_issues": reviewable_cnt,
                "unverifiable_issues": unverifiable_cnt,
                "rectification_rate": rect_rate,
                "top_defects": top_defects,
            }
            if entity_kind == "department":
                row_payload["department"] = label_map[ekey]
            else:
                row_payload["doctor"] = label_map[ekey]
                row_payload["departments"] = sorted(entity_depts.get(ekey) or set())

            if verified_map[ekey]:
                verified_rows.append(row_payload)
            else:
                unverified_row = row_payload

        verified_rows.sort(
            key=lambda r: (
                -(float(r["issue_rate"]) if r["issue_rate"] is not None else -1.0),
                -int(r["confirmed_issue_total"]),
                -int(r["issue_cases"]),
                r.get("department") or r.get("doctor") or "",
            )
        )
        for idx, row in enumerate(verified_rows, 1):
            row["rank"] = idx
        return verified_rows, unverified_row

    def _compute_aging_analysis(
        self,
        anchor_date: str,
        anchor_issues: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """按首次发现日期统计当前未整改（S02）问题的整改时长分布。"""
        open_s02 = [i for i in anchor_issues if _is_confirmed_s02_issue(i)]
        buckets: dict[str, dict[str, Any]] = {
            key: {
                "bucket": key,
                "label": label,
                "issue_count": 0,
                "patient_keys": set(),
            }
            for key, label in AGING_BUCKETS
        }
        for item in open_s02:
            first_seen = _safe_str(item.get("first_seen_date"), default=anchor_date)[:10]
            age_days = compute_age_days(first_seen, anchor_date)
            bkey = classify_aging_bucket(age_days)
            buckets[bkey]["issue_count"] += 1
            buckets[bkey]["patient_keys"].add(_case_key(item))

        total_open = len(open_s02)
        items = [
            {
                "bucket": key,
                "label": label,
                "issue_count": buckets[key]["issue_count"],
                "patient_count": len(buckets[key]["patient_keys"]),
                "ratio": _safe_rate(buckets[key]["issue_count"], total_open),
            }
            for key, label in AGING_BUCKETS
        ]
        return {
            "anchor_date": anchor_date,
            "total_open_issues": total_open,
            "buckets": items,
        }

    def _compute_trends(
        self,
        dates_in_range: Sequence[str],
        cases_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        issues_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
        top_rule_ids: Sequence[str],
        *,
        restricted_viewer: bool,
        rule_id: Optional[str] = None,
        dates_with_expanded_issues: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        daily_series: list[dict[str, Any]] = []
        rule_trend_series: dict[str, list[dict[str, Any]]] = {rid: [] for rid in top_rule_ids}
        for d in sorted(dates_in_range):
            allow_fb = not bool(rule_id) and (
                dates_with_expanded_issues is None or d not in dates_with_expanded_issues
            )
            dm = self._compute_single_day_metrics(
                d,
                cases_by_date.get(d) or [],
                issues_by_date.get(d) or [],
                restricted_viewer=restricted_viewer,
                rule_id=rule_id,
                allow_case_count_fallback=allow_fb,
            )
            daily_series.append(
                {
                    "qc_date": d,
                    "inpatient_cases": dm["inpatient_cases"],
                    "effective_evaluated_cases": dm["effective_evaluated_cases"],
                    "confirmed_issue_cases": dm["confirmed_issue_cases"],
                    "confirmed_issue_case_rate": dm["confirmed_issue_case_rate"],
                    "confirmed_issue_total": dm["confirmed_issue_total"],
                    "new_issues": dm["today_new_issues"],
                    "persisting_issues": dm["persisting_issues"],
                    "rectified_issues": dm["today_rectified_issues"],
                    "reviewable_issues": dm["reviewable_issues"],
                    "unverifiable_issues": dm["unverifiable_issues"],
                    "rectification_rate": dm["rectification_rate"],
                }
            )
            day_rule_counts: dict[str, int] = defaultdict(int)
            for item in issues_by_date.get(d) or []:
                if _is_confirmed_s02_issue(item):
                    day_rule_counts[_safe_str(item.get("rule_id")).upper()] += 1
            for rid in top_rule_ids:
                rule_trend_series[rid].append(
                    {"qc_date": d, "confirmed_defect_count": day_rule_counts.get(rid, 0)}
                )

        return {
            "daily_series": daily_series,
            "top_defect_trends": [
                {"rule_id": rid, "points": rule_trend_series[rid]} for rid in top_rule_ids
            ],
        }

    def build_analytics_dashboard(
        self,
        *,
        source_id: str,
        institute_id: Optional[str],
        scope_filter: Callable[[Mapping[str, Any]], bool],
        restricted_viewer: bool,
        preset: str = "latest",
        qc_date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        cohort_mode: str = "formal",
        department: Optional[str] = None,
        doctor: Optional[str] = None,
        rule_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """构建完整运行质控每日统计分析看板（概览+昨日对比、科室、医生、规则TOP10、趋势、整改时长）。"""
        raw = self._load_runs_and_snapshots(
            source_id=source_id,
            institute_id=institute_id,
            scope_filter=scope_filter,
            qc_date=qc_date,
            start_date=start_date,
            end_date=end_date,
        )
        start_d, end_d, resolved_preset = resolve_date_range(
            preset=preset,
            qc_date=qc_date,
            start_date=start_date,
            end_date=end_date,
            available_dates=raw["available_dates"],
            latest_scheduled_date=raw["latest_scheduled_date"],
        )
        is_multi_day = start_d < end_d
        trial_view = _safe_str(cohort_mode).lower() == "trial"
        all_dates_sorted = _cohort_dates(raw["cases_by_date"], trial=trial_view)
        dates_in_range = [d for d in all_dates_sorted if start_d <= d <= end_d]

        # 计算上一等长对比周期
        span_days = (date.fromisoformat(end_d) - date.fromisoformat(start_d)).days + 1
        prev_end_dt = date.fromisoformat(start_d) - timedelta(days=1)
        prev_start_dt = prev_end_dt - timedelta(days=span_days - 1)
        prev_start_d = prev_start_dt.isoformat()
        prev_end_d = prev_end_dt.isoformat()
        prev_dates = [d for d in all_dates_sorted if prev_start_d <= d <= prev_end_d]

        # 统计 formal vs trial 隔离总数（以锚点日 end_d 统计，明确向用户提示隔离）
        anchor_date = dates_in_range[-1] if dates_in_range else end_d
        anchor_all_cases = raw["cases_by_date"].get(anchor_date, [])
        formal_case_count = sum(1 for c in anchor_all_cases if not bool(c.get("is_trial")))
        trial_case_count = sum(1 for c in anchor_all_cases if bool(c.get("is_trial")))

        filtered_cases_by_date: dict[str, list[dict[str, Any]]] = {}
        filtered_issues_by_date: dict[str, list[dict[str, Any]]] = {}
        for d in dates_in_range:
            fc, fi = self._filter_cohort_and_dimension(
                raw["cases_by_date"].get(d, []),
                raw["issues_by_date"].get(d, []),
                cohort_mode=cohort_mode,
                department=department,
                doctor=doctor,
                rule_id=rule_id,
            )
            filtered_cases_by_date[d] = fc
            filtered_issues_by_date[d] = fi

        prev_cases_by_date: dict[str, list[dict[str, Any]]] = {}
        prev_issues_by_date: dict[str, list[dict[str, Any]]] = {}
        for d in prev_dates:
            fc, fi = self._filter_cohort_and_dimension(
                raw["cases_by_date"].get(d, []),
                raw["issues_by_date"].get(d, []),
                cohort_mode=cohort_mode,
                department=department,
                doctor=doctor,
                rule_id=rule_id,
            )
            prev_cases_by_date[d] = fc
            prev_issues_by_date[d] = fi

        # 1. 全院概览 + 昨日同口径对比
        dates_with_expanded_issues = set(raw.get("dates_with_expanded_issues") or set())
        anchor_cases = filtered_cases_by_date.get(anchor_date, [])
        anchor_issues = filtered_issues_by_date.get(anchor_date, [])
        anchor_metrics = self._compute_single_day_metrics(
            anchor_date,
            anchor_cases,
            anchor_issues,
            restricted_viewer=restricted_viewer,
            rule_id=rule_id,
            allow_case_count_fallback=(not bool(rule_id) and anchor_date not in dates_with_expanded_issues),
        )
        range_summary = self._compute_range_issue_summary(
            dates_in_range, filtered_issues_by_date, restricted_viewer=restricted_viewer
        )

        # 昨日同口径对比（以 anchor_date - 1 天为准）
        yesterday_date = (date.fromisoformat(anchor_date) - timedelta(days=1)).isoformat()
        has_yesterday = yesterday_date in all_dates_sorted
        yesterday_comparison: dict[str, Any]
        if has_yesterday:
            yc, yi = self._filter_cohort_and_dimension(
                raw["cases_by_date"].get(yesterday_date, []),
                raw["issues_by_date"].get(yesterday_date, []),
                cohort_mode=cohort_mode,
                department=department,
                doctor=doctor,
                rule_id=rule_id,
            )
            ym = self._compute_single_day_metrics(
                yesterday_date,
                yc,
                yi,
                restricted_viewer=restricted_viewer,
                rule_id=rule_id,
                allow_case_count_fallback=(not bool(rule_id) and yesterday_date not in dates_with_expanded_issues),
            )
            yesterday_comparison = {
                "has_baseline": True,
                "baseline_date": yesterday_date,
                "inpatient_cases_delta": _delta_val(anchor_metrics["inpatient_cases"], ym["inpatient_cases"]),
                "should_qc_cases_delta": _delta_val(anchor_metrics["should_qc_cases"], ym["should_qc_cases"]),
                "qc_coverage_rate_delta": _delta_val(anchor_metrics["qc_coverage_rate"], ym["qc_coverage_rate"]),
                "confirmed_issue_cases_delta": _delta_val(anchor_metrics["confirmed_issue_cases"], ym["confirmed_issue_cases"]),
                "confirmed_issue_case_rate_delta": _delta_val(anchor_metrics["confirmed_issue_case_rate"], ym["confirmed_issue_case_rate"]),
                "confirmed_issue_total_delta": _delta_val(anchor_metrics["confirmed_issue_total"], ym["confirmed_issue_total"]),
                "today_new_issues_delta": _delta_val(anchor_metrics["today_new_issues"], ym["today_new_issues"]),
                "persisting_issues_delta": _delta_val(anchor_metrics["persisting_issues"], ym["persisting_issues"]),
                "today_rectified_issues_delta": _delta_val(anchor_metrics["today_rectified_issues"], ym["today_rectified_issues"]),
                "unverifiable_issues_delta": _delta_val(anchor_metrics["unverifiable_issues"], ym["unverifiable_issues"]),
                "rectification_rate_delta": _delta_val(anchor_metrics["rectification_rate"], ym["rectification_rate"]),
                "baseline_metrics": ym,
            }
        else:
            yesterday_comparison = {
                "has_baseline": False,
                "baseline_date": yesterday_date,
                "inpatient_cases_delta": None,
                "should_qc_cases_delta": None,
                "qc_coverage_rate_delta": None,
                "confirmed_issue_cases_delta": None,
                "confirmed_issue_case_rate_delta": None,
                "confirmed_issue_total_delta": None,
                "today_new_issues_delta": None,
                "persisting_issues_delta": None,
                "today_rectified_issues_delta": None,
                "unverifiable_issues_delta": None,
                "rectification_rate_delta": None,
                "baseline_metrics": None,
            }

        overview = {
            **anchor_metrics,
            "is_multi_day": is_multi_day,
            "start_date": start_d,
            "end_date": end_d,
            "days_with_data": len(dates_in_range),
            "range_summary": range_summary,
            "yesterday_comparison": yesterday_comparison,
        }

        # 2. 科室质控统计及排名（未核实单列，绝不参与正式排名）
        departments, unverified_department = self._compute_entity_ranking(
            entity_kind="department",
            dates_in_range=dates_in_range,
            cases_by_date=filtered_cases_by_date,
            issues_by_date=filtered_issues_by_date,
            restricted_viewer=restricted_viewer,
            rule_id=rule_id,
            dates_with_expanded_issues=dates_with_expanded_issues,
        )

        # 3. 医生个人质控统计及高频缺陷（未核实单列，绝不误归责）
        doctors, unverified_doctor = self._compute_entity_ranking(
            entity_kind="doctor",
            dates_in_range=dates_in_range,
            cases_by_date=filtered_cases_by_date,
            issues_by_date=filtered_issues_by_date,
            restricted_viewer=restricted_viewer,
            rule_id=rule_id,
            dates_with_expanded_issues=dates_with_expanded_issues,
        )

        # 4. 质控规则及高频问题分析（含 TOP10、涉及科室分布、历史周期对比）
        rules = self._compute_rule_breakdown(
            dates_in_range,
            filtered_cases_by_date,
            filtered_issues_by_date,
            prev_dates=prev_dates,
            prev_cases_by_date=prev_cases_by_date,
            prev_issues_by_date=prev_issues_by_date,
            restricted_viewer=restricted_viewer,
        )
        top10_rules = [r for r in rules if r["is_top10"]][:10]

        # 5. 趋势分析（若为单日视图，自动展示截止 anchor_date 的近 7 个可用业务日趋势便于管理者看走势）
        trend_dates = dates_in_range
        if not is_multi_day and all_dates_sorted:
            up_to_anchor = [d for d in all_dates_sorted if d <= anchor_date]
            trend_dates = up_to_anchor[-7:]
        trend_cases_map: dict[str, list[dict[str, Any]]] = {}
        trend_issues_map: dict[str, list[dict[str, Any]]] = {}
        for d in trend_dates:
            if d in filtered_cases_by_date:
                trend_cases_map[d] = filtered_cases_by_date[d]
                trend_issues_map[d] = filtered_issues_by_date[d]
            else:
                tc, ti = self._filter_cohort_and_dimension(
                    raw["cases_by_date"].get(d, []),
                    raw["issues_by_date"].get(d, []),
                    cohort_mode=cohort_mode,
                    department=department,
                    doctor=doctor,
                    rule_id=rule_id,
                )
                trend_cases_map[d] = tc
                trend_issues_map[d] = ti

        trends = self._compute_trends(
            trend_dates,
            trend_cases_map,
            trend_issues_map,
            [rule_id.upper()] if rule_id else [r["rule_id"] for r in top10_rules[:5]],
            restricted_viewer=restricted_viewer,
            rule_id=rule_id,
            dates_with_expanded_issues=dates_with_expanded_issues,
        )

        # 6. 整改时长分析（基于锚点日未整改 S02 存量）
        aging = self._compute_aging_analysis(anchor_date, anchor_issues)

        # 批次溯源信息
        # 按当前可见病例确定批次归属。同日多机构时不把某一家批次号当作全院统一编号。
        anchor_ids = {
            c.get("run_id") for c in anchor_all_cases
            if bool(c.get("is_trial")) == trial_view and c.get("run_id")
        }
        anchor_run = raw["representatives_by_id"].get(next(iter(anchor_ids))) if len(anchor_ids) == 1 else None
        official_run = {} if trial_view else (anchor_run or {})
        available_departments = sorted(
            {
                _normalize_dept(c.get("department"))
                for d in dates_in_range
                for c in raw["cases_by_date"].get(d, [])
                if bool(c.get("is_trial")) == (_safe_str(cohort_mode, default="formal").lower() == "trial")
                and c.get("department_verified")
                and _safe_str(c.get("department"))
            }
        )
        available_doctors = sorted(
            {
                _safe_str(c.get("attending_doctor"))
                for d in dates_in_range
                for c in raw["cases_by_date"].get(d, [])
                if bool(c.get("is_trial")) == (_safe_str(cohort_mode, default="formal").lower() == "trial")
                and c.get("doctor_verified")
                and _safe_str(c.get("attending_doctor"))
                and (not department or _normalize_dept(c.get("department")) == _normalize_dept(department))
            }
        )

        return {
            "scope": {
                "scene": "running",
                "source_id": source_id,
                "preset": resolved_preset,
                "start_date": start_d,
                "end_date": end_d,
                "anchor_date": anchor_date,
                "comparison_period": {
                    "start_date": prev_start_d,
                    "end_date": prev_end_d,
                    "days_with_data": len(prev_dates),
                },
                "cohort_mode": "trial" if _safe_str(cohort_mode).lower() == "trial" else "formal",
                "department": department or None,
                "doctor": doctor or None,
                "rule_id": rule_id.upper() if rule_id else None,
                "evaluation_cutoff": (anchor_run or {}).get("evaluation_cutoff"),
                "data_cutoff_time": (anchor_run or {}).get("data_cutoff_time"),
                "representative_run_id": (anchor_run or {}).get("id"),
                "official_run_id": official_run.get("id"),
                "official_trigger_mode": official_run.get("trigger_mode"),
                "official_task_status": official_run.get("task_status"),
            },
            "trial_isolation": {
                "cohort_mode": "trial" if _safe_str(cohort_mode).lower() == "trial" else "formal",
                "formal_case_count": formal_case_count,
                "trial_case_count": trial_case_count,
                "excluded_from_formal_ranking": True,
                "notice": (
                    "当前处于【推定在院试评隔离视图】，未经正式验收，严禁纳入医院绩效考核与正式排名。"
                    if _safe_str(cohort_mode).lower() == "trial"
                    else f"正式统计已严格隔离 {trial_case_count} 份推定在院试评病历，试评结果不计入正式汇总与排名。"
                    if trial_case_count > 0
                    else "当前全部统计严格基于权威核验在院病历，并与终末病历质控完全隔离。"
                ),
            },
            "available_dates": raw["available_dates"],
            "available_departments": available_departments,
            "available_doctors": available_doctors,
            "overview": overview,
            "departments": departments,
            "unverified_department": unverified_department,
            "doctors": doctors,
            "unverified_doctor": unverified_doctor,
            "rules": rules,
            "top10_rules": top10_rules,
            "trends": trends,
            "aging": aging,
            "metric_definitions": METRIC_DEFINITIONS,
        }

    def build_drilldown_details(
        self,
        *,
        source_id: str,
        institute_id: Optional[str],
        scope_filter: Callable[[Mapping[str, Any]], bool],
        restricted_viewer: bool,
        preset: str = "latest",
        qc_date: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        cohort_mode: str = "formal",
        department: Optional[str] = None,
        doctor: Optional[str] = None,
        rule_id: Optional[str] = None,
        patient_id: Optional[str] = None,
        visit_id: Optional[str] = None,
        issue_state: Optional[str] = None,  # all | open | new | persisting | rectified | unverifiable
        aging_bucket: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """支持 全院 → 科室 → 医生 → 患者 → 具体质控问题 → 原文证据及整改建议 逐级下钻。"""
        raw = self._load_runs_and_snapshots(
            source_id=source_id,
            institute_id=institute_id,
            scope_filter=scope_filter,
            qc_date=qc_date,
            start_date=start_date,
            end_date=end_date,
        )
        start_d, end_d, resolved_preset = resolve_date_range(
            preset=preset,
            qc_date=qc_date,
            start_date=start_date,
            end_date=end_date,
            available_dates=raw["available_dates"],
            latest_scheduled_date=raw["latest_scheduled_date"],
        )
        trial_view = _safe_str(cohort_mode).lower() == "trial"
        all_dates_sorted = _cohort_dates(raw["cases_by_date"], trial=trial_view)
        dates_in_range = [d for d in all_dates_sorted if start_d <= d <= end_d]
        anchor_date = dates_in_range[-1] if dates_in_range else end_d

        # 按口径决定下钻明细选取规则：
        # - open / persisting / aging_bucket 下钻：基于锚点日（end_date）当前未整改 S02 存量，与概览存量/时长分桶 100% 一致；
        # - new / rectified / unverifiable / all：在区间内按问题唯一期次聚合，与区间新增/整改/暂无法复核 100% 一致。
        st_filter = _safe_str(issue_state, default="open").lower()
        target_dates = (
            [anchor_date]
            if (aging_bucket or st_filter in {"open", "persisting"}) and anchor_date in dates_in_range
            else dates_in_range
        )

        collected_issues: list[dict[str, Any]] = []
        collected_cases_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        abnormal_cases: list[dict[str, Any]] = []

        for d in target_dates:
            fc, fi = self._filter_cohort_and_dimension(
                raw["cases_by_date"].get(d, []),
                raw["issues_by_date"].get(d, []),
                cohort_mode=cohort_mode,
                department=department,
                doctor=doctor,
                rule_id=rule_id,
            )
            for c in fc:
                if patient_id and _safe_str(c.get("patient_id")) != _safe_str(patient_id):
                    continue
                if visit_id and _safe_str(c.get("visit_id")) != _safe_str(visit_id):
                    continue
                collected_cases_map[_case_key(c)] = c
                if (
                    not restricted_viewer
                    and _safe_str(c.get("qc_execution_status")) in {"partial_failed", "failed", "not_run", "blocked"}
                ):
                    abnormal_cases.append(c)
            for item in fi:
                if patient_id and _safe_str(item.get("patient_id")) != _safe_str(patient_id):
                    continue
                if visit_id and _safe_str(item.get("visit_id")) != _safe_str(visit_id):
                    continue
                if restricted_viewer and _is_unverifiable_issue(item):
                    continue
                collected_issues.append(item)

        # 按 st_filter / aging_bucket 精准筛选，并在多日区间下按期次去重（保留最新状态）
        if len(target_dates) > 1:
            by_ep: dict[tuple[str, str], dict[str, Any]] = {}
            for item in sorted(collected_issues, key=lambda x: _safe_str(x.get("qc_date"))):
                ek = _episode_key(item)
                if st_filter == "new":
                    if _is_new_s02_issue(item):
                        by_ep[ek] = item
                elif st_filter == "rectified":
                    if _is_rectified_issue(item):
                        by_ep[ek] = item
                elif st_filter == "unverifiable":
                    if _is_unverifiable_issue(item):
                        by_ep[ek] = item
                    elif _is_rectified_issue(item) or _is_persisting_s02_issue(item):
                        by_ep.pop(ek, None)
                else:
                    by_ep[ek] = item
            working_issues = list(by_ep.values())
        else:
            working_issues = list(collected_issues)

        matched_issues: list[dict[str, Any]] = []
        for item in working_issues:
            if st_filter == "open" and not _is_confirmed_s02_issue(item):
                continue
            if st_filter == "new" and not _is_new_s02_issue(item):
                continue
            if st_filter == "persisting" and not _is_persisting_s02_issue(item):
                continue
            if st_filter == "rectified" and not _is_rectified_issue(item):
                continue
            if st_filter == "unverifiable" and not _is_unverifiable_issue(item):
                continue
            first_seen = _safe_str(item.get("first_seen_date"), default=anchor_date)[:10]
            ref_date = anchor_date if st_filter in {"open", "persisting"} or aging_bucket else _safe_str(item.get("qc_date"), default=anchor_date)[:10]
            age_days = compute_age_days(first_seen, ref_date)
            bkey = classify_aging_bucket(age_days)
            if aging_bucket and bkey != aging_bucket:
                continue
            projected = {
                **item,
                "consecutive_days": max(1, int(item.get("consecutive_days") or 1)),
                "age_days": age_days,
                "aging_bucket": bkey,
                "aging_bucket_label": AGING_BUCKET_LABELS.get(bkey, ""),
                "department_display": (
                    _normalize_dept(item.get("department"))
                    if item.get("department_verified") and _safe_str(item.get("department"))
                    else UNVERIFIED_DEPT_LABEL
                ),
                "doctor_display": (
                    _safe_str(item.get("attending_doctor"))
                    if item.get("doctor_verified") and _safe_str(item.get("attending_doctor"))
                    else UNVERIFIED_DOCTOR_LABEL
                ),
                "unverifiable_cause_label": (
                    ""
                    if restricted_viewer or not _is_unverifiable_issue(item)
                    else UNVERIFIABLE_CAUSE_LABELS.get(
                        _safe_str(item.get("unverifiable_cause"), default="other").lower(),
                        UNVERIFIABLE_CAUSE_LABELS["other"],
                    )
                ),
            }
            if restricted_viewer:
                projected["reason_code"] = ""
                projected["unverifiable_cause"] = ""
            matched_issues.append(projected)

        matched_issues.sort(
            key=lambda x: (
                -int(x.get("age_days") or 0),
                _safe_str(x.get("qc_date")),
                _safe_str(x.get("visit_id")),
                _safe_str(x.get("rule_id")),
            )
        )

        # 按患者聚合便于“患者 → 具体质控问题”两级浏览
        patients_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in matched_issues:
            ck = _case_key(item)
            if ck not in patients_map:
                c = collected_cases_map.get(ck) or {}
                patients_map[ck] = {
                    "institute_id": ck[0],
                    "patient_id": ck[1],
                    "visit_id": ck[2],
                    "patient_name": _safe_str(item.get("patient_name") or c.get("patient_name")),
                    "inpat_no": _safe_str(item.get("inpat_no") or c.get("inpat_no") or ck[2]),
                    "bed_no": c.get("bed_no") if c.get("bed_reliable") else item.get("bed_no"),
                    "department": item["department_display"],
                    "department_verified": bool(item.get("department_verified")),
                    "attending_doctor": item["doctor_display"],
                    "doctor_verified": bool(item.get("doctor_verified")),
                    "roster_status": _safe_str(item.get("roster_status") or c.get("roster_status"), default="VERIFIED"),
                    "is_trial": bool(item.get("is_trial")),
                    "issue_count": 0,
                    "max_age_days": 0,
                    "rule_ids": [],
                }
            pm = patients_map[ck]
            pm["issue_count"] += 1
            pm["max_age_days"] = max(pm["max_age_days"], int(item.get("age_days") or 0))
            if item["rule_id"] not in pm["rule_ids"]:
                pm["rule_ids"].append(item["rule_id"])

        patients_list = sorted(
            patients_map.values(),
            key=lambda p: (-int(p["issue_count"]), -int(p["max_age_days"]), p["visit_id"]),
        )

        total = len(matched_issues)
        offset = max(0, (page - 1) * page_size)
        paged_issues = matched_issues[offset : offset + page_size]

        return {
            "scope": {
                "preset": resolved_preset,
                "start_date": start_d,
                "end_date": end_d,
                "anchor_date": anchor_date,
                "cohort_mode": "trial" if _safe_str(cohort_mode).lower() == "trial" else "formal",
                "department": department or None,
                "doctor": doctor or None,
                "rule_id": rule_id.upper() if rule_id else None,
                "issue_state": st_filter,
                "aging_bucket": aging_bucket or None,
            },
            "total": total,
            "page": page,
            "page_size": page_size,
            "patient_count": len(patients_list),
            "patients": patients_list,
            "items": paged_issues,
            "all_items": matched_issues,
            "abnormal_cases": abnormal_cases,
        }

    def list_task_records(
        self,
        *,
        source_id: str,
        institute_id: Optional[str],
        scope_filter: Callable[[Mapping[str, Any]], bool],
        restricted_viewer: bool,
        is_scoped_actor: Optional[bool] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        trigger_mode: Optional[str] = None,
        task_status: Optional[str] = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """查询运行病历质控任务记录（明确区分每日正式统计批次、失败重试与手动补充复查）。"""
        # 先按正式任务类型独立确定权威正式批次，再分页/合并手动补充复查，避免大量手动复查挤掉正式批次
        scheduled_runs = self._tracking.list_daily_runs(
            source_id=source_id,
            institute_id=institute_id,
            start_date=start_date,
            end_date=end_date,
            trigger_mode="scheduled",
            limit=max(limit, 200),
        )
        manual_runs = self._tracking.list_daily_runs(
            source_id=source_id,
            institute_id=institute_id,
            start_date=start_date,
            end_date=end_date,
            trigger_mode="manual",
            limit=max(limit, 120),
        )
        runs_by_id: dict[str, dict[str, Any]] = {}
        for r in (*scheduled_runs, *manual_runs):
            rid = _safe_str(r.get("id"))
            if rid and rid not in runs_by_id:
                runs_by_id[rid] = r
        all_runs = list(runs_by_id.values())
        _, annotated = select_official_daily_batches(all_runs)
        all_run_ids = [_safe_str(r.get("id")) for r in annotated if _safe_str(r.get("id"))]
        case_snaps = self._snapshots.list_case_snapshots(
            run_ids=all_run_ids,
            source_id=source_id,
            institute_id=institute_id,
        )
        cases_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
        runs_with_stored_snaps: set[str] = set()
        for c in case_snaps:
            runs_with_stored_snaps.add(c["run_id"])
            if scope_filter(c):
                cases_by_run[c["run_id"]].append(c)

        # 优先采用授权层显式传入的 is_scoped_actor；直接调用未传时兼容探测 scope_filter
        if is_scoped_actor is not None:
            scope_is_restricted = bool(is_scoped_actor)
        else:
            scope_is_restricted = not bool(
                scope_filter(
                    {
                        "institute_id": _safe_str(institute_id, default="__probe_inst__"),
                        "patient_id": "__probe_patient__",
                        "visit_id": "__probe_visit__",
                        "department": "__probe_other_dept__",
                        "attending_doctor": "__probe_other_doctor__",
                    }
                )
            )

        items: list[dict[str, Any]] = []
        for task in annotated:
            d = _safe_str(task.get("qc_date"))[:10]
            if start_date and d < start_date:
                continue
            if end_date and d > end_date:
                continue
            if trigger_mode and _safe_str(task.get("trigger_mode")).lower() != _safe_str(trigger_mode).lower():
                continue
            if task_status and _safe_str(task.get("task_status")).lower() != _safe_str(task_status).lower():
                continue

            rid = _safe_str(task.get("id"))
            scoped_cases = cases_by_run.get(rid, [])
            scope_unverifiable = False
            if rid in runs_with_stored_snaps:
                # 已有冻结快照但当前受限角色无任何授权病例时，直接跳过他人手动复查批次且不回落全院总数
                if not scoped_cases and task["batch_role"] == "supplemental":
                    continue
                formal_cases = [c for c in scoped_cases if not bool(c.get("is_trial"))]
                trial_cases = [c for c in scoped_cases if bool(c.get("is_trial"))]
                enrolled: Optional[int] = len(scoped_cases)
                completed: Optional[int] = sum(1 for c in scoped_cases if _safe_str(c.get("qc_execution_status")) == "completed")
                partial: Optional[int] = sum(1 for c in scoped_cases if _safe_str(c.get("qc_execution_status")) == "partial_failed")
                failed: Optional[int] = sum(1 for c in scoped_cases if _safe_str(c.get("qc_execution_status")) == "failed")
                issue_cases: Optional[int] = sum(1 for c in scoped_cases if int(c.get("confirmed_issue_count") or 0) > 0)
                new_cnt: Optional[int] = sum(int(c.get("new_issue_count") or 0) for c in scoped_cases)
                pers_cnt: Optional[int] = sum(int(c.get("persisting_issue_count") or 0) for c in scoped_cases)
                rect_cnt: Optional[int] = sum(int(c.get("rectified_issue_count") or 0) for c in scoped_cases)
                unver_cnt: Optional[int] = sum(int(c.get("unverifiable_issue_count") or 0) for c in scoped_cases)
            else:
                raw_snaps = (task.get("summary") or {}).get("case_snapshots") or []
                if raw_snaps:
                    scoped_raw = [c for c in raw_snaps if isinstance(c, Mapping) and scope_filter(c)]
                    if not scoped_raw and task["batch_role"] == "supplemental":
                        continue
                    formal_cases = [c for c in scoped_raw if not _legacy_case_trial(task, c)]
                    trial_cases = [c for c in scoped_raw if _legacy_case_trial(task, c)]
                    enrolled = len(scoped_raw)
                    completed = sum(1 for c in scoped_raw if _safe_str(c.get("qc_status"), default="completed") == "completed")
                    partial = sum(1 for c in scoped_raw if _safe_str(c.get("qc_status")) == "partial_failed")
                    failed = sum(1 for c in scoped_raw if _safe_str(c.get("qc_status")) == "failed")
                    issue_cases = sum(1 for c in scoped_raw if int(c.get("current_issue_count") or 0) > 0)
                    new_cnt = sum(int(c.get("new_issue_count") or 0) for c in scoped_raw)
                    pers_cnt = sum(int(c.get("persisting_issue_count") or 0) for c in scoped_raw)
                    rect_cnt = sum(int(c.get("rectified_issue_count") or 0) for c in scoped_raw)
                    unver_cnt = sum(int(c.get("unverifiable_issue_count") or 0) for c in scoped_raw)
                elif scope_is_restricted or restricted_viewer:
                    # 无逐例明细可拆分到本科室/本人范围：严禁透出全院汇总数，显式标示无法核实
                    formal_cases = []
                    trial_cases = []
                    scope_unverifiable = True
                    enrolled = None
                    completed = None
                    partial = None
                    failed = None
                    issue_cases = None
                    new_cnt = None
                    pers_cnt = None
                    rect_cnt = None
                    unver_cnt = None
                else:
                    formal_cases = []
                    trial_cases = []
                    enrolled = int(task.get("enrolled_cases") or 0)
                    completed = enrolled if _safe_str(task.get("task_status")) == "completed" else 0
                    partial = 0
                    failed = enrolled if _safe_str(task.get("task_status")) == "failed" else 0
                    issue_cases = int(task.get("confirmed_issue_cases") or 0)
                    new_cnt = int(task.get("new_issues") or 0)
                    pers_cnt = int(task.get("persisting_issues") or 0)
                    rect_cnt = int(task.get("rectified_issues") or 0)
                    unver_cnt = int(task.get("unverifiable_issues") or 0)

            # 先授权，再展示队列构成。仅可见试评病例时，不显示全院混合批次的正式信息。
            if formal_cases or trial_cases:
                task["cohort_mode"] = "formal" if formal_cases else "trial"
                if task["batch_role"] in {"official", "trial"}:
                    task.update(_daily_batch_fields(formal=bool(formal_cases), trial=bool(trial_cases)))
            if task["cohort_mode"] == "trial":
                task["official_run_id"] = None
            items.append(
                {
                    "id": rid,
                    "run_key": task.get("run_key"),
                    "batch_job_id": task.get("batch_job_id"),
                    "qc_date": d,
                    "evaluation_cutoff": task.get("evaluation_cutoff"),
                    "data_cutoff_time": task.get("data_cutoff_time"),
                    "trigger_mode": task.get("trigger_mode"),
                    "task_status": task.get("task_status"),
                    "batch_role": task["batch_role"],
                    "batch_role_label": task["batch_role_label"],
                    "included_in_official_stats": task["included_in_official_stats"],
                    "version_relation": task["version_relation"],
                    "official_run_id": task.get("official_run_id"),
                    "related_run_id": task.get("related_run_id"),
                    "is_trial": task["cohort_mode"] == "trial",
                    "cohort_mode": task["cohort_mode"],
                    "included_in_trial_stats": task["included_in_trial_stats"],
                    "scope_unverifiable": scope_unverifiable,
                    "scope_visibility_note": "该历史批次缺少逐例明细，无法拆分到当前角色权限范围核实" if scope_unverifiable else "",
                    "formal_cases": None if scope_unverifiable else len(formal_cases),
                    "trial_cases": None if scope_unverifiable else len(trial_cases),
                    "enrolled_cases": enrolled,
                    "completed_cases": completed,
                    "partial_completed_cases": None if scope_unverifiable else (0 if restricted_viewer else partial),
                    "failed_cases": None if scope_unverifiable else (0 if restricted_viewer else failed),
                    "confirmed_issue_cases": issue_cases,
                    "new_issues": new_cnt,
                    "persisting_issues": pers_cnt,
                    "rectified_issues": rect_cnt,
                    "unverifiable_issues": None if scope_unverifiable else (0 if restricted_viewer else unver_cnt),
                    "data_warnings": [] if restricted_viewer else list(task.get("data_warnings") or []),
                    "started_at": task.get("started_at"),
                    "finished_at": task.get("finished_at"),
                    "created_by": task.get("created_by"),
                }
            )

        return {
            "total": len(items),
            "official_date_count": len({r["qc_date"] for r in items if r["included_in_official_stats"]}),
            "trial_date_count": len({r["qc_date"] for r in items if r["included_in_trial_stats"]}),
            "items": items[:limit],
        }

"""查房要点分来源 7 态材料覆盖预检（对齐 PRD V1.1 §4.0.2 & AC-01）。

复用出院记录 coverage.py 的 7 态枚举与病理送检依据判定，严格按查房窗口/回放截点诚实展示各来源状态：
- 读取失败/三键越界明确标为 query_failed，绝不与“未查到”混为一谈；
- 病理表空且无送检依据时标为 unknown_coverage，严禁误标 pending_report；
- 绝不因已出院或距上次查询时间短默认展示资料齐全。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Mapping, Sequence

from ..discharge_record_gen.coverage import (
    COVERAGE_STATUS_LABELS,
    _PATHOLOGY_FORMAL_DX_IN_TEXT_RE,
    _PATHOLOGY_PENDING_RE,
    _PATHOLOGY_SAMPLING_ACTION_PATTERNS,
    _PATHOLOGY_SAMPLING_NEGATIVE_RE,
)
from .model import stamp
from .sources import COURSES, Event, LABELS, ORDERS, Row, first, parse_time

WARD_ROUND_SOURCE_ORDER: tuple[tuple[str, str], ...] = (
    ("admission_record", "入院记录/首次病程"),
    ("course_records", "日常/上级查房及病程"),
    ("lab_reports", "检验报告"),
    ("exam_reports", "影像/辅助检查"),
    ("pathology_reports", "病理报告"),
    ("inpatient_orders", "在院医嘱"),
    ("crisis_and_nursing", "危急值/抢救与护理"),
)

_ADMISSION_TABLES = frozenset({"admission_record", "first_course_record"})
_COURSE_TABLES = frozenset({*COURSES, "consultation_record", "postsurg_firstcourse_record", "handover_record", "handoff_record", "transfer_in_record"})
_LAB_TABLES = frozenset({"labtest_item_report"})
_EXAM_TABLES = frozenset({"exam_item_report"})
_PATHOLOGY_TABLES = frozenset({"pathology_exam_report"})
_ORDER_TABLES = frozenset(ORDERS)
_CRISIS_NURSING_TABLES = frozenset({"crisis_value_record", "rescue_record", "nursing_record"})
_SAMPLING_EVIDENCE_TABLES = frozenset(
    {
        *COURSES,
        "consultation_record",
        "postsurg_firstcourse_record",
        "handover_record",
        "handoff_record",
        "transfer_in_record",
        "exam_item_report",
    }
)


def _make_entry(
    source_key: str,
    label: str,
    status: str,
    *,
    count: int = 0,
    latest_time: str = "",
    basis: str = "",
) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "label": label,
        "status": status,
        "status_label": COVERAGE_STATUS_LABELS.get(status, status),
        "count": count,
        "latest_time": latest_time,
        "basis": basis,
    }


def _failed_tables_from_gaps(gaps: Sequence[str]) -> set[str]:
    failed: set[str] = set()
    gap_set = set(gaps)
    for table, label in LABELS.items():
        if f"{label}读取受限" in gap_set:
            failed.add(table)
    return failed


def _latest_event_time(matched: Sequence[Event]) -> str:
    if not matched:
        return ""
    return stamp(max(e.time for e in matched))


def _latest_row_time(rows: Sequence[Mapping[str, Any]], end: datetime, *, replay: bool) -> tuple[int, str]:
    valid_times: list[datetime] = []
    valid_count = 0
    for row in rows:
        raw_t = first(
            dict(row),
            "record_datetime",
            "document_time",
            "submit_datetime",
            "admission_datetime",
            "create_time",
            "update_time",
        )
        dt = parse_time(raw_t)
        if dt is not None:
            if (dt >= end) if replay else (dt > end):
                continue
            valid_times.append(dt)
        valid_count += 1
    latest = stamp(max(valid_times)) if valid_times else ""
    return valid_count, latest


def _has_pathology_sampling_evidence(events: Sequence[Event]) -> str:
    """仅当截点前可见文书中存在明确送检/取材动作且非否定/计划时返回依据片段。"""
    for event in events:
        if event.table not in _SAMPLING_EVIDENCE_TABLES:
            continue
        text = event.body or first(event.row, "exam_conclusion", "conclusion", "exam_impression", "impression")
        if not text:
            continue
        if _PATHOLOGY_FORMAL_DX_IN_TEXT_RE.search(text) and not _PATHOLOGY_PENDING_RE.search(text):
            continue
        for pat in _PATHOLOGY_SAMPLING_ACTION_PATTERNS:
            match = pat.search(text)
            if not match:
                continue
            snippet = text[max(0, match.start() - 12): min(len(text), match.end() + 16)].strip()
            if _PATHOLOGY_SAMPLING_NEGATIVE_RE.search(snippet):
                continue
            return f"{event.title}（{stamp(event.time)[:16].replace('T', ' ')}）：{snippet[:40]}"
    return ""


def build_ward_round_coverage(
    rows: Mapping[str, Sequence[Row]],
    events: Sequence[Event],
    *,
    gaps: Sequence[str],
    mode: Literal["live", "discharged", "replay"],
    start: datetime,
    end: datetime,
    replay: bool,
    refreshed_at: datetime,
) -> dict[str, Any]:
    """按 7 类查房相关材料源构建诚实的覆盖预检结构（兼容前端 MaterialCoverageResponse 契约）。"""
    failed_tables = _failed_tables_from_gaps(gaps)
    summary_warnings: list[str] = []
    sources: list[dict[str, Any]] = []

    def eval_event_bucket(
        source_key: str,
        label: str,
        tables: frozenset[str],
        available_tpl: str,
        missing_basis: str,
        warn_on_missing: str = "",
    ) -> dict[str, Any]:
        failed = sorted(LABELS[t] for t in tables if t in failed_tables)
        matched = [e for e in events if e.table in tables]
        if failed and not matched:
            msg = f"{'、'.join(failed)}读取失败或越界受限，无法确认该来源覆盖"
            summary_warnings.append(msg)
            return _make_entry(source_key, label, "query_failed", count=0, latest_time="", basis=msg)
        if matched:
            note = f"（其中 {'、'.join(failed)} 读取受限）" if failed else ""
            if failed:
                summary_warnings.append(f"{label}部分源表读取受限（{'、'.join(failed)}）")
            return _make_entry(
                source_key,
                label,
                "available",
                count=len(matched),
                latest_time=_latest_event_time(matched),
                basis=available_tpl.format(count=len(matched)) + note,
            )
        if warn_on_missing:
            summary_warnings.append(warn_on_missing)
        return _make_entry(source_key, label, "unknown_coverage", count=0, latest_time="", basis=missing_basis)

    for source_key, label in WARD_ROUND_SOURCE_ORDER:
        if source_key == "admission_record":
            failed = sorted(LABELS[t] for t in _ADMISSION_TABLES if t in failed_tables)
            adm_rows = list(rows.get("admission_record", ()))
            adm_count, adm_latest = _latest_row_time(adm_rows, end, replay=replay)
            fc_events = [e for e in events if e.table == "first_course_record"]
            total_count = adm_count + len(fc_events)
            latest_candidates = [t for t in (adm_latest, _latest_event_time(fc_events)) if t]
            latest_time = max(latest_candidates) if latest_candidates else ""
            if failed and total_count == 0:
                msg = f"{'、'.join(failed)}读取受限，无法确认入院记录覆盖"
                summary_warnings.append(msg)
                entry = _make_entry(source_key, label, "query_failed", count=0, latest_time="", basis=msg)
            elif total_count > 0:
                entry = _make_entry(
                    source_key,
                    label,
                    "available",
                    count=total_count,
                    latest_time=latest_time,
                    basis=f"截点前已获取有效入院记录/首次病程 {total_count} 份",
                )
            else:
                entry = _make_entry(
                    source_key,
                    label,
                    "unknown_coverage",
                    count=0,
                    latest_time="",
                    basis="未查到有效入院记录或首次病程，可能尚未提交或未同步至 CDM",
                )
        elif source_key == "course_records":
            entry = eval_event_bucket(
                source_key,
                label,
                _COURSE_TABLES,
                "截点前已获取日常/上级查房及病程记录 {count} 份",
                "未查到有效日常/上级查房病程记录，可能尚未提交或未同步至 CDM",
                warn_on_missing="未查到有效查房/病程记录，查房增量上下文覆盖未知",
            )
        elif source_key == "lab_reports":
            entry = eval_event_bucket(
                source_key,
                label,
                _LAB_TABLES,
                "截点前已获取有效检验报告条目 {count} 条（检验结果可能分批回报）",
                "未查到有效检验报告，可能未开具、待回报或未同步至 CDM",
            )
        elif source_key == "exam_reports":
            entry = eval_event_bucket(
                source_key,
                label,
                _EXAM_TABLES,
                "截点前已获取有效影像/辅助检查报告 {count} 份",
                "未查到有效影像/辅助检查报告，可能未开具、待回报或未同步至 CDM",
            )
        elif source_key == "pathology_reports":
            if "pathology_exam_report" in failed_tables:
                msg = "病理报告读取受限，无法确认是否已回报"
                summary_warnings.append(msg)
                entry = _make_entry(source_key, label, "query_failed", count=0, latest_time="", basis=msg)
            else:
                path_events = [e for e in events if e.table in _PATHOLOGY_TABLES]
                if path_events:
                    entry = _make_entry(
                        source_key,
                        label,
                        "available",
                        count=len(path_events),
                        latest_time=_latest_event_time(path_events),
                        basis=f"截点前已获取病理报告 {len(path_events)} 份",
                    )
                else:
                    sampling_basis = _has_pathology_sampling_evidence(events)
                    if sampling_basis:
                        entry = _make_entry(
                            source_key,
                            label,
                            "pending_report",
                            count=0,
                            latest_time="",
                            basis=f"见明确送检线索但暂未见正式病理报告：{sampling_basis}",
                        )
                    else:
                        entry = _make_entry(
                            source_key,
                            label,
                            "unknown_coverage",
                            count=0,
                            latest_time="",
                            basis="未查到病理报告且无明确送检线索，覆盖状态未知（不默认视为已送检）",
                        )
        elif source_key == "inpatient_orders":
            entry = eval_event_bucket(
                source_key,
                label,
                _ORDER_TABLES,
                "截点前已获取在院药品/非药品医嘱 {count} 条",
                "未查到有效在院医嘱，可能尚未开立或未同步至 CDM",
            )
        else:  # crisis_and_nursing
            entry = eval_event_bucket(
                source_key,
                label,
                _CRISIS_NURSING_TABLES,
                "截点前已获取危急值/抢救或护理记录 {count} 条",
                "未查到危急值、抢救或护理记录，覆盖状态未知（缺失不代表无异常）",
            )
        sources.append(entry)

    window_desc = f"{stamp(start)[:16].replace('T', ' ')} 至 {stamp(end)[:16].replace('T', ' ')}"
    if mode == "replay":
        mode_notice = (
            f"当前为查房前历史回放模式（窗口 {window_desc}）：已按已知可见时间严格排除该查房及后续记录；"
            "各来源按截点前实际读取结果逐项展示，缺失不代表当时无异常。"
        )
    elif mode == "discharged":
        mode_notice = (
            f"当前为已出院病例只读参考模式（窗口 {window_desc}）：各来源按实际源表核验结果逐项展示，"
            "不因已出院默认资料齐全；延迟报告或诊断修订可能存在滞后。"
        )
    else:
        mode_notice = (
            f"当前为在院查房模式（窗口 {window_desc}）：病程、检验、病理、检查与医嘱仍可能持续更新；"
            "距上次读取时间仅作查询时效提示，不代表各来源资料齐全。"
        )

    return {
        "refreshed_at": stamp(refreshed_at),
        "refresh_mode": "cdm_reread",
        "his_live_sync": {
            "enabled": False,
            "status": "pending_field_validation",
            "label": "从院内系统更新（待现场同步验证，当前仅模拟状态）",
        },
        "inpatient_mode_notice": mode_notice,
        "sources": sources,
        "summary_warnings": list(dict.fromkeys(summary_warnings)),
    }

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
from .sources import (
    COURSES,
    Event,
    LABELS,
    ORDERS,
    Row,
    first,
    is_row_inactive,
    record_event_and_visible_time,
)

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
    window_count: int = 0,
    background_count: int = 0,
    scope_type: Literal["background", "window_and_background"] = "window_and_background",
    latest_time: str = "",
    basis: str = "",
) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "label": label,
        "status": status,
        "status_label": COVERAGE_STATUS_LABELS.get(status, status),
        "count": count,
        "window_count": window_count,
        "background_count": background_count,
        "scope_type": scope_type,
        "latest_time": latest_time,
        "basis": basis,
    }


def _latest_event_time(matched: Sequence[Event]) -> str:
    if not matched:
        return ""
    return stamp(max(e.time for e in matched))


def _in_round_window(event_time: datetime, start: datetime, anchor: datetime | None) -> bool:
    if event_time < start:
        return False
    if anchor is not None and event_time == anchor:
        return False
    return True


def _visible_admission_rows(
    rows: Sequence[Mapping[str, Any]],
    start: datetime,
    end: datetime,
    *,
    anchor: datetime | None,
    replay: bool,
) -> tuple[int, int, str]:
    """按事件时间与提交/审核/修订可见时间严格判定入院记录在截点时是否可见。"""
    valid_times: list[datetime] = []
    window_count = 0
    for raw_row in rows:
        row = dict(raw_row)
        if is_row_inactive(row):
            continue
        event_dt, visible_dt = record_event_and_visible_time(
            row,
            event_fields=("record_datetime", "document_time", "record_time", "admission_datetime"),
            replay=replay,
        )
        if event_dt is None or visible_dt is None:
            continue
        if replay:
            if visible_dt >= end or event_dt >= end:
                continue
        else:
            if visible_dt > end or event_dt > end:
                continue
        valid_times.append(event_dt)
        if _in_round_window(event_dt, start, anchor):
            window_count += 1
    latest = stamp(max(valid_times)) if valid_times else ""
    return len(valid_times), window_count, latest


def _bucket_table_issues(
    tables: frozenset[str],
    table_statuses: Mapping[str, Mapping[str, Any]],
) -> tuple[list[str], list[str], list[str], bool]:
    """直接消费 load_rows_with_status 的结构化表状态，绝不反向解析中文提示文案。"""
    failed: list[str] = []
    unauthorized: list[str] = []
    not_integrated: list[str] = []
    confirmed_empty_count = 0
    for table in sorted(tables):
        meta = table_statuses.get(table)
        if not isinstance(meta, Mapping):
            continue
        st = str(meta.get("status") or "").strip()
        if st == "unauthorized":
            unauthorized.append(LABELS.get(table, table))
        elif st == "not_integrated":
            not_integrated.append(LABELS.get(table, table))
        elif st == "query_failed":
            failed.append(LABELS.get(table, table))
        elif st == "empty_confirmed" or (st == "ok" and meta.get("coverage_proven") is True and int(meta.get("count") or 0) == 0):
            confirmed_empty_count += 1
    all_empty_confirmed = bool(tables) and confirmed_empty_count == len(tables)
    return failed, unauthorized, not_integrated, all_empty_confirmed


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


def _format_window_background_basis(
    unit_name: str,
    *,
    total: int,
    window_count: int,
    background_count: int,
    suffix: str = "",
) -> str:
    if window_count > 0 and background_count > 0:
        core = f"本查房窗口新增 {window_count} {unit_name}，截点前住院背景 {background_count} {unit_name}（累计 {total} {unit_name}）"
    elif window_count > 0:
        core = f"本查房窗口新增 {window_count} {unit_name}（截点前累计 {total} {unit_name}）"
    else:
        core = f"本查房窗口无新增，截点前住院背景 {background_count} {unit_name}"
    return f"{core}{suffix}"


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
    anchor: datetime | None = None,
    table_statuses: Mapping[str, Mapping[str, Any]] | None = None,
    source_statuses: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """按 7 类查房相关材料源构建诚实的覆盖预检结构（兼容前端 MaterialCoverageResponse 契约）。"""
    del gaps  # 严格禁止通过中文提示文案反推源表状态
    t_statuses = table_statuses or {}
    s_overrides = source_statuses or {}
    summary_warnings: list[str] = []
    sources: list[dict[str, Any]] = []

    def eval_override(source_key: str, label: str, scope_type: Literal["background", "window_and_background"]) -> dict[str, Any] | None:
        raw = s_overrides.get(source_key)
        if not isinstance(raw, Mapping):
            return None
        status = str(raw.get("status") or "").strip()
        if status not in COVERAGE_STATUS_LABELS:
            return None
        basis = str(raw.get("basis") or "").strip()
        if status in ("query_failed", "unauthorized") and basis:
            summary_warnings.append(basis)
        total = int(raw.get("count") or 0)
        win = int(raw.get("window_count") or 0)
        bg = int(raw.get("background_count") if raw.get("background_count") is not None else max(0, total - win))
        return _make_entry(
            source_key,
            label,
            status,
            count=total,
            window_count=win,
            background_count=bg,
            scope_type=scope_type,
            latest_time=str(raw.get("latest_time") or "").strip(),
            basis=basis,
        )

    def eval_event_bucket(
        source_key: str,
        label: str,
        tables: frozenset[str],
        unit_name: str,
        missing_basis: str,
        *,
        suffix: str = "",
        warn_on_missing: str = "",
    ) -> dict[str, Any]:
        override = eval_override(source_key, label, "window_and_background")
        if override is not None:
            return override
        failed, unauthorized, not_integrated, all_empty_confirmed = _bucket_table_issues(tables, t_statuses)
        matched = [e for e in events if e.table in tables]
        if matched:
            win_count = sum(1 for e in matched if _in_round_window(e.time, start, anchor))
            bg_count = len(matched) - win_count
            restricted = failed + unauthorized
            note = f"（其中 {'、'.join(restricted)} 读取受限）" if restricted else ""
            if restricted:
                summary_warnings.append(f"{label}部分源表读取受限（{'、'.join(restricted)}）")
            return _make_entry(
                source_key,
                label,
                "available",
                count=len(matched),
                window_count=win_count,
                background_count=bg_count,
                scope_type="window_and_background",
                latest_time=_latest_event_time(matched),
                basis=_format_window_background_basis(
                    unit_name,
                    total=len(matched),
                    window_count=win_count,
                    background_count=bg_count,
                    suffix=suffix + note,
                ),
            )
        if unauthorized and not failed and len(unauthorized) == len(tables):
            msg = f"{'、'.join(unauthorized)}当前无来源级访问权限"
            summary_warnings.append(msg)
            return _make_entry(source_key, label, "unauthorized", basis=msg)
        if failed or unauthorized:
            names = failed + unauthorized
            msg = f"{'、'.join(names)}读取失败或越界受限，无法确认该来源覆盖"
            summary_warnings.append(msg)
            return _make_entry(source_key, label, "query_failed", basis=msg)
        if not_integrated and len(not_integrated) == len(tables):
            msg = f"{'、'.join(not_integrated)}数据源暂未接入当前临床库"
            return _make_entry(source_key, label, "not_integrated", basis=msg)
        if all_empty_confirmed:
            return _make_entry(
                source_key,
                label,
                "empty_confirmed",
                basis=f"上游已提供完整覆盖依据，确认截点前无有效{label}",
            )
        if warn_on_missing:
            summary_warnings.append(warn_on_missing)
        return _make_entry(source_key, label, "unknown_coverage", basis=missing_basis)

    for source_key, label in WARD_ROUND_SOURCE_ORDER:
        if source_key == "admission_record":
            override = eval_override(source_key, label, "background")
            if override is not None:
                entry = override
            else:
                failed, unauthorized, not_integrated, all_empty_confirmed = _bucket_table_issues(_ADMISSION_TABLES, t_statuses)
                adm_rows = list(rows.get("admission_record", ()))
                adm_count, adm_win, adm_latest = _visible_admission_rows(adm_rows, start, end, anchor=anchor, replay=replay)
                fc_events = [e for e in events if e.table == "first_course_record"]
                fc_win = sum(1 for e in fc_events if _in_round_window(e.time, start, anchor))
                total_count = adm_count + len(fc_events)
                win_count = adm_win + fc_win
                bg_count = total_count - win_count
                latest_candidates = [t for t in (adm_latest, _latest_event_time(fc_events)) if t]
                latest_time = max(latest_candidates) if latest_candidates else ""
                if total_count > 0:
                    entry = _make_entry(
                        source_key,
                        label,
                        "available",
                        count=total_count,
                        window_count=win_count,
                        background_count=bg_count,
                        scope_type="background",
                        latest_time=latest_time,
                        basis=f"截点前住院背景已获取有效入院记录/首次病程 {total_count} 份（窗口新增 {win_count} 份）",
                    )
                elif unauthorized and not failed and len(unauthorized) == len(_ADMISSION_TABLES):
                    msg = f"{'、'.join(unauthorized)}当前无来源级访问权限"
                    summary_warnings.append(msg)
                    entry = _make_entry(source_key, label, "unauthorized", scope_type="background", basis=msg)
                elif failed or unauthorized:
                    names = failed + unauthorized
                    msg = f"{'、'.join(names)}读取受限，无法确认入院记录覆盖"
                    summary_warnings.append(msg)
                    entry = _make_entry(source_key, label, "query_failed", scope_type="background", basis=msg)
                elif not_integrated and len(not_integrated) == len(_ADMISSION_TABLES):
                    entry = _make_entry(
                        source_key,
                        label,
                        "not_integrated",
                        scope_type="background",
                        basis="入院记录/首次病程数据源暂未接入当前临床库",
                    )
                elif all_empty_confirmed:
                    entry = _make_entry(
                        source_key,
                        label,
                        "empty_confirmed",
                        scope_type="background",
                        basis="上游已提供完整覆盖依据，确认截点前无有效入院记录或首次病程",
                    )
                else:
                    entry = _make_entry(
                        source_key,
                        label,
                        "unknown_coverage",
                        scope_type="background",
                        basis="截点前未查到可见入院记录或首次病程，可能尚未提交或未同步至 CDM",
                    )
        elif source_key == "course_records":
            entry = eval_event_bucket(
                source_key,
                label,
                _COURSE_TABLES,
                "份",
                "未查到有效日常/上级查房病程记录，可能尚未提交或未同步至 CDM",
                warn_on_missing="未查到有效查房/病程记录，查房增量上下文覆盖未知",
            )
        elif source_key == "lab_reports":
            entry = eval_event_bucket(
                source_key,
                label,
                _LAB_TABLES,
                "条",
                "未查到有效检验报告，可能未开具、待回报或未同步至 CDM",
                suffix="（检验结果可能分批回报）",
            )
        elif source_key == "exam_reports":
            entry = eval_event_bucket(
                source_key,
                label,
                _EXAM_TABLES,
                "份",
                "未查到有效影像/辅助检查报告，可能未开具、待回报或未同步至 CDM",
            )
        elif source_key == "pathology_reports":
            override = eval_override(source_key, label, "window_and_background")
            if override is not None:
                entry = override
            else:
                failed, unauthorized, not_integrated, all_empty_confirmed = _bucket_table_issues(_PATHOLOGY_TABLES, t_statuses)
                path_events = [e for e in events if e.table in _PATHOLOGY_TABLES]
                if path_events:
                    win_count = sum(1 for e in path_events if _in_round_window(e.time, start, anchor))
                    bg_count = len(path_events) - win_count
                    entry = _make_entry(
                        source_key,
                        label,
                        "available",
                        count=len(path_events),
                        window_count=win_count,
                        background_count=bg_count,
                        scope_type="window_and_background",
                        latest_time=_latest_event_time(path_events),
                        basis=_format_window_background_basis(
                            "份",
                            total=len(path_events),
                            window_count=win_count,
                            background_count=bg_count,
                        ),
                    )
                elif unauthorized:
                    msg = "病理报告当前无来源级访问权限"
                    summary_warnings.append(msg)
                    entry = _make_entry(source_key, label, "unauthorized", basis=msg)
                elif failed:
                    msg = "病理报告读取受限，无法确认是否已回报"
                    summary_warnings.append(msg)
                    entry = _make_entry(source_key, label, "query_failed", basis=msg)
                elif not_integrated:
                    entry = _make_entry(
                        source_key,
                        label,
                        "not_integrated",
                        basis="病理报告数据源暂未接入当前临床库",
                    )
                else:
                    sampling_basis = _has_pathology_sampling_evidence(events)
                    if sampling_basis:
                        entry = _make_entry(
                            source_key,
                            label,
                            "pending_report",
                            basis=f"见明确送检线索但暂未见正式病理报告：{sampling_basis}",
                        )
                    elif all_empty_confirmed:
                        entry = _make_entry(
                            source_key,
                            label,
                            "empty_confirmed",
                            basis="上游已提供完整覆盖依据且截点前无送检线索，确认无病理报告",
                        )
                    else:
                        entry = _make_entry(
                            source_key,
                            label,
                            "unknown_coverage",
                            basis="未查到病理报告且无明确送检线索，覆盖状态未知（不默认视为已送检）",
                        )
        elif source_key == "inpatient_orders":
            entry = eval_event_bucket(
                source_key,
                label,
                _ORDER_TABLES,
                "条",
                "未查到有效在院医嘱，可能尚未开立或未同步至 CDM",
            )
        else:  # crisis_and_nursing
            entry = eval_event_bucket(
                source_key,
                label,
                _CRISIS_NURSING_TABLES,
                "条",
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

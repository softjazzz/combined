"""LX0609 危急值规则族（06-04-01 / 06-04-02）独立执行器。

架构边界（显式主键快路径 + 兜底 LLM 语义 + Python 守硬边界）：
- 无 PL/PH 危急值、或全部危急值事件均已由 crisis_value_record 显式 report_id/test_id 解决时，0 次模型调用；
- 存在未由显式主键绑定的 PL/PH 危急值事件且报告后 24 小时内有可用病历文书
  （危急值记录/处理记录、日常病程、上级查房、首次病程、抢救记录）时，
  交由 critical_value_llm_matching 做临床语义匹配，Python 守时间因果、原文逐字命中与显式主键冲突硬边界。
"""

from __future__ import annotations

from app.services.material_review import reviewing_material, source_coverage_proven

from dataclasses import replace
from datetime import datetime, timedelta
import re
from typing import Any, Mapping, Sequence

from ..evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from ..evidence_snapshot import Luxian0609EvidenceSnapshot
from ..extended_document_critical_value import (
    CRITICAL_VALUE_RULE_IDS,
    CriticalValueDisposition,
    CriticalValueInput,
    CriticalValueItem,
    CriticalValueOutcome,
    _critical_display_flag,
    effective_disposition_elapsed_seconds,
    evaluate_critical_value_rules,
    select_critical_value_fact_refs,
)
from ..positive_evidence_admission import is_template_or_non_clinical_text, usable_documents
from ..source_manifest import QueryStatus
from .critical_value_disposition_extraction import (
    _deterministic_execution_state,
    _extract_first_disposition_from_content,
    _extract_performed_times_from_content,
)
from .critical_value_llm_matching import (
    build_critical_value_matching_chunks,
    run_critical_value_llm_matching,
)
from .family_runtime import (
    ExtendedDocumentFamilyOutcome,
    SourceRowsCache,
    build_extended_decision as _decision,
    fact_refs as _fact_refs,
    material_text as _material_text,
    resolve_evaluation_horizon,
    source_rows as _source_rows,
)
from .shared import _clean, _parse_datetime, _row_time


_COURSE_SOURCES = (
    "daily_course_record",
    "senior_course_record",
    "first_course_record",
    "rescue_record",
)
# 仅用于“无 PL/PH 检验危急值但存在孤立危急值处理专篇”的管理员可见性摘要与通知时钟提取，
# 不作为过滤或拦截普通病程/查房/抢救记录的条件。
_COURSE_HEADING = re.compile(
    r"^\s*(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?\s*)?"
    r"(?:\d{1,2}[:：]\d{2}(?:[:：]\d{2})?\s*)?危急值(?:处理|处置)记录(?=[\s:：于]|$)"
)
_NOTICE_CLOCK = re.compile(r"^\s*[:：]?\s*(?:今)?于?([01]?\d|2[0-3])[:：]([0-5]\d)\s*(?:接|电话接|床旁)")
_EXCLUDED_LAB_ORDER_STATUS = re.compile(r"取消|撤销|作废|未执行|未实施|cancel", re.I)
_LIS_COVERAGE_GAP_THRESHOLD = timedelta(hours=24)


def _lis_coverage_truncated(
    *,
    lab_master_rows: Sequence[Mapping[str, Any]],
    lab_item_rows: Sequence[Mapping[str, Any]],
    nondrug_order_rows: Sequence[Mapping[str, Any]],
) -> bool:
    """判断 LIS 同步是否在住院后段明显截断。

    当准备以“未见 PL/PH 危急值”放行 not_applicable/trigger_absent_complete 时，
    核对已同步 LIS 报告最晚时间与有效非药检验医嘱最晚时间：若存在显著晚于
    末次 LIS 报告（>24 小时）的有效检验医嘱，说明后段检验报告缺失，不能据此
    证明全住院期间无危急值，必须 fail-closed 保留 data_gap。
    """

    if not nondrug_order_rows:
        return False
    report_times = [
        dt
        for row in lab_master_rows
        if (dt := _parse_datetime(row.get("report_datetime") or row.get("report_time"))) is not None
    ]
    if not report_times:
        report_times = [
            dt
            for row in lab_item_rows
            if (dt := _parse_datetime(row.get("report_datetime") or row.get("report_time"))) is not None
        ]
    if not report_times:
        return False
    latest_report_time = max(report_times)
    cutoff = latest_report_time + _LIS_COVERAGE_GAP_THRESHOLD
    for row in nondrug_order_rows:
        order_type = _clean(
            row.get("order_type") or row.get("order_category") or row.get("order_class")
        )
        if order_type != "检验":
            continue
        if _clean(row.get("canceled_datetime")):
            continue
        status = _clean(row.get("order_status"))
        if status and _EXCLUDED_LAB_ORDER_STATUS.search(status):
            continue
        order_dt = next(
            (
                parsed
                for field in (
                    "carried_datetime",
                    "planned_start_datetime",
                    "prescribed_datetime",
                    "reviewed_datetime",
                    "start_time",
                    "order_time",
                )
                if (parsed := _parse_datetime(row.get(field))) is not None
            ),
            None,
        )
        if order_dt is not None and order_dt > cutoff:
            return True
    return False


def _critical_value_event_key(
    source_key: str,
    row: Mapping[str, Any],
) -> str | None:
    """按来源选择可跨表证明的危急值事件键，不把处置文书自身 ID 当关联键。"""

    fields = (
        ("report_id", "test_id", "document_id")
        if source_key == "labtest_item_report"
        else ("report_id", "test_id")
        if source_key == "crisis_value_record"
        else ()
    )
    for field in fields:
        value = _clean(row.get(field))
        if value:
            return f"{field}:{value}"
    return None


def _critical_value_item_from_row(row: Mapping[str, Any]) -> CriticalValueItem:
    # 报告字段共同证明同一时刻；记录时间不属于危急值报告的权威来源。
    report_times = tuple(
        _parse_datetime(row.get(key))
        for key in ("report_time", "report_datetime")
        if _clean(row.get(key))
    )
    report_time_error = (
        "authoritative_time_missing"
        if not report_times or any(value is None for value in report_times)
        else "authoritative_time_conflict"
        if len(set(report_times)) > 1
        else None
    )
    return CriticalValueItem(
        item_name=_clean(row.get("item_name") or row.get("item_code")),
        flag_values=tuple(
            _clean(row.get(key))
            for key in (
                "result_flag",
                "abnormal_flag",
                "abnormal_indicator",
                "result_status",
                "result_hint",
            )
            # 空值表示该指标未标记；整个标志字段没取到时，不能作同样推断。
            if key in row
        ),
        marker_text=_material_text(row),
        display_flag=_clean(
            row.get("result_flag")
            or row.get("abnormal_flag")
            or row.get("abnormal_indicator")
        ),
        report_time=report_times[0] if report_time_error is None else None,
        event_key=_critical_value_event_key("labtest_item_report", row),
        report_time_error=report_time_error,
    )


def _lab_event_key_profile(
    lab_item_rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, str], dict[str, dict[str, set[str]]], dict[str, set[str]]]:
    """构建检验事件唯一键别名及各事件自有主键集合，用于同时识别双键协同与双键指向冲突。"""

    field_to_events: dict[str, set[str]] = {}
    event_fields: dict[str, dict[str, set[str]]] = {}
    for row in lab_item_rows:
        canonical = _critical_value_event_key("labtest_item_report", row)
        if canonical is None:
            continue
        fields_map = event_fields.setdefault(
            canonical, {"report_id": set(), "test_id": set(), "document_id": set(), "test_no": set()}
        )
        for field in ("report_id", "test_id", "document_id"):
            value = _clean(row.get(field))
            if value:
                field_to_events.setdefault(f"{field}:{value}", set()).add(canonical)
                fields_map[field].add(value)
        test_no_val = _clean(row.get("test_no"))
        if test_no_val:
            fields_map["test_no"].add(test_no_val)
    unique_aliases = {
        alias: next(iter(canonicals))
        for alias, canonicals in field_to_events.items()
        if len(canonicals) == 1
    }
    return unique_aliases, event_fields, field_to_events


def _resolve_crisis_row_binding(
    row: Mapping[str, Any],
    *,
    lab_key_aliases: Mapping[str, str] | None = None,
    lab_event_fields: Mapping[str, Mapping[str, set[str]]] | None = None,
    field_to_events: Mapping[str, set[str]] | None = None,
) -> tuple[str | None, bool, tuple[str, ...]]:
    """解析危急值处置行对检验事件的事件键绑定及多键冲突。"""

    provided_fields = {
        field: value
        for field in ("report_id", "test_id")
        for value in (_clean(row.get(field)),)
        if value
    }
    matched_canonicals: list[str] = []
    if lab_key_aliases:
        for field, value in provided_fields.items():
            candidate = f"{field}:{value}"
            if candidate in lab_key_aliases:
                matched_canonicals.append(lab_key_aliases[candidate])

    unique_matched = tuple(dict.fromkeys(matched_canonicals))
    if len(unique_matched) > 1:
        return unique_matched[0], True, unique_matched

    if len(unique_matched) == 1:
        target_key = unique_matched[0]
        target_fields = (lab_event_fields or {}).get(target_key, {})
        conflicts: list[str] = [target_key]
        has_conflict = False
        for field, value in provided_fields.items():
            known_values = target_fields.get(field)
            if known_values:
                if value not in known_values:
                    has_conflict = True
                    if field_to_events:
                        conflicts.extend(sorted(field_to_events.get(f"{field}:{value}", ())))
            else:
                cross_event_hits = sorted(
                    ev_key
                    for ev_key, ev_map in (lab_event_fields or {}).items()
                    if ev_key != target_key
                    and any(value in ev_vals for ev_vals in ev_map.values())
                )
                if cross_event_hits:
                    has_conflict = True
                    conflicts.extend(cross_event_hits)
        if has_conflict:
            return target_key, True, tuple(dict.fromkeys(conflicts))
        return target_key, False, ()

    if field_to_events and "report_id" in provided_fields and "test_id" in provided_fields:
        rep_targets = field_to_events.get(f"report_id:{provided_fields['report_id']}", set())
        test_targets = field_to_events.get(f"test_id:{provided_fields['test_id']}", set())
        if rep_targets and test_targets and rep_targets.isdisjoint(test_targets):
            combined = tuple(dict.fromkeys((*sorted(rep_targets), *sorted(test_targets))))
            return combined[0], True, combined

    return _critical_value_event_key("crisis_value_record", row), False, ()


def _canonical_row_sort_key(
    row: Mapping[str, Any], reference: str = ""
) -> tuple[Any, ...]:
    row_dt = _row_time(row)
    report_dt = _parse_datetime(row.get("report_time") or row.get("report_datetime"))
    serialized = tuple(sorted((str(k), repr(v)) for k, v in row.items()))
    return (
        str(report_dt or ""),
        str(row_dt or ""),
        _clean(row.get("report_id")),
        _clean(row.get("test_id")),
        _clean(row.get("document_id")),
        _clean(row.get("item_name") or row.get("item_code")),
        _clean(row.get("document_title")),
        _material_text(row),
        serialized,
        reference,
    )


def _extract_doc_stamp(
    row: Mapping[str, Any],
    *,
    allow_physician_sign_fallback: bool = False,
) -> datetime | None:
    """优先取唯一有效 record_time/record_datetime；缺失时回退有效 submit_datetime/submit_time；
    对 crisis_value_record 缺失前两类时间时，受控回退至 WP-A 补投影的 physician_sign_datetime（仅作辅助书写/签字时间证据）。

    绝不再静默丢弃缺 record_time 但具备有效 submit_datetime/physician_sign_datetime 的处置记录，
    同时严格排除 last_modified_datetime 及互相矛盾的多时间戳。
    """
    stamps = {
        _parse_datetime(row[field])
        for field in ("record_time", "record_datetime")
        if _clean(row.get(field))
    }
    if stamps:
        if len(stamps) != 1:
            return None
        return next(iter(stamps))
    submit_stamps = {
        _parse_datetime(row[field])
        for field in ("submit_datetime", "submit_time")
        if _clean(row.get(field))
    }
    if submit_stamps:
        if len(submit_stamps) != 1:
            return None
        return next(iter(submit_stamps))
    if allow_physician_sign_fallback:
        sign_dt = _parse_datetime(row.get("physician_sign_datetime"))
        if sign_dt is not None:
            return sign_dt
    return None


def _extract_body_disposition_action(
    *,
    body: str,
    stamp: datetime | None,
    reported: datetime,
    event_key: str,
) -> CriticalValueDisposition | None:
    """从病程/危急值处置正文提取明确记载的实际处置时刻（严格区分实际处置时间与书写时间）。

    - 仅在正文确认已实施（非计划/未处置/纯接报）且正文明确记载有效处置时刻（>= 报告时间）时返回；
    - 明确声明首次有效处置时刻时置 is_first_disposition=True（可支持超时判定）；
    - 普通已执行处置时刻置 is_first_disposition=False（6h 内可证按时，超 6h 不猜超时）；
    - 无具体处置时刻返回 None，绝不猜测按时或超时。
    """
    if not body:
        return None
    if _deterministic_execution_state(content=body, has_structured_credential=False) != "performed":
        return None
    first_dt, first_state, _ = _extract_first_disposition_from_content(body, stamp)
    if (
        first_dt is not None
        and first_state == "confirmed"
        and effective_disposition_elapsed_seconds(first_dt, reported) is not None
    ):
        return CriticalValueDisposition(
            event_key=event_key,
            disposition_time=first_dt,
            is_first_disposition=True,
            first_disposition_state="confirmed",
        )
    perf_dt, _ = _extract_performed_times_from_content(body, stamp)
    if perf_dt is not None and effective_disposition_elapsed_seconds(perf_dt, reported) is not None:
        return CriticalValueDisposition(
            event_key=event_key,
            disposition_time=perf_dt,
            is_first_disposition=False,
            first_disposition_state=first_state if first_state == "not_first" else "unknown",
        )
    return None


def _extract_notice_clock(body: str) -> str | None:
    notice = _NOTICE_CLOCK.match(body)
    if not notice:
        return None
    return f"{int(notice[1]):02}:{notice[2]}"


async def _resolve_course_and_crisis_records(
    *,
    course_rows: Sequence[tuple[str, str, Mapping[str, Any]]],
    lab_rows: Sequence[Mapping[str, Any]],
    lab_items: Sequence[CriticalValueItem],
    llm_client: Any = None,
) -> tuple[
    dict[str, tuple[str | None, datetime | None, dict[str, str | None]]],
    dict[str, datetime],
    tuple[tuple[str, CriticalValueDisposition], ...],
    dict[str, str],
    dict[str, tuple[str, str, str]],
    frozenset[str],
    tuple[int, int, int, int, float],
]:
    """显式主键归属约束 + 全正文 LLM 医学语义核验（A01 / A02）。

    1. 显式 report_id/test_id 仅用于确认事件归属与拦截多键冲突；无正文纯结构化时间戳行走结构化路径；
    2. 凡含正文（record_content 非空且非模板）的危急值专表或病程文书，即使带有显式关联编号与书写时间，
       也一律走 LLM 医学语义核验（禁止用关联键+书写时间或简单关键词替代医学语义）；
    3. 模型调用超时、解析失败、Schema 或引文核验失败单事件记录技术异常（S07），绝不伪装成核查完成无记录。
    """
    records: dict[str, tuple[str | None, datetime | None, dict[str, str | None]]] = {}
    written_times: dict[str, datetime] = {}
    actions: list[tuple[str, CriticalValueDisposition]] = []

    aliases, fields, event_ids = _lab_event_key_profile(lab_rows)

    # 按 event_key 聚合全部有效 PL/PH 危急值事件
    events_by_key: dict[str, list[tuple[Mapping[str, Any], CriticalValueItem]]] = {}
    times: dict[str, set[datetime]] = {}
    for row, item in zip(lab_rows, lab_items):
        if item.event_key and item.report_time and not item.report_time_error and _critical_display_flag(item):
            events_by_key.setdefault(item.event_key, []).append((row, item))
            times.setdefault(item.event_key, set()).add(item.report_time)

    explicitly_bound_keys: set[str] = set()
    explicitly_conflicted_keys: set[str] = set()
    unkeyed_structured_refs: list[str] = []
    llm_doc_candidates: list[tuple[str, str, datetime, str, str, str | None, str | None]] = []
    pending_keyed_actions: dict[str, tuple[CriticalValueDisposition, ...]] = {}

    for source, ref, row in course_rows:
        if not ref:
            continue
        raw_text = _clean(row.get("record_content"))
        title = _clean(row.get("document_title"))
        heading = _COURSE_HEADING.match(raw_text)
        is_dedicated_heading = bool(heading or _COURSE_HEADING.fullmatch(title))
        body = raw_text[heading.end() :].strip() if heading else raw_text
        structured = source == "crisis_value_record"
        first = _parse_datetime(row.get("first_disposition_time")) if structured else None
        actual = _parse_datetime(row.get("disposition_time")) if structured else None
        stamp = _extract_doc_stamp(row, allow_physician_sign_fallback=structured)
        notice_clock = _extract_notice_clock(body) if (structured or is_dedicated_heading) else None
        detail: dict[str, str | None] = {"record_time": stamp.isoformat(sep=" ") if stamp else None}
        if notice_clock:
            detail["notice_clock"] = notice_clock

        identifiers = {k: _clean(row.get(k)) for k in ("test_id", "report_id") if _clean(row.get(k))}
        bound, conflict, involved = _resolve_crisis_row_binding(
            row, lab_key_aliases=aliases, lab_event_fields=fields, field_to_events=event_ids,
        )

        # 旧版结构化快照只有专表时间，沿用旧结果协议，禁止跨已知编号猜配。
        if structured and not reviewing_material("LX0609-06-04-01") and not (first or actual) and (
            "record_content" not in row or not times
        ):
            actions.append((ref, CriticalValueDisposition(
                event_key=bound, disposition_time=stamp, key_conflict=conflict, conflicting_event_keys=involved,
            )))
            if conflict:
                explicitly_conflicted_keys.update(involved)
            elif bound:
                explicitly_bound_keys.add(bound)
            continue

        if is_template_or_non_clinical_text(body) and (body or not (first or actual)):
            continue

        if identifiers:
            verified = bound in times and any(aliases.get(f"{k}:{v}") == bound for k, v in identifiers.items())
            if not verified:
                conflict = True
                involved = involved or tuple(times)
            if conflict:
                actions.append((ref, CriticalValueDisposition(
                    disposition_time=None, key_conflict=True, conflicting_event_keys=involved,
                )))
                explicitly_conflicted_keys.update(involved)
                if structured or is_dedicated_heading:
                    records[ref] = (None, stamp, detail)
                continue
            assert bound is not None
            event_times = times.get(bound, set())
            if len(event_times) == 1:
                reported = next(iter(event_times))
                structured_actions: list[CriticalValueDisposition] = []
                if structured:
                    flag = str(row.get("is_first_disposition", "")).strip().lower()
                    eff_first = first
                    if not eff_first and flag in {"true", "1", "是", "yes"}:
                        eff_first = actual or stamp
                    for instant in dict.fromkeys((eff_first, actual)):
                        if instant:
                            structured_actions.append(
                                CriticalValueDisposition(
                                    event_key=bound,
                                    disposition_time=instant,
                                    is_first_disposition=(
                                        instant == eff_first
                                        and flag not in {"false", "0", "否", "no"}
                                    ),
                                )
                            )
                # 纯无正文结构化专表记录（无临床正文可做语义核验）沿用结构化字段；
                # 仅在非材料审阅且未提供任何模型客户端的历史离线单测路径下，允许显式键结构化回退（仍拦截显式未处置正文）。
                legacy_offline_keyed = (
                    structured
                    and not reviewing_material("LX0609-06-04-01")
                    and llm_client is None
                )
                if (structured and not body) or (
                    legacy_offline_keyed
                    and _deterministic_execution_state(
                        content=body, has_structured_credential=bool(structured_actions)
                    ) != "unperformed"
                ):
                    for action_item in structured_actions:
                        actions.append((ref, action_item))
                        explicitly_bound_keys.add(bound)
                    if stamp is not None and effective_disposition_elapsed_seconds(stamp, reported) is not None:
                        detail["report_time"] = reported.isoformat(sep=" ")
                        written_times[bound] = min(written_times.get(bound, stamp), stamp)
                        explicitly_bound_keys.add(bound)
                        if body:
                            records[ref] = (bound, stamp, detail)
                    elif not structured_actions:
                        actions.append((ref, CriticalValueDisposition(
                            event_key=bound, disposition_time=stamp,
                        )))
                        explicitly_bound_keys.add(bound)
                    continue

                # A01 核心：有正文时，显式关联编号与书写时间仅证明事件归属与记录时刻，
                # 绝不能直接跳过 LLM 医学语义核验即判“已评估/已处置”。
                valid_stamp = (
                    stamp is not None
                    and effective_disposition_elapsed_seconds(stamp, reported) is not None
                )
                valid_structured_instant = next(
                    (
                        item.disposition_time
                        for item in structured_actions
                        if item.disposition_time is not None
                        and effective_disposition_elapsed_seconds(item.disposition_time, reported) is not None
                    ),
                    None,
                )
                if not valid_stamp and valid_structured_instant is None:
                    if structured and structured_actions:
                        for action_item in structured_actions:
                            actions.append((ref, action_item))
                    elif structured:
                        actions.append((ref, CriticalValueDisposition(
                            event_key=bound, disposition_time=stamp,
                        )))
                    if structured or is_dedicated_heading:
                        records[ref] = (None, stamp, detail)
                    continue
                if structured or is_dedicated_heading:
                    records[ref] = (None, stamp, detail)
                if structured_actions:
                    pending_keyed_actions[ref] = tuple(structured_actions)
                effective_candidate_stamp = stamp if valid_stamp else valid_structured_instant
                assert effective_candidate_stamp is not None
                llm_doc_candidates.append(
                    (source, ref, effective_candidate_stamp, title, raw_text, notice_clock, bound)
                )
            elif structured or is_dedicated_heading:
                records[ref] = (None, stamp, detail)
            continue

        # 无显式主键的专表行在存在多个危急值事件且无正文时不得猜配
        if structured and not body and len(times) > 1:
            actions.append((ref, CriticalValueDisposition(
                disposition_time=None, key_conflict=True, conflicting_event_keys=tuple(times),
            )))
            explicitly_conflicted_keys.update(times)
            records[ref] = (None, stamp, detail)
            continue

        # 孤立专篇危急值处理记录保留管理员可见记录（即使无 PL/PH 危急值或模型未匹配）
        if structured or is_dedicated_heading:
            records[ref] = (None, stamp, detail)
        if structured:
            unkeyed_structured_refs.append(ref)

        # 任何具备唯一有效书写时间且正文非空的病历文书均进入 LLM 候选池（含专篇、普通病程、查房、抢救）
        if stamp is not None and raw_text:
            llm_doc_candidates.append((source, ref, stamp, title, raw_text, notice_clock, None))

    # 对所有尚未由纯结构化快路径解决且无显式冲突的唯一时间事件触发 LLM 医学语义核验
    unmatched_events = [
        (ev_key, next(iter(ev_times)), events_by_key[ev_key])
        for ev_key, ev_times in sorted(times.items(), key=lambda kv: (min(kv[1]), kv[0]))
        if len(ev_times) == 1
        and ev_key not in explicitly_bound_keys
        and ev_key not in explicitly_conflicted_keys
    ]
    llm_chunks = build_critical_value_matching_chunks(
        unmatched_events=unmatched_events,
        candidate_docs=llm_doc_candidates,
    )
    llm_decisions, llm_calls, p_tok, c_tok, t_tok, api_t = await run_critical_value_llm_matching(
        llm_chunks, llm_client
    )

    event_technical_errors: dict[str, str] = {}
    event_technical_diag: dict[str, tuple[str, str, str]] = {}
    event_unverified_keys: frozenset[str] = (
        frozenset(ev.event_key for ch in llm_chunks for ev in ch.events)
        if llm_chunks and llm_client is None and reviewing_material("LX0609-06-04-01")
        else frozenset()
    )

    matched_doc_refs: set[str] = set()
    for decision in llm_decisions:
        if decision.status == "technical_error":
            reason_code = decision.error_reason_code or "model_invalid_output"
            event_technical_errors[decision.event_key] = reason_code
            event_technical_diag[decision.event_key] = (
                reason_code,
                decision.error_stage or "model_call",
                decision.validation_code,
            )
            continue
        if decision.status == "ambiguous":
            actions.append((
                "",
                CriticalValueDisposition(
                    disposition_time=None,
                    key_conflict=True,
                    conflicting_event_keys=(decision.event_key,),
                ),
            ))
            continue
        if decision.status == "matched" and decision.doc is not None and decision.report_time is not None:
            doc = decision.doc
            matched_doc_refs.add(doc.ref)
            written_times[decision.event_key] = min(
                written_times.get(decision.event_key, doc.stamp), doc.stamp
            )
            heading = _COURSE_HEADING.match(doc.raw_body)
            doc_body = doc.raw_body[heading.end() :].strip() if heading else doc.raw_body
            if doc.ref in pending_keyed_actions:
                if _deterministic_execution_state(
                    content=doc_body, has_structured_credential=True,
                ) != "unperformed":
                    for action_item in pending_keyed_actions[doc.ref]:
                        actions.append((doc.ref, action_item))
            elif doc.source_key != "crisis_value_record":
                body_action = _extract_body_disposition_action(
                    body=doc_body,
                    stamp=doc.stamp,
                    reported=decision.report_time,
                    event_key=decision.event_key,
                )
                if body_action is not None:
                    actions.append((doc.ref, body_action))
            existing = records.get(doc.ref)
            detail = (
                dict(existing[2])
                if existing is not None
                else {"record_time": doc.stamp.isoformat(sep=" ")}
            )
            if doc.notice_clock and "notice_clock" not in detail:
                detail["notice_clock"] = doc.notice_clock
            if "report_time" not in detail:
                detail["report_time"] = decision.report_time.isoformat(sep=" ")
            records[doc.ref] = (decision.event_key, doc.stamp, detail)

    has_additional_unverified_critical = any(
        (item.report_time is None or item.report_time_error is not None)
        and _critical_display_flag(item) is not None
        for item in lab_items
    )
    if len(times) > 1 or (times and has_additional_unverified_critical):
        for ref in unkeyed_structured_refs:
            if ref not in matched_doc_refs:
                actions.append((
                    ref,
                    CriticalValueDisposition(
                        event_key=None,
                        disposition_time=None,
                        key_conflict=True,
                        conflicting_event_keys=tuple(times),
                    ),
                ))

    linked = set(written_times)
    verified_actions = []
    for ref, action in actions:
        if action.key_conflict and action.conflicting_event_keys:
            keys = tuple(k for k in action.conflicting_event_keys if k in times and k not in linked)
            if not keys:
                continue
            action = replace(action, conflicting_event_keys=keys)
        verified_actions.append((ref, action))

    return (
        records,
        written_times,
        tuple(verified_actions),
        event_technical_errors,
        event_technical_diag,
        event_unverified_keys,
        (llm_calls, p_tok, c_tok, t_tok, api_t),
    )


def _critical_value_document_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    outcome: CriticalValueOutcome,
    disposition_refs: Sequence[tuple[str, CriticalValueDisposition]],
    written_refs: Sequence[str] = (),
) -> tuple[str, ...]:
    """返回危急值判定实际消费的逐行证据；评价终点不属于客户文书证据。"""

    def rows(source_key: str) -> tuple[tuple[str, Mapping[str, Any]], ...]:
        try:
            return tuple(
                (reference, dict(row))
                for reference, row in materials.document_rows(
                    source_key, snapshot=snapshot
                )
            )
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return ()

    item_rows = rows("labtest_item_report")
    if reviewing_material(outcome.rule_id):
        item_rows = tuple((ref, row) for ref, row in item_rows if usable_documents((row,))[0])
    disposition_rows = rows("crisis_value_record")
    master_rows = rows("labtest_master")
    course_rows_by_source = tuple((src, rows(src)) for src in _COURSE_SOURCES)
    selected_refs = select_critical_value_fact_refs(
        outcome=outcome,
        item_refs=tuple(
            (reference, _critical_value_item_from_row(row))
            for reference, row in item_rows
        ),
        disposition_refs=disposition_refs,
        master_refs=tuple(reference for reference, _row in master_rows),
    )
    if written_refs:
        selected_refs = tuple(dict.fromkeys((*selected_refs, *(r for r in written_refs if r))))
    # RuleDecision 的逐条引用上限为 128。大量检验的完整否定证据不能
    # 截断为前 128 行；改用已有来源快照绑定完整材料，不改变任何判定。
    if len(selected_refs) > 128:
        selected = frozenset(selected_refs)
        return _fact_refs(snapshot, tuple(
            source_key
            for source_key, source_rows in (
                ("labtest_item_report", item_rows),
                ("crisis_value_record", disposition_rows),
                ("labtest_master", master_rows),
                *course_rows_by_source,
            )
            if any(reference in selected for reference, _row in source_rows)
        ))
    return selected_refs


async def execute_critical_value_family(
    *,
    rule_ids: Sequence[str],
    evidence_snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore,
    horizon_rows: Sequence[Mapping[str, Any]],
    horizon_error: str,
    llm_client: Any = None,
    source_cache: SourceRowsCache | None = None,
) -> ExtendedDocumentFamilyOutcome:
    """执行 LX0609 危急值规则族（06-04-01 时效性 / 06-04-02 处置记录完整性）。"""

    selected = tuple(
        rule_id for rule_id in rule_ids if rule_id in CRITICAL_VALUE_RULE_IDS
    )
    if not selected:
        return ExtendedDocumentFamilyOutcome(decisions=(), display_facts=())

    (
        critical_horizon_date,
        critical_horizon_datetime,
        critical_horizon_error,
    ) = (
        resolve_evaluation_horizon(horizon_rows, horizon_error)
        if "LX0609-06-04-01" in selected
        else (None, None, None)
    )

    observation_by_source = {
        obs.source_key: obs for obs in evidence_snapshot.observations
    }

    def _query_errored(source_key: str) -> bool:
        obs = observation_by_source.get(source_key)
        return obs is not None and obs.query_state is QueryStatus.ERROR

    def _doc_ref_rows(source_key: str) -> tuple[tuple[str, Mapping[str, Any]], ...]:
        try:
            return tuple(
                (reference, dict(row))
                for reference, row in evidence_materials.document_rows(
                    source_key, snapshot=evidence_snapshot
                )
            )
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return ()

    crisis_rows, crisis_error = _source_rows(
        evidence_materials, "crisis_value_record", cache=source_cache
    )
    lab_item_rows, lab_item_error = _source_rows(
        evidence_materials, "labtest_item_report", cache=source_cache
    )
    lab_master_rows, lab_master_error = _source_rows(
        evidence_materials, "labtest_master", cache=source_cache
    )
    nondrug_order_rows: Sequence[Mapping[str, Any]] = ()
    if "inpat_nondrug_order" in observation_by_source and not _query_errored("inpat_nondrug_order"):
        nondrug_order_rows, _ = _source_rows(
            evidence_materials, "inpat_nondrug_order", cache=source_cache
        )
    lis_coverage_truncated = _lis_coverage_truncated(
        lab_master_rows=lab_master_rows,
        lab_item_rows=lab_item_rows,
        nondrug_order_rows=nondrug_order_rows,
    )

    observed = reviewing_material("LX0609-06-04-01")
    invalid_lab = ""
    if observed:
        lab_item_rows, invalid_lab = usable_documents(lab_item_rows)
    lab_item_rows = tuple(sorted(lab_item_rows, key=lambda row: _canonical_row_sort_key(row)))
    crisis_ref_rows = _doc_ref_rows("crisis_value_record")
    if not crisis_ref_rows and crisis_rows:
        crisis_ref_rows = tuple(("", dict(row)) for row in crisis_rows)
    if observed:
        crisis_ref_rows = tuple((ref, row) for ref, row in crisis_ref_rows if usable_documents((row,))[0])
    crisis_ref_rows = tuple(
        sorted(crisis_ref_rows, key=lambda pair: _canonical_row_sort_key(pair[1], pair[0]))
    )

    course_crisis_ref_rows: list[tuple[str, str, Mapping[str, Any]]] = []
    course_query_errors: list[str] = []
    course_truncated_sources: list[str] = []
    course_unavailable_sources: list[str] = []
    for course_source_key in _COURSE_SOURCES:
        if _query_errored(course_source_key):
            course_query_errors.append(course_source_key)
            continue
        try:
            source_course_rows = [
                (course_source_key, reference, dict(row))
                for reference, row in evidence_materials.document_rows(
                    course_source_key, snapshot=evidence_snapshot
                )
                if not observed or usable_documents((row,))[0]
            ]
            source_course_rows.sort(
                key=lambda item: _canonical_row_sort_key(item[2], item[1])
            )
            course_crisis_ref_rows.extend(source_course_rows)
        except EvidenceMaterialTruncated:
            course_truncated_sources.append(course_source_key)
        except EvidenceMaterialUnavailable:
            course_unavailable_sources.append(course_source_key)
            continue

    lab_items = tuple(_critical_value_item_from_row(row) for row in lab_item_rows)
    (
        records,
        written_times,
        disposition_refs,
        event_technical_errors,
        event_technical_diag,
        event_unverified_keys,
        (llm_calls, p_tok, c_tok, t_tok, api_t),
    ) = await _resolve_course_and_crisis_records(
        course_rows=[
            *course_crisis_ref_rows,
            *(("crisis_value_record", ref, row) for ref, row in crisis_ref_rows),
        ],
        lab_rows=lab_item_rows,
        lab_items=lab_items,
        llm_client=llm_client,
    )
    required_course_sources = frozenset({"daily_course_record", "senior_course_record"})
    disposition_sources = ("crisis_value_record", "daily_course_record", "senior_course_record")
    disposition_scope_complete = (
        not any(src in required_course_sources for src in course_query_errors)
        and not any(src in required_course_sources for src in course_truncated_sources)
        and not any(src in required_course_sources for src in course_unavailable_sources)
        and not crisis_error
        and (
            source_coverage_proven(evidence_materials, *disposition_sources)
            if any(reviewing_material(rid) for rid in CRITICAL_VALUE_RULE_IDS if rid in selected)
            else all(evidence_materials.permits_absence(k) for k in disposition_sources)
        )
    )
    critical_value_outcomes = {
        item.rule_id: item
        for item in evaluate_critical_value_rules(
            rule_ids=tuple(
                rule_id for rule_id in CRITICAL_VALUE_RULE_IDS if rule_id in selected
            ),
            inputs=CriticalValueInput(
                lab_item_error=lab_item_error or None,
                crisis_error=crisis_error or None,
                lab_report_count=len(lab_master_rows),
                lab_detail_count=len(lab_item_rows),
                has_crisis_record=bool(crisis_ref_rows or records),
                written_times=written_times,
                items=lab_items,
                dispositions=tuple(action for _, action in disposition_refs),
                evaluation_horizon_date=critical_horizon_date,
                evaluation_horizon_datetime=critical_horizon_datetime,
                evaluation_horizon_error=critical_horizon_error,
                disposition_scope_complete=disposition_scope_complete,
                event_technical_errors=event_technical_errors,
                event_unverified_keys=event_unverified_keys,
            ),
        )
    }

    decisions = []
    display: list[tuple[str, Mapping[str, Any]]] = []
    for rule_id in selected:
        outcome = critical_value_outcomes[rule_id]
        blocked_pending_window = (
            outcome.reason_code == "evaluation_window_not_mature"
            and bool(lab_master_error)
        )
        error_source_keys: tuple[str, ...] = ()
        if _query_errored("labtest_item_report"):
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="technical_error",
                reason_code="source_query_error",
                display_facts=None,
            )
            error_source_keys = ("labtest_item_report",)
        elif invalid_lab and not lab_item_rows and not lab_item_error:
            outcome = CriticalValueOutcome(
                rule_id=rule_id, final_state="data_gap", reason_code=invalid_lab, display_facts=None,
            )
            error_source_keys = ("labtest_item_report",)
        elif (
            _query_errored("crisis_value_record")
            and outcome.final_state not in {"compliant", "not_applicable"}
        ):
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="technical_error",
                reason_code="source_query_error",
                display_facts=None,
            )
            error_source_keys = ("crisis_value_record",)
        elif (
            reviewing_material(rule_id)
            and outcome.final_state == "not_applicable"
            and outcome.reason_code == "trigger_absent_complete"
            and lis_coverage_truncated
        ):
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="data_gap",
                reason_code="source_truncated",
                display_facts={
                    "failure_kind": "critical_value_source_unavailable",
                    "missing_source": "labtest_item_report",
                    "issue": "source_truncated",
                },
            )
            error_source_keys = ("labtest_item_report", "inpat_nondrug_order")
        elif (
            rule_id == "LX0609-06-04-01"
            and course_query_errors
            and outcome.final_state not in {"compliant", "not_applicable"}
            and outcome.reason_code != "threshold_exceeded"
        ):
            error_course_key = course_query_errors[0]
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="technical_error",
                reason_code="source_query_error",
                display_facts=None,
            )
            error_source_keys = (error_course_key,)
        elif blocked_pending_window:
            if _query_errored("labtest_master"):
                outcome = CriticalValueOutcome(
                    rule_id=rule_id,
                    final_state="technical_error",
                    reason_code="source_query_error",
                    display_facts=None,
                )
            else:
                outcome = replace(
                    outcome,
                    final_state="data_gap",
                    reason_code=lab_master_error,
                    display_facts=None,
                )
            error_source_keys = ("labtest_master",)
        elif (
            rule_id == "LX0609-06-04-01"
            and course_truncated_sources
            and outcome.final_state == "data_gap"
            and outcome.reason_code in {"source_empty", "linkage_unresolved", "candidate_scope_incomplete"}
        ):
            truncated_key = course_truncated_sources[0]
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="data_gap",
                reason_code="source_truncated",
                display_facts={
                    "failure_kind": "critical_value_source_unavailable",
                    "missing_source": truncated_key,
                    "issue": "source_truncated",
                },
            )
            error_source_keys = (truncated_key,)
        if outcome.final_state == "technical_error" and event_technical_diag:
            from ...qc_workspace.execution_failure import (
                build_model_failure_diagnostics,
                record_model_failure_diagnostics,
            )

            first_reason, first_stage, first_val_code = next(iter(event_technical_diag.values()))
            record_model_failure_diagnostics(
                evidence_snapshot.snapshot_hash,
                rule_id,
                build_model_failure_diagnostics(
                    rule_id=rule_id,
                    execution_stage=first_stage,
                    error_subtype=first_reason,
                    model_called=llm_calls > 0,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    validation_codes=(first_val_code,) if first_val_code else None,
                    executor_type="hybrid",
                    response_truncated=(first_reason == "model_output_truncated"),
                    evidence_verified=False if first_val_code == "evidence_grounding_failed" else None,
                ),
            )
        facts = outcome.display_facts
        written_refs = ()
        if records and outcome.reason_code == "required_document_missing":
            written_refs = tuple(ref for ref, (key, _, _) in records.items() if key)
        if records and outcome.final_state in {"compliant", "data_gap"}:
            written_refs = tuple(records)
            facts = {
                **(facts or {"failure_kind": "critical_value_course_only"}),
                "course_records": [detail for _, _, detail in records.values()],
            }
        if facts is not None:
            display.append((rule_id, facts))
        document_refs = (
            ()
            if outcome.final_state == "technical_error"
            else _critical_value_document_refs(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                outcome=outcome,
                disposition_refs=disposition_refs,
                written_refs=written_refs,
            )
        )
        horizon_refs = (
            _fact_refs(evidence_snapshot, ("evaluation_context.horizon",))
            if outcome.reason_code == "evaluation_window_not_mature"
            and document_refs
            and set(document_refs).issubset(evidence_snapshot.document_refs)
            and len(document_refs) < 128
            else ()
        )
        decisions.append(
            _decision(
                rule_id=rule_id,
                snapshot=evidence_snapshot,
                source_keys=(
                    error_source_keys
                    if error_source_keys
                    else ("labtest_item_report",)
                    if not document_refs and outcome.final_state == "not_applicable"
                    else ()
                ),
                document_refs=(*document_refs, *horizon_refs),
                final_state=outcome.final_state,
                reason_code=outcome.reason_code,
                affirmative_applicability=bool(horizon_refs),
            )
        )

    return ExtendedDocumentFamilyOutcome(
        decisions=tuple(decisions),
        display_facts=tuple(display),
        llm_call_count=llm_calls,
        prompt_tokens=p_tok,
        completion_tokens=c_tok,
        total_tokens=t_tok,
        api_time=api_t,
    )

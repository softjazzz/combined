"""CT/MRI 与培养报告后病程的时间来源判定（纯函数，不读库、不调模型）。

职责边界：只回答“某份病程相对报告时间能否证明在 24 小时内/之外”（仅限
06-01-04/05、06-03-03/04 报告后病程书写时限，严禁外推至手术、查房、检查、
给药、采样、死亡时间）。
- 优先使用可靠文书完成时间（record_time/record_datetime）；
- 无独立完成时间且已排除后期修订覆盖首次有效提交风险时，使用有效文书提交时间
  （submit_time/submit_datetime）作为对称评价依据：
  - 报告时间 ≤ 提交时间 ≤ 报告后 24 小时且正文确认承载本事件结果 -> in_window；
  - 提交时间 > 报告后 24 小时且已排除修订覆盖风险 -> late（对称判定超时）；
  - 存在修订覆盖风险（如 revision_status/is_revised/recalled_datetime/version_no/
    first_submit_datetime/last_modified_datetime 刷新等）-> submit_revision_risk（保守 data_gap）；
- 记录时间早于报告时间、提交时间不早于报告时间、正文确有该事件结果的文书，
  是时间冲突，既不能计入响应，也不能静默丢弃后声称未记录。
整段逐字匹配只用于“确认时间冲突/确认承载结果”；匹配不到不得据此认定未记录。

状态映射仍由 ``native_exam_lab_execution`` 负责，本模块不判定规则状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any, Callable, Mapping, Sequence

from .basic_timeliness_facts import (
    parse_authoritative_datetime,
    submit_datetime_revision_risk_issue,
)

WINDOW = timedelta(hours=24)

_REVISION_STATUS_ORIGINAL_VALUES = frozenset({
    "original",
    "initial",
    "none",
    "normal",
    "unrevised",
    "first",
    "原始",
    "首次",
    "初次",
    "未修订",
    "正常",
})
_REVISION_STATUS_RISK_RE = re.compile(
    r"(?:修订|修改|重提|撤回|退回|更正|补录|覆写|覆盖|作废|草稿|暂存|"
    r"revised|modified|amended|updated|resubmitted|recalled|overwritten)",
    re.IGNORECASE,
)
_AMENDMENT_MARKER_FIELDS = (
    "amend_datetime",
    "amended_datetime",
    "modify_reason",
    "revision_reason",
)


def has_submit_revision_risk(
    row: Mapping[str, Any],
    *,
    submit_dt: datetime,
) -> bool:
    """判断仅依赖 submit_datetime 时是否存在后期修订覆盖首次有效提交的风险。"""
    if submit_datetime_revision_risk_issue(row, submit_dt=submit_dt):
        return True
    for field in ("revision_status", "revision_state"):
        raw = str(row.get(field) or "").strip()
        if raw and raw.lower() not in _REVISION_STATUS_ORIGINAL_VALUES:
            if _REVISION_STATUS_RISK_RE.search(raw) or raw.lower() not in {"0", "false", "no", "否"}:
                return True
    for field in _AMENDMENT_MARKER_FIELDS:
        if str(row.get(field) or "").strip():
            return True
    last_mod = parse_authoritative_datetime(
        row.get("last_modified_datetime") or row.get("last_modified_time")
    )
    if last_mod is not None and last_mod == submit_dt:
        created_dt = parse_authoritative_datetime(
            row.get("create_datetime")
            or row.get("created_datetime")
            or row.get("created_at")
        )
        if created_dt is not None and (submit_dt - created_dt) > timedelta(hours=1):
            return True
    return False

# 同一事件结果文本的最小可核验长度（整段逐字复述）。复查报告常与既往报告共用
# 单句（如“主动脉壁钙化”），逐句匹配会把前次检查的复述误认作本次结果，
# 因此只接受整段结果文本；过短的结果无法唯一确认归属，不据此认定。
# 这是文本一致性判据，不是时间容差。
_MIN_RESULT_CHARS = 10


def _normalize(value: Any) -> str:
    return re.sub(r"[\s，,。；;：:、]+", "", str(value or ""))


def course_restates_event_result(result_texts: Sequence[str], course_text: str) -> bool:
    """病程正文是否逐字包含该事件的某一整段报告结果文本。"""

    text = _normalize(course_text)
    if not text:
        return False
    return any(
        len(whole) >= _MIN_RESULT_CHARS and whole in text
        for whole in (_normalize(raw) for raw in result_texts)
    )


# 每个事件最多额外开放的“记录时间早于报告、提交时间不早于报告”候选病程数。
# 取提交时间最接近报告者，避免补交滞后很常见的病程把模型上下文撑爆。
MAX_TIME_CONFLICT_CANDIDATES = 4


def is_time_conflict_candidate(
    record: datetime | None, submit: datetime | None, report_time: datetime
) -> bool:
    return (
        record is not None
        and submit is not None
        and record < report_time
        and submit >= report_time
    )


def limit_conflict_candidates(
    candidates: Sequence[tuple[str, datetime]],
) -> tuple[str, ...]:
    """candidates: (引用, 提交时间)。按提交时间升序取前 N 个，稳定且确定。"""

    ordered = sorted(candidates, key=lambda item: (item[1], item[0]))
    return tuple(ref for ref, _ in ordered[:MAX_TIME_CONFLICT_CANDIDATES])


@dataclass(frozen=True)
class CourseResponse:
    ref: str
    basis: str  # record | submit | none
    effective: datetime | None
    kind: str  # in_window | late | before | conflict | unknown
    interval: timedelta | None


def has_time_sources(projection: Any) -> bool:
    """旧式手工构造的投影没有记录/提交时间拆分，按旧语义处理。"""

    return (
        getattr(projection, "course_record_times", None) is not None
        and getattr(projection, "course_submit_times", None) is not None
    )


def assess_course_response(
    *,
    ref: str,
    projection: Any,
    report_time: datetime,
    result_texts: Sequence[str],
    course_text: str | None = None,
    carries_result: Callable[[str], bool] | None = None,
) -> CourseResponse:
    """kind：in_window | late | before | conflict | unreconciled | submit_unconfirmed | submit_revision_risk | unknown。

    - conflict：记录时间早于报告、提交时间不早于报告，且正文整段逐字含本事件结果（已确认），
      或单份文书内部时间字段自相冲突，或无记录时间且提交早于报告但正文逐字含报告结果；
    - unreconciled：记录早于报告且提交不早于报告，但未能逐字确认，只是无法对账，不能据此认定未记录；
    - submit_unconfirmed：仅有提交时间且在 24 小时内，但正文未确认承载本事件结果，
      不能自动证明已及时记录；
    - submit_revision_risk：仅有提交时间且存在后期修订覆盖首次有效提交的风险，保守按资料不足处理。
    """

    conflict_refs = getattr(projection, "course_time_conflict_refs", None) or ()
    if ref in conflict_refs:
        return CourseResponse(ref, "none", None, "conflict", None)
    effective = projection.course_times.get(ref)
    if not has_time_sources(projection):
        if effective is None:
            return CourseResponse(ref, "none", None, "unknown", None)
        interval = effective - report_time
        kind = "before" if interval < timedelta(0) else "in_window" if interval <= WINDOW else "late"
        return CourseResponse(ref, "record", effective, kind, interval)
    record = projection.course_record_times.get(ref)
    submit = projection.course_submit_times.get(ref)
    text = course_text if course_text is not None else (projection.course_texts or {}).get(ref, "")
    if record is not None:
        interval = record - report_time
        if interval >= timedelta(0):
            kind = "in_window" if interval <= WINDOW else "late"
            return CourseResponse(ref, "record", record, kind, interval)
        if is_time_conflict_candidate(record, submit, report_time):
            kind = (
                "conflict"
                if course_restates_event_result(result_texts, text)
                else "unreconciled"
            )
            return CourseResponse(ref, "record", record, kind, interval)
        return CourseResponse(ref, "record", record, "before", interval)
    if submit is not None:
        interval = submit - report_time
        if interval < timedelta(0):
            if course_restates_event_result(result_texts, text):
                return CourseResponse(ref, "submit", submit, "conflict", interval)
            return CourseResponse(ref, "submit", submit, "before", interval)
        revision_risk_refs = getattr(projection, "course_submit_revision_risk_refs", None) or ()
        if ref in revision_risk_refs:
            return CourseResponse(ref, "submit", submit, "submit_revision_risk", interval)
        if interval > WINDOW:
            return CourseResponse(ref, "submit", submit, "late", interval)
        carries = course_restates_event_result(result_texts, text) or bool(
            carries_result is not None and carries_result(text)
        )
        return CourseResponse(
            ref, "submit", submit, "in_window" if carries else "submit_unconfirmed", interval
        )
    return CourseResponse(ref, "none", None, "unknown", None)


def assess_fact_responses(
    *,
    projection: Any,
    event: Any,
    refs: Sequence[str],
    carries_result: Callable[[Any, str], bool] | None = None,
) -> tuple[CourseResponse, ...]:
    if event is None or event.report_time is None:
        return ()
    return tuple(
        assess_course_response(
            ref=ref,
            projection=projection,
            report_time=event.report_time,
            result_texts=event.result_texts,
            carries_result=(
                (lambda text: carries_result(event, text)) if carries_result else None
            ),
        )
        for ref in refs
    )


def scan_unplaced_time_state(*, projection: Any, event: Any) -> str | None:
    """在“未记录/仅报告前病程”或“超时判定”前，检查全部候选病程正文。

    被时间筛选排除的文书不能当作“全部病程均无记录”的依据：
    - ``record_time_conflict``：存在记录时间早于报告、提交时间不早于报告且正文含该结果的文书，
      或存在单文书内部时间字段自相冲突、无记录时间但提交早于报告却含报告结果的文书；
    - ``submit_only``：存在无记录时间、正文含该结果，且缺失全部时间或存在后期修订覆盖首次提交
      风险（无法确认首次提交是否落在 24h 内）的文书；已排除修订风险且明确 >24h 提交的文书
      按方案 B 对称口径属于明确超时，不再阻断超时/未及时记录判定。
    """

    candidates = getattr(projection, "course_candidates", None)
    if (
        candidates is None
        or event is None
        or event.report_time is None
        or not event.result_texts
    ):
        return None
    revision_risk_refs = getattr(projection, "course_submit_revision_risk_refs", None) or ()
    conflict_refs = getattr(projection, "course_time_conflict_refs", None) or ()
    state: str | None = None
    for ref, (text, record, submit) in candidates.items():
        if not course_restates_event_result(event.result_texts, text):
            continue
        if ref in conflict_refs:
            return "record_time_conflict"
        if record is not None:
            if record < event.report_time and submit is not None and submit >= event.report_time:
                return "record_time_conflict"
            continue
        if submit is None:
            state = state or "submit_only"
            continue
        interval = submit - event.report_time
        if interval < timedelta(0):
            return "record_time_conflict"
        if ref in revision_risk_refs:
            state = state or "submit_only"
    return state

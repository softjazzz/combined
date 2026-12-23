"""客户09659：死亡终末记录按权威完成时刻核对24小时期限。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Mapping, Sequence

from ..source_evidence_reader import authoritative_document_time_value
from .rule_076 import death_time_from_body
from .shared import _parse_datetime

RULE_ID = "LX0609-04-02-09"


@dataclass(frozen=True)
class DeathRecordTimelinessOutcome:
    final_state: str
    reason_code: str
    display_facts: Mapping[str, Any] | None = None
    document_refs: tuple[Mapping[str, str], ...] = ()
    consumed_rows: tuple[tuple[str, Mapping[str, Any]], ...] = ()


def _terminal_kind(row: Mapping[str, Any]) -> str:
    title = re.sub(r"\s+", "", str(row.get("document_title") or ""))
    if row.get("validation_material_state") in {"held", "version_review"}:
        return ""
    if not str(row.get("record_content") or row.get("treatment_course") or "").strip():
        return ""
    if title == "死亡记录":
        return "death"
    if title in {"出院记录", "出院小结"}:
        return "discharge"
    return ""


def _clock(value: Any) -> datetime | None:
    # datetime.fromisoformat会把纯日期解释成零点；本规则不能伪造这种精度。
    if not isinstance(value, datetime) and not re.match(
        r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", str(value or "").strip()
    ):
        return None
    return _parse_datetime(value)


_REVISION_OVERWRITE_STATUSES = frozenset({"修订", "已修订", "撤回", "已撤回", "撤销", "作废"})


def _completion_clock_scheme_b(row: Mapping[str, Any]) -> tuple[datetime | None, str]:
    """方案 B 文书完成时间：优先 record_time/record_datetime，缺失时支持有效 submit_datetime。

    严禁使用 last_modified_datetime 替代首次提交时间；若存在明确修订覆写/撤回重提证据则 fail-closed。
    """
    for field in ("record_time", "record_datetime"):
        raw = row.get(field)
        if raw is not None and str(raw).strip():
            parsed = _clock(raw)
            return (parsed, "" if parsed is not None else "authoritative_time_missing")
    # 明确存在修订覆写首次提交时间或撤回重提标记时，不得将 submit_datetime 视为首次完成时间。
    if any(
        bool(row.get(flag))
        for flag in (
            "revision_overwrote_submit",
            "submit_overwritten_by_modification",
            "is_revised_submission",
        )
    ):
        return None, "authoritative_time_missing"
    status = str(row.get("document_status") or "").strip()
    if status in _REVISION_OVERWRITE_STATUSES:
        return None, "authoritative_time_missing"
    submit_raw = row.get("submit_time") or row.get("submit_datetime")
    if submit_raw is None or not str(submit_raw).strip():
        return None, "authoritative_time_missing"
    submit_clock = _clock(submit_raw)
    if submit_clock is None:
        return None, "authoritative_time_missing"
    # 若显式记录了多次修订（revision_count>0 或 version_count>1）且 last_modified_datetime 与 submit_datetime 相同，
    # 说明 submit_datetime 可能已被修订覆写，保守返回缺失。
    try:
        revision_count = int(row.get("revision_count") or 0)
    except (TypeError, ValueError):
        revision_count = 0
    try:
        version_count = int(row.get("version_count") or 0)
    except (TypeError, ValueError):
        version_count = 0
    last_mod_raw = row.get("last_modified_datetime") or row.get("update_time")
    last_mod_clock = _clock(last_mod_raw) if last_mod_raw is not None and str(last_mod_raw).strip() else None
    if (revision_count > 0 or version_count > 1) and last_mod_clock is not None and last_mod_clock == submit_clock:
        return None, "authoritative_time_missing"
    return submit_clock, ""


def evaluate_death_record_timeliness(
    *, death_rows: Sequence[Mapping[str, Any]],
    discharge_rows: Sequence[Mapping[str, Any]] = (),
    registration_rows: Sequence[Mapping[str, Any]] = (), source_error: str = "",
    frozen_at: Any = None,
) -> DeathRecordTimelinessOutcome:
    """只裁定本次冻结材料，不读取数据库或机器时间，不调用模型。"""
    if source_error:
        return DeathRecordTimelinessOutcome("data_gap", source_error)
    if frozen_at is not None:
        boundary = _clock(frozen_at)
        if boundary is None:
            return DeathRecordTimelinessOutcome("data_gap", "authoritative_time_missing")
        # 先固定可见范围，再识别终末类型、死亡锚点及最后版本；未知时间不能当未来排除。
        death_rows, discharge_rows = tuple(
            tuple(row for row in rows
                  if (clock := _completion_clock_scheme_b(row)[0]) is None
                  or clock <= boundary)
            for rows in (death_rows, discharge_rows)
        )
    records = tuple(
        (source, row)
        for source, rows in (("death_record", death_rows), ("discharge_record", discharge_rows))
        for row in rows if _terminal_kind(row) == "death"
    )
    ordinary = tuple(
        (source, row)
        for source, rows in (("death_record", death_rows), ("discharge_record", discharge_rows))
        for row in rows if _terminal_kind(row) == "discharge"
    )
    if records and ordinary:
        return DeathRecordTimelinessOutcome("data_gap", "authoritative_time_conflict")
    if not records:
        if ordinary:
            # 不适用也绑定实际用于分类的可见出院文书，不回退引用整个来源。
            return DeathRecordTimelinessOutcome(
                "not_applicable", "trigger_absent_complete", consumed_rows=ordinary,
            )
        return DeathRecordTimelinessOutcome("data_gap", "source_empty")
    # 在精度丢失前核原值；旧死亡上下文会将纯日期解析成午夜，不能用于本规则。
    raw_death_times = [
        value for row in (*[row for _, row in records], *registration_rows)
        if (value := row.get("death_datetime") or row.get("death_time")) is not None
        and str(value).strip()
    ]
    if not raw_death_times:
        raw_death_times = [
            value for _, row in records if (value := death_time_from_body(row))
        ]
    clocks = tuple(_clock(value) for value in raw_death_times)
    if not clocks or any(clock is None for clock in clocks):
        return DeathRecordTimelinessOutcome("data_gap", "authoritative_time_missing")
    if len(set(clocks)) != 1:
        return DeathRecordTimelinessOutcome("data_gap", "authoritative_time_conflict")
    death_clock = clocks[0]
    timed = tuple((_completion_clock_scheme_b(row)[0], source, row) for source, row in records)
    if any(clock is None for clock, _, _ in timed):
        return DeathRecordTimelinessOutcome("data_gap", "authoritative_time_missing")
    # 与既有出院记录一致取最后权威时间，同一时刻以文书ID固定顺序。
    completed, source, selected = max(
        timed, key=lambda item: (item[0], str(item[2].get("document_id") or ""), item[1])
    )
    seconds = (completed - death_clock).total_seconds()
    if seconds < 0:
        return DeathRecordTimelinessOutcome("data_gap", "authoritative_time_conflict")
    document_id = str(selected.get("document_id") or "").strip()
    if not document_id:
        return DeathRecordTimelinessOutcome("data_gap", "required_field_missing")
    # 公共定位只有来源及文书ID；同来源同ID的不同内容不能冒充可精确定位的版本。
    source_rows = death_rows if source == "death_record" else discharge_rows
    if any(str(row.get("document_id") or "").strip() == document_id and dict(row) != dict(selected)
           for row in source_rows):
        return DeathRecordTimelinessOutcome("data_gap", "authoritative_time_conflict")
    return DeathRecordTimelinessOutcome(
        "compliant" if seconds <= 86400 else "non_compliant",
        "requirement_within_threshold" if seconds <= 86400 else "threshold_exceeded",
        {"verification_kind": "death_record_timeliness_check",
         "death_time": death_clock.isoformat(sep=" "), "record_time": completed.isoformat(sep=" "),
         "threshold_hours": 24, "elapsed_seconds": seconds},
        ({"source_type": source, "source_document_id": document_id},),
        ((source, selected),),
    )

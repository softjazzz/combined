"""检查检验规则的评价窗口纯判断。"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum

from .exam_lab_fact_extraction import ExamLabTextProjection


class EvaluationWindowState(str, Enum):
    MATURE = "mature"
    NOT_MATURE = "not_mature"
    POST_DISCHARGE_NA = "post_discharge_na"
    MISSING = "missing"
    CONFLICT = "conflict"


def is_short_pre_discharge_window(
    *, projection: ExamLabTextProjection, event_time: datetime
) -> bool:
    """#02 B：报告在出院前出具且距出院不足 24 小时（0 <= 出院时间 - 报告时间 < 24h）。

    仅在合法出院终点且无时间冲突时返回 True，允许 06-01-04/05 与 06-03-03/04 读取
    discharge_record 补充证明；严禁将超过 24 小时后补写或出院后才出的报告归入此类。
    """

    if projection.horizon_conflict or getattr(projection, "horizon_basis", "") != "discharge_date":
        return False
    if projection.precise_horizon is not None:
        delta = projection.precise_horizon - event_time
        return timedelta(0) <= delta < timedelta(hours=24)
    if projection.horizon_date is not None:
        day_diff = (projection.horizon_date - event_time.date()).days
        return 0 <= day_diff <= 1
    return False


def resolve_evaluation_window_state(
    *, projection: ExamLabTextProjection, event_time: datetime
) -> EvaluationWindowState:
    """使用受控评价终点判断 24 小时窗口，不回读原始住院时间。

    #02 B：正式出院后才出具的报告（horizon_basis == "discharge_date" 且无时间冲突）
    返回 POST_DISCHARGE_NA（本次住院不适用），不再误判为 CONFLICT；
    在院运行评估（evaluation_as_of）出现报告晚于评估时刻仍维持 CONFLICT。
    """

    if projection.horizon_conflict:
        return EvaluationWindowState.CONFLICT
    is_discharge_horizon = getattr(projection, "horizon_basis", "") == "discharge_date"
    deadline = event_time + timedelta(hours=24)
    if projection.precise_horizon is not None:
        if projection.precise_horizon < event_time:
            return (
                EvaluationWindowState.POST_DISCHARGE_NA
                if is_discharge_horizon
                else EvaluationWindowState.CONFLICT
            )
        if is_discharge_horizon:
            # 已正式出院且报告在出院前出具：若距出院 < 24h，允许出院记录补充证明，
            # 病程与出院记录均未记时，本次住院评价窗口已闭合，按 MATURE 处理。
            return EvaluationWindowState.MATURE
        return (
            EvaluationWindowState.MATURE
            if projection.precise_horizon >= deadline
            else EvaluationWindowState.NOT_MATURE
        )
    if projection.horizon_date is not None:
        if projection.horizon_date < event_time.date():
            return (
                EvaluationWindowState.POST_DISCHARGE_NA
                if is_discharge_horizon
                else EvaluationWindowState.CONFLICT
            )
        if is_discharge_horizon:
            return EvaluationWindowState.MATURE
        return (
            EvaluationWindowState.MATURE
            if projection.horizon_date > deadline.date()
            else EvaluationWindowState.NOT_MATURE
        )
    if projection.horizon_unavailable_reason == "authoritative_time_conflict":
        return EvaluationWindowState.CONFLICT
    return EvaluationWindowState.MISSING


def _evaluation_window_gap_reason(state: EvaluationWindowState) -> str:
    if state is EvaluationWindowState.POST_DISCHARGE_NA:
        return "eligibility_not_met"
    if state is EvaluationWindowState.NOT_MATURE:
        return "evaluation_window_not_mature"
    if state is EvaluationWindowState.CONFLICT:
        return "authoritative_time_conflict"
    return "authoritative_time_missing"


__all__ = [
    "EvaluationWindowState",
    "is_short_pre_discharge_window",
    "resolve_evaluation_window_state",
]

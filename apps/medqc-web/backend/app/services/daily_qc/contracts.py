"""计划参数、明确时区和稳定逐日身份。"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from uuid import UUID, uuid5, NAMESPACE_URL
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator


DEFAULT_RUNNING_TIMEZONE = "Asia/Shanghai"
DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME = "00:00"
DEFAULT_RUNNING_RUN_TIME = "02:00"
DEFAULT_RUNNING_RULE_SET_KEY = "luxian_0609_qc_v1"
RUNNING_BATCH_SHARD_SIZE = 500
RUNNING_BATCH_MAX_RECORDS = 20000
FINAL_BATCH_MAX_RECORDS = 1000
FALLBACK_RUNNING_TERMINAL_ONLY_RULE_IDS = frozenset(
    {
        "LX0609-08-01-01",
        "LX0609-08-01-02",
        "LX0609-08-01-04",
        "LX0609-08-01-05",
        "LX0609-08-02-01",
        "LX0609-08-02-02",
    }
)


class PlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    enabled: bool = False
    time_of_day: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    evaluation_cutoff_time: str = Field(
        default=DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
        pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$",
    )
    timezone: str = DEFAULT_RUNNING_TIMEZONE
    institute_id: str = Field(min_length=1, max_length=128)
    scope: Literal["running", "final"] = "final"
    department: str = Field(default="", max_length=100)
    date_field: Literal["admission", "discharge"] = "discharge"
    lookback_days: int = Field(default=1, ge=1, le=365)
    end_offset_days: int = Field(default=1, ge=0, le=365)
    rule_set_key: str = Field(min_length=1, max_length=100)
    rule_ids: list[str] = Field(default_factory=list, max_length=200)
    max_records: int = Field(default=200, ge=1, le=RUNNING_BATCH_MAX_RECORDS)
    trigger_mode: Literal["scheduled", "manual"] = "scheduled"

    @field_validator("max_records")
    @classmethod
    def check_max_records_by_scope(cls, value, info):
        scope = str((info.data or {}).get("scope") or "final").strip().lower()
        limit = RUNNING_BATCH_MAX_RECORDS if scope == "running" else FINAL_BATCH_MAX_RECORDS
        if value > limit:
            raise ValueError(f"{scope} 计划单次最多允许 {limit} 份病历")
        return value

    @field_validator("name", "institute_id", "rule_set_key")
    @classmethod
    def nonblank(cls, value):
        if value != value.strip() or not value.strip():
            raise ValueError("名称与身份不可为空或含首尾空白")
        return value

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("请选择有效的IANA时区") from None
        return value


def utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("调度时间必须含时区")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def occurrence(day: date, hhmm: str, timezone_name: str) -> datetime:
    zone = ZoneInfo(timezone_name)
    nominal = datetime.combine(day, time.fromisoformat(hhmm))
    # DST回拨取首次发生；跳时取该日第一个有效分钟，不重复执行同一当地日期。
    for minutes in range(181):
        candidate = (nominal + timedelta(minutes=minutes)).replace(tzinfo=zone, fold=0)
        normalized = candidate.astimezone(timezone.utc).astimezone(zone)
        if normalized.replace(tzinfo=None) == candidate.replace(tzinfo=None):
            return utc_naive(candidate)
    raise ValueError("该日计划时间无法解析")


def next_occurrence(now: datetime, plan: dict) -> datetime:
    current = utc_naive(now)
    day = now.astimezone(ZoneInfo(plan["timezone"])).date()
    result = occurrence(day, plan["time_of_day"], plan["timezone"])
    return (
        result
        if result > current
        else occurrence(day + timedelta(days=1), plan["time_of_day"], plan["timezone"])
    )


def run_identity(plan_id: str, local_date: str) -> str:
    return str(
        uuid5(
            NAMESPACE_URL,
            f"medqc:daily-qc:{UUID(plan_id)}:{date.fromisoformat(local_date)}",
        )
    )


def job_identity(run_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"medqc:daily-qc-job:{UUID(run_id)}"))


def date_window(local_day: date, plan: dict) -> tuple[str, str]:
    end = local_day - timedelta(days=plan["end_offset_days"])
    return (
        end - timedelta(days=plan["lookback_days"] - 1)
    ).isoformat(), end.isoformat()


def effective_date_window(
    local_day: date, plan: dict
) -> tuple[str | None, str | None]:
    """运行质控不得施加默认入院日期窗口截断长期住院患者；终末质控沿用日期窗口。"""
    if str(plan.get("scope") or "").strip().lower() == "running":
        return None, None
    return date_window(local_day, plan)


def evaluation_cutoff_datetime(local_day: date, plan: dict) -> datetime:
    """按计划时区与 evaluation_cutoff_time 计算精确秒级评价截止时刻（默认 00:00:00）。"""
    tz_name = str(plan.get("timezone") or DEFAULT_RUNNING_TIMEZONE)
    cutoff_hhmm = str(
        plan.get("evaluation_cutoff_time") or DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME
    )
    utc_dt = occurrence(local_day, cutoff_hhmm, tz_name).replace(tzinfo=timezone.utc)
    return utc_dt.astimezone(ZoneInfo(tz_name)).replace(microsecond=0)


def default_running_schedule_definition(
    institute_id: str,
    *,
    name: str = "全院运行病历每日凌晨自动质控",
    enabled: bool = False,
    timezone_name: str = DEFAULT_RUNNING_TIMEZONE,
    evaluation_cutoff_time: str = DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
    run_time: str = DEFAULT_RUNNING_RUN_TIME,
    department: str = "",
    rule_set_key: str = DEFAULT_RUNNING_RULE_SET_KEY,
    rule_ids: list[str] | None = None,
    max_records: int = RUNNING_BATCH_MAX_RECORDS,
) -> dict:
    """运行病历每日凌晨批量调度默认配置：Asia/Shanghai、00:00 截止、02:00 执行、默认关闭。"""
    return PlanInput(
        name=name,
        enabled=enabled,
        time_of_day=run_time,
        evaluation_cutoff_time=evaluation_cutoff_time,
        timezone=timezone_name,
        institute_id=institute_id,
        scope="running",
        department=department,
        date_field="admission",
        lookback_days=1,
        end_offset_days=0,
        rule_set_key=rule_set_key,
        rule_ids=list(rule_ids or []),
        max_records=max_records,
        trigger_mode="scheduled",
    ).model_dump()

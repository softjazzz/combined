"""持久计划只生成任务；不执行Caché，不把重复tick变成重复任务。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from medqc_ingest.config import source_zone
from medqc_ingest.control.admission import AdmissionService
from medqc_ingest.control.models import Actor, ControlError
from medqc_ingest.control.ports import ScheduleRepository
from medqc_ingest.control.profiles import DAILY_CACHE_SCOPES
from medqc_ingest.domain import IngestError

_FIELDS = frozenset(
    {
        "request",
        "frequency",
        "local_time",
        "weekday",
        "window_days",
        "timezone",
        "initial_partial_day",
    }
)
_TEMPLATE_FIELDS = frozenset(
    {"profile", "interfaces", "mode", "publish", "primary_plan_hash", "plan_version"}
)
_SCHEDULER_ACTOR = Actor("scheduler", frozenset({"schedule"}))


def _aware(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ControlError("invalid_clock", "scheduler_clock", 500)
    return now.astimezone(timezone.utc)


def _shape(config: dict[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(config, dict)
        or set(config) - _FIELDS
        or not isinstance(config.get("frequency"), str)
        or config.get("frequency") not in {"daily", "weekly"}
        or config.get("timezone", "Asia/Shanghai") != "Asia/Shanghai"
        or not isinstance(config.get("local_time"), str)
        or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", config["local_time"])
        or type(config.get("window_days", 1)) is not int
        or not 1 <= config.get("window_days", 1) <= 60
        or not isinstance(config.get("request"), dict)
        or set(config["request"]) - _TEMPLATE_FIELDS
    ):
        raise ControlError("invalid_schedule", "schedule_config", 422)
    weekly = config["frequency"] == "weekly"
    request = config["request"]
    interfaces = request.get("interfaces")
    legacy_cache_schedule = (
        request.get("profile") == "accepted_manual"
        and request.get("plan_version") == 2
        and isinstance(interfaces, list)
        and all(isinstance(name, str) for name in interfaces)
        and frozenset(interfaces) in DAILY_CACHE_SCOPES
    )
    window = config.get("window_days", 7 if legacy_cache_schedule else 1)
    if window > 7 and not weekly:
        raise ControlError("invalid_schedule", "schedule_window", 422)
    if (
        weekly
        and (type(config.get("weekday")) is not int or not 0 <= config["weekday"] <= 6)
        or not weekly
        and "weekday" in config
    ):
        raise ControlError("invalid_schedule", "schedule_weekday", 422)
    result = {
        "request": dict(config["request"]),
        "frequency": config["frequency"],
        "local_time": config["local_time"],
        "window_days": window,
        "timezone": "Asia/Shanghai",
    }
    if weekly:
        result["weekday"] = config["weekday"]
    if "initial_partial_day" in config:
        raw = config["initial_partial_day"]
        try:
            if date.fromisoformat(raw).isoformat() != raw:
                raise ValueError
        except (TypeError, ValueError):
            raise ControlError("invalid_schedule", "partial_day_date", 422) from None
        if weekly or window != 1:
            raise ControlError("invalid_schedule", "partial_day_schedule", 422)
        result["initial_partial_day"] = raw
    return result


def request_at(config: dict[str, Any], now: datetime) -> dict[str, Any]:
    normalized = _shape(config)
    local = _aware(now).astimezone(source_zone("Asia/Shanghai"))
    request = dict(normalized["request"])
    if request.get("mode", "replay") != "publish_only":
        last = local.date() - timedelta(days=1)
        first = last - timedelta(days=int(normalized["window_days"]) - 1)
        request.update(start_date=first.isoformat(), end_date=last.isoformat())
    return request


def normalize_schedule_config(
    config: dict[str, Any],
    admission: AdmissionService,
    actor: Actor,
    now: datetime | None = None,
) -> dict[str, Any]:
    actor.require("schedule")
    normalized = _shape(config)
    request = normalized["request"]
    if normalized["window_days"] > 7 and not (
        normalized["frequency"] == "weekly"
        and request.get("profile") == "core13"
        and request.get("interfaces") == ["web.mr"]
        and request.get("mode", "replay") == "replay"
    ):
        raise ControlError("invalid_schedule", "schedule_window", 422)
    prepared = admission.prepare(
        request_at(normalized, now or datetime.now(timezone.utc)), actor, origin="schedule"
    )
    if "initial_partial_day" in normalized and not (
        prepared["profile"] == "accepted_manual"
        and admission.catalog.get(prepared["profile"]).full_cache_schedule
    ):
        raise ControlError("invalid_schedule", "partial_day_full_contract", 422)
    if (
        prepared["profile"] == "accepted_manual"
        and admission.catalog.get(prepared["profile"]).full_cache_schedule
        and normalized["frequency"] != "daily"
    ):
        raise ControlError("invalid_schedule", "schedule_full_cache_daily", 422)
    normalized["request"] = {key: prepared[key] for key in _TEMPLATE_FIELDS if key in prepared}
    return normalized


def normalize_schedule_draft(
    config: dict[str, Any], admission: AdmissionService, actor: Actor, now: datetime
) -> dict[str, Any]:
    """仅校验可保存的禁用草稿；绝不代替启用/执行策略的审批。"""
    actor.require("schedule")
    normalized = _shape(config)
    if "initial_partial_day" in normalized:
        return normalize_schedule_config(normalized, admission, actor, now)
    request = normalized["request"]
    if request.get("mode") != "replay" or request.get("publish") is not True:
        raise ControlError("invalid_schedule", "schedule_draft_mode", 422)
    day = _aware(now).astimezone(source_zone("Asia/Shanghai")).date() - timedelta(days=1)
    # 以单个完整日期验证手工白名单；长期回看只是配置，不放宽执行时的七日门禁。
    prepared = admission.prepare(
        dict(request, start_date=day.isoformat(), end_date=day.isoformat()), actor, origin="manual"
    )
    normalized["request"] = {key: prepared[key] for key in _TEMPLATE_FIELDS if key in prepared}
    return normalized


def next_fire_at(config: dict[str, Any], now: datetime) -> str:
    normalized = _shape(config)
    utc = _aware(now)
    zone = source_zone("Asia/Shanghai")
    local = utc.astimezone(zone)
    hour, minute = map(int, normalized["local_time"].split(":"))
    candidate = datetime.combine(local.date(), time(hour, minute), zone)
    if normalized["frequency"] == "weekly":
        candidate += timedelta(days=(normalized["weekday"] - candidate.weekday()) % 7)
    if candidate <= local:
        candidate += timedelta(days=7 if normalized["frequency"] == "weekly" else 1)
    return candidate.astimezone(timezone.utc).isoformat()


class Scheduler:
    def __init__(
        self,
        repository: ScheduleRepository,
        admission: AdmissionService,
        clock: Callable[[], datetime] | None = None,
        *,
        verify_cache_day: Callable[[date, dict[str, Any]], None] | None = None,
    ) -> None:
        self.repository, self.admission = repository, admission
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.verify_cache_day = verify_cache_day
        self.next_initial_scan: datetime | None = None
        self.retry_after: dict[tuple[str, str | None], datetime] = {}

    def _fill_day(
        self,
        schedule: dict[str, Any],
        config: dict[str, Any],
        day: str,
        current: datetime,
        fire: str | None,
    ) -> dict[str, Any] | None:
        from medqc_ingest.control.cache_day_scope import partial_units

        sid, version = schedule["schedule_id"], schedule["version"]
        kwargs = {"fire_at": fire, "next_fire": next_fire_at(config, current)} if fire else {}
        if self.repository.partial_day_recorded(sid, day):
            if fire:
                self.repository.enqueue_partial_day(sid, version, day, None, {}, **kwargs)
            return None
        business_day = date.fromisoformat(day)
        age = (current.astimezone(source_zone("Asia/Shanghai")).date() - business_day).days
        if not 1 <= age <= 7:
            raise ControlError("invalid_schedule", "partial_day_outside_closed_window", 409)
        request = self.admission.prepare(
            dict(config["request"], start_date=day, end_date=day),
            _SCHEDULER_ACTOR,
            origin="schedule",
        )
        proofs = self.repository.partial_day_inventory(day, request["interfaces"])
        if self.verify_cache_day is None:
            raise ControlError("configuration_error", "partial_day_verifier_required", 503)
        try:
            self.verify_cache_day(business_day, proofs)
        except IngestError as exc:
            raise ControlError("partial_day_unconfirmed", exc.location, 409) from None
        except ControlError:
            raise
        except Exception:
            # 保留计划；驱动原始异常可能含连接信息。
            raise ControlError("partial_day_unconfirmed", "partial_day_read_failed", 503) from None
        request["reused_cache"] = proofs
        request["units"] = partial_units(request)
        return self.repository.enqueue_partial_day(
            sid, version, day, request if request["units"] else None, proofs, **kwargs
        )

    def _fire(
        self, schedule: dict[str, Any], config: dict[str, Any], current: datetime
    ) -> dict[str, Any] | None:
        fire = schedule.get("next_fire_at")
        if not isinstance(fire, str):
            raise ControlError("invalid_schedule", "schedule_fire_at", 422)
        try:
            scheduled = datetime.fromisoformat(fire.replace("Z", "+00:00"))
        except ValueError:
            raise ControlError("invalid_schedule", "schedule_fire_at", 422) from None
        if _aware(scheduled) > current:
            return None
        payload = request_at(config, current)
        if (
            payload["profile"] == "accepted_manual"
            and self.admission.catalog.get("accepted_manual").full_cache_schedule
        ):
            return self._fill_day(schedule, config, payload["start_date"], current, fire)
        request = self.admission.prepare(payload, _SCHEDULER_ACTOR, origin="schedule")
        return self.repository.enqueue_schedule(
            schedule["schedule_id"],
            schedule["version"],
            fire,
            request,
            next_fire_at(config, current),
        )

    def tick(self, now: datetime | None = None) -> dict[str, Any]:
        current = _aware(now or self.clock())
        rows = self.repository.due_schedules(current.isoformat())
        due_ids = {s["schedule_id"] for s in rows}
        attempts = []
        if self.next_initial_scan is None or current >= self.next_initial_scan:
            self.next_initial_scan = current + timedelta(minutes=1)
            yesterday = (
                current.astimezone(source_zone("Asia/Shanghai")).date() - timedelta(days=1)
            ).isoformat()
            for row in self.repository.list_schedules():
                initial = row["config"].get("initial_partial_day")
                if (
                    row.get("enabled")
                    and initial
                    and not (row["schedule_id"] in due_ids and initial == yesterday)
                ):
                    attempts.append((row, initial))
        attempts.extend((s, None) for s in rows if s.get("enabled") is True)
        jobs, errors = [], []
        for row, initial in attempts:
            sid = row["schedule_id"]
            retry_key = (sid, initial)
            if self.retry_after.get(retry_key, current) > current:
                continue
            self.retry_after.pop(retry_key, None)
            try:
                config = normalize_schedule_config(
                    row["config"], self.admission, _SCHEDULER_ACTOR, current
                )
                if initial is None:
                    job = self._fire(row, config, current)
                else:
                    job = self._fill_day(row, config, initial, current, None)
                if job:
                    jobs.append(str(job["job_id"]))
            except ControlError as exc:
                detail = {"schedule_id": str(sid), "code": exc.code, "location": exc.location}
                errors.append(detail)
                if row["config"]["request"].get("profile") == "accepted_manual":
                    self.retry_after[retry_key] = current + timedelta(minutes=1)
                    logging.getLogger(__name__).warning("schedule deferred %s", detail)
        return {
            "checked": len({s["schedule_id"] for s, _ in attempts}),
            "enqueued": len(jobs),
            "job_ids": jobs,
            "errors": errors,
        }

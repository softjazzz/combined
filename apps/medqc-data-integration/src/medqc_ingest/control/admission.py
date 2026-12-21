"""所有人工/定时入口共用的完整请求校验；成功后才允许持久化任务。"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from medqc_ingest.config import source_zone
from medqc_ingest.control.models import Actor, ControlError
from medqc_ingest.control.ports import SubmissionRepository
from medqc_ingest.control.profiles import MODES, ProfileCatalog

_KEYS = frozenset(
    {
        "profile",
        "interfaces",
        "mode",
        "start_date",
        "end_date",
        "publish",
        "cohort_id",
        "cohort_sha256",
        "plan_version",
        "primary_plan_hash",
    }
)


def validate_retry(catalog: ProfileCatalog, job: dict[str, Any]) -> None:
    """重试按原任务的来源与冻结请求校验；内部后置复用其入队合同。"""
    request = job["request"]
    origin = job.get("source", "manual")
    if request["profile"] == "clinical_daily_supplement":
        from medqc_ingest.control.memory import request_copy

        if origin != "schedule":
            raise ControlError("invalid_request", "daily_dual_job_origin", 400)
        request_copy(request)
        return
    from .diagnosis_followup import internal

    if not internal(job, catalog):
        catalog.validate(request["profile"], request["interfaces"], request["mode"], origin)


def _day(value: Any) -> date:
    try:
        parsed = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != value or parsed < date(1900, 1, 1):
        raise ControlError("invalid_job_request", "admission_date")
    return parsed


def dated_units(
    interfaces: Sequence[str], days: Sequence[str], publish: bool
) -> list[dict[str, Any]]:
    return [
        {"interface_name": name, "source_date": day, "phase": phase}
        for name in interfaces
        for day in days
        for phase in (("extract", "publish") if publish else ("extract",))
    ]


class AdmissionService:
    # 管理页只显示受理层支持的能力；旧版受理器没有该声明时保持关闭。
    supports_cohort_references = True

    def __init__(
        self,
        catalog: ProfileCatalog,
        repository: SubmissionRepository,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.catalog, self.repository = catalog, repository
        self._clock = clock or (lambda: datetime.now(source_zone("Asia/Shanghai")))

    def prepare(
        self, payload: dict[str, Any], actor: Actor, origin: str = "manual"
    ) -> dict[str, Any]:
        actor.require("schedule" if origin == "schedule" else "run")
        if (
            not isinstance(payload, dict)
            or set(payload) - _KEYS
            or origin not in {"manual", "schedule"}
        ):
            raise ControlError("invalid_job_request", "admission_fields")
        profile = payload.get("profile")
        interfaces = payload.get("interfaces")
        mode = payload.get("mode", "replay")
        if (
            not isinstance(profile, str)
            or not isinstance(interfaces, list)
            or not interfaces
            or any(not isinstance(value, str) for value in interfaces)
            or not isinstance(mode, str)
            or mode not in MODES
        ):
            raise ControlError("invalid_job_request", "admission_types")
        publish = payload.get("publish", mode != "dry")
        plan = payload.get("plan_version", 1)
        if type(plan) is not int or plan not in {1, 2} or plan == 2 and mode == "incremental":
            raise ControlError("invalid_job_request", "admission_plan_version")
        if plan == 2 and ("cohort_id" in payload or "cohort_sha256" in payload):
            raise ControlError("invalid_job_request", "admission_plan_scope")
        if (
            origin == "schedule"
            and (plan == 2 or profile == "accepted_manual")
            and (
                plan != 2
                or profile != "accepted_manual"
                or mode != "replay"
                or not self.catalog.get(profile).is_cache_schedule_scope(interfaces)
                or publish is not True
            )
        ):
            raise ControlError("invalid_job_request", "admission_daily_cache_schedule_scope")
        if type(publish) is not bool:
            raise ControlError("invalid_job_request", "admission_publish_type")
        if mode == "dry" and publish or mode == "publish_only" and not publish:
            raise ControlError("invalid_job_request", "admission_publish_mode")
        selected_profile = self.catalog.validate(profile, interfaces, mode, origin)
        normalized: dict[str, Any] = {
            "profile": profile,
            "interfaces": sorted(interfaces),
            "mode": mode,
            "publish": publish,
        }
        if plan == 2:
            normalized["plan_version"] = 2
        if "cohort_id" in payload or "cohort_sha256" in payload:
            try:
                identifier, checksum = payload["cohort_id"], payload["cohort_sha256"]
                valid = (
                    isinstance(identifier, str)
                    and str(UUID(identifier)) == identifier
                    and isinstance(checksum, str)
                    and re.fullmatch(r"[a-f0-9]{64}", checksum)
                )
            except (KeyError, ValueError, TypeError, AttributeError):
                valid = False
            if (
                not valid
                or profile != "accepted_manual"
                or origin != "manual"
                or mode not in {"dry", "replay", "publish_only"}
            ):
                raise ControlError("invalid_job_request", "admission_cohort_scope")
            normalized.update(cohort_id=identifier, cohort_sha256=checksum)
        if profile == "clinical_primary_pilot":
            selected = self.catalog.get(profile)
            if (
                mode != "replay"
                or publish is not True
                or plan != 1
                or set(interfaces) != set(selected.interfaces)
                or payload.get("primary_plan_hash") != selected.projection_revision
                or payload.get("start_date") != payload.get("end_date")
            ):
                raise ControlError("invalid_job_request", "clinical_pilot_fixed_scope")
            normalized["primary_plan_hash"] = selected.projection_revision
        elif "primary_plan_hash" in payload:
            raise ControlError("invalid_job_request", "clinical_pilot_wrong_profile")
        days: list[str] = []
        if mode == "publish_only":
            if "start_date" in payload or "end_date" in payload:
                raise ControlError("invalid_job_request", "admission_publish_dates")
        else:
            start, end = _day(payload.get("start_date")), _day(payload.get("end_date"))
            now = self._clock()
            if now.tzinfo is None:
                raise ControlError("invalid_clock", "admission_clock", 500)
            today = now.astimezone(source_zone("Asia/Shanghai")).date()
            maximum_days = (
                60
                if origin == "schedule"
                and profile == "core13"
                and normalized["interfaces"] == ["web.mr"]
                and mode == "replay"
                else 7
            )
            if origin == "schedule" and selected_profile.full_cache_schedule:
                maximum_days = 1
            if start > end or (end - start).days >= maximum_days or end >= today:
                raise ControlError("invalid_job_request", "admission_date_window")
            normalized.update(start_date=start.isoformat(), end_date=end.isoformat())
            day = start
            while day <= end:
                days.append(day.isoformat())
                day += timedelta(days=1)
        units: list[dict[str, Any]] = []
        if plan == 2 and days:
            units = dated_units(normalized["interfaces"], days, publish)
        else:
            for interface in normalized["interfaces"]:
                units.extend(
                    {"interface_name": interface, "source_date": day, "phase": "extract"}
                    for day in days
                )
                if publish:
                    units.append(
                        {"interface_name": interface, "source_date": None, "phase": "publish"}
                    )
        normalized["units"] = units
        return normalized

    def submit(
        self, payload: dict[str, Any], actor: Actor, idempotency_key: str, origin: str = "manual"
    ) -> dict[str, Any]:
        normalized = self.prepare(payload, actor, origin)
        if (
            not isinstance(idempotency_key, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", idempotency_key) is None
        ):
            raise ControlError("invalid_job_request", "admission_idempotency_key")
        return self.repository.submit(normalized, actor.actor_id, idempotency_key, source=origin)

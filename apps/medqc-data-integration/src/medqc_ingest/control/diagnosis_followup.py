"""仅正式全目录日批可挂接的单接口回访，按上海出院日合并。"""

import logging
import os
from datetime import date, datetime, time, timedelta

from medqc_ingest.config import source_zone
from medqc_ingest.diagnosis import NAME

from .admission import dated_units
from .models import ControlError

PROFILE = "accepted_manual"
PREFIX = "diagnosis-followup:"


def scope(day):
    return {
        "profile": PROFILE,
        "interfaces": [NAME],
        "mode": "replay",
        "publish": True,
        "plan_version": 2,
        "start_date": day,
        "end_date": day,
        "units": dated_units([NAME], [day], True),
    }


def internal(job, catalog, identity=None):
    actor = job.get("actor_id", "")
    if job.get("source") != "schedule" or not actor.startswith(PREFIX):
        return False
    req = job["request"]
    parts = actor.split(":")
    if (
        len(parts) != 4
        or parts[1] not in {"3", "7", "14"}
        or parts[2] != "v1"
        or len(parts[3]) != 64
        or (identity is not None and actor != PREFIX + parts[1] + ":" + identity)
        or req != scope(req.get("start_date"))
        or not catalog.get(PROFILE).full_cache_schedule
    ):
        raise ControlError("invalid_job_request", "diagnosis_followup_scope")
    catalog.validate(PROFILE, sorted(catalog.get(PROFILE).specs), "replay", "schedule")
    return True


class DiagnosisFollowups:
    def __init__(self, scheduler, repository, executor, first, late=False):
        self.scheduler = scheduler
        self.repository = repository
        self.executor = executor
        self.first = first
        self.cycles = (3, 7, 14) if late else (3, 7)
        self.checked = None
        self.submissions = {}
        self.next_attempt = None

    def _submit(self, local, d, n):
        key = (d, n)
        attempts, due = self.submissions.get(key, (0, local))
        if due is None or due > local:
            return
        attempts += 1
        stage = "identity"
        try:
            req = scope(d.isoformat())
            identity = self.executor.execution_identity({"request": req})
            actor = PREFIX + str(n) + ":" + identity
            stage = "submit"
            job = self.repository.submit(
                req, actor, "schedule:" + actor + ":" + d.isoformat(), source="schedule"
            )
            if job["actor_id"] != actor or job["request"] != req or job["source"] != "schedule":
                raise ControlError("binding_mismatch", "diagnosis_followup_identity")
            self.submissions[key] = (attempts, None)
            if job["status"] == "failed":
                self._event(d, n, stage, "existing_failed", attempts, None, "keep_unit_budget")
        except ControlError as exc:
            if stage != "submit" or exc.code not in {
                "idempotency_conflict",
                "diagnosis_submit_busy",
            }:
                self._event(d, n, stage, exc.code, attempts, None, "propagate")
                raise
            retry = exc.code == "diagnosis_submit_busy" and attempts < 3
            due = local + timedelta(seconds=30 * attempts) if retry else None
            self.submissions[key] = (attempts, due)
            self._event(d, n, stage, exc.code, attempts, due, "backoff" if retry else "review")

    @staticmethod
    def _event(d, n, stage, code, attempt, due, state):
        logging.getLogger(__name__).warning(
            "diagnosis_followup day=%s cycle=%s stage=%s code=%s retry=%s attempt=%d status=%s",
            d,
            n,
            stage,
            code,
            due is not None,
            attempt,
            state,
        )

    def tick(self, now=None):
        local = (now or datetime.now(source_zone("Asia/Shanghai"))).astimezone(
            source_zone("Asia/Shanghai")
        )
        result = self.scheduler.tick(local)
        today = local.date()
        if local.time() < time(4) or self.checked == today or result.get("errors"):
            return result
        if self.next_attempt and self.next_attempt.date() == today and local < self.next_attempt:
            return result
        self.submissions = {
            k: v for k, v in self.submissions.items() if k[0] + timedelta(days=k[1] + 1) >= today
        }
        schedules = self.repository.list_schedules()
        profile = self.executor.catalog.get(PROFILE)
        if not profile.full_cache_schedule or not any(
            s["enabled"]
            and s["config"]["frequency"] == "daily"
            and s["config"]["request"].get("profile") == PROFILE
            and set(s["config"]["request"]["interfaces"]) == set(profile.specs)
            for s in schedules
        ):
            self.checked = today
            return result
        # 仅补一个停机日。幂等键保存在原有控制库，重启或多实例不新建重复任务。
        for lag in (1, 0):
            for n in self.cycles:
                d = today - timedelta(days=n + lag)
                if d < self.first:
                    continue
                self._submit(local, d, n)
        self.next_attempt = min((due for _, due in self.submissions.values() if due), default=None)
        if self.next_attempt is None:
            # 已处置的失败留在审计中，不把本地限频标记作为作业成功凭据。
            self.checked = today
        return result


def configured(scheduler, services):
    raw = os.environ.get("MEDQC_DIAGNOSIS_FOLLOWUP_FROM")
    if not raw:
        return scheduler
    from .pipeline import PipelineExecutor

    first = date.fromisoformat(raw)
    if first.isoformat() != raw:
        raise ControlError("configuration_error", "diagnosis_followup_from")
    return DiagnosisFollowups(
        scheduler,
        services.repository,
        PipelineExecutor(services.catalog, services.runtime.load_bindings()),
        first,
        late=os.environ.get("MEDQC_DIAGNOSIS_D14") == "1",
    )

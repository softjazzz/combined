"""计划授权、选项和正式批量接纳适配；不包含临床判断。"""

from datetime import datetime, timezone, date
import json

from fastapi import HTTPException
import sqlalchemy as sa
from starlette.requests import Request

from .contracts import (
    DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
    FALLBACK_RUNNING_TERMINAL_ONLY_RULE_IDS,
    PlanInput,
    date_window,
    effective_date_window,
    evaluation_cutoff_datetime,
    utc_naive,
)
from .store import ScheduleStore


def _filter_running_rule_ids(rule_ids: list[str] | tuple[str, ...]) -> list[str]:
    """运行质控自动剔除 E 组 6 条终末专属规则及 28 条暂停规则。"""
    try:
        from ..running_qc_rules import filter_running_executable_rule_ids

        return list(filter_running_executable_rule_ids(rule_ids))
    except Exception:
        pass
    from ..luxian_0609.phase_scope import partition_luxian_0609_rule_scope

    cleaned = [
        str(rid or "").strip().upper()
        for rid in rule_ids
        if str(rid or "").strip()
        and str(rid or "").strip().upper() not in FALLBACK_RUNNING_TERMINAL_ONLY_RULE_IDS
    ]
    if not cleaned:
        return []
    active, _paused = partition_luxian_0609_rule_scope(cleaned)
    return list(active)


def _running_excluded_terminal_rule_ids() -> frozenset[str]:
    try:
        from ..running_qc_rules import RUNNING_TERMINAL_ONLY_RULE_IDS

        return frozenset(str(r).strip().upper() for r in RUNNING_TERMINAL_ONLY_RULE_IDS)
    except Exception:
        return FALLBACK_RUNNING_TERMINAL_ONLY_RULE_IDS


def default_store():
    from ...database.connection import SessionLocal, DB_SCHEMA_MODE

    if SessionLocal is None:
        raise RuntimeError("schedule_storage_unavailable")
    return ScheduleStore(SessionLocal, "qc" if DB_SCHEMA_MODE == "split" else None)


def require_manager(store, actor_id):
    from ..defect_rectification_service import _person, RectificationError

    try:
        with store.sessions() as session:
            person = _person(session, actor_id)
        if not (person["roles"] & {"admin", "super_admin", "sync_admin"}):
            raise HTTPException(403, "仅持久管理员可管理定时质控")
        return person
    except RectificationError as exc:
        raise HTTPException(exc.status, "管理账号不可用或权限不足") from exc


def require_schedule_viewer(store, actor_id):
    """允许持久管理员及 qc_manager 只读查看定时质控状态；医生及其他角色仍拒绝。"""
    from ..defect_rectification_service import _person, RectificationError

    try:
        with store.sessions() as session:
            person = _person(session, actor_id)
        if not (person["roles"] & {"admin", "super_admin", "sync_admin", "qc_manager"}):
            raise HTTPException(403, "仅管理员或质控主管可查看定时质控状态")
        return person
    except RectificationError as exc:
        raise HTTPException(exc.status, "账号不可用或权限不足") from exc


def can_view_all_schedule_owners(person) -> bool:
    roles = set(person.get("roles") or [])
    if bool(roles & {"super_admin", "sync_admin"}) and _scoped_institute(person) is None:
        return True
    return "qc_manager" in roles


def _scoped_institute(person) -> str | None:
    roles = set(person.get("roles") or [])
    inst = str(person.get("institute_id") or "").strip()
    if "sync_admin" in roles:
        return None
    if bool(roles & {"admin", "super_admin"}) and not inst:
        return None
    return inst or None


def can_manage_all_owners(person) -> bool:
    roles = set(person.get("roles") or [])
    return bool(roles & {"super_admin", "sync_admin"}) and _scoped_institute(person) is None


def assert_plan_institute_scope(store, actor_id, institute_id: str) -> dict:
    person = require_manager(store, actor_id)
    scoped_inst = _scoped_institute(person)
    if scoped_inst is not None and institute_id != scoped_inst:
        raise HTTPException(403, "仅可配置本机构的定时质控计划")
    return person


def options(store, actor_id, *, institute_id=None, scope="final"):
    person = require_manager(store, actor_id)
    scoped_inst = _scoped_institute(person)
    if scoped_inst is not None and institute_id and institute_id != scoped_inst:
        raise HTTPException(403, "无权访问其他机构的定时质控选项")
    from ..clinical_source_policy import fixed_cdm
    from ..clinical_sources import ordinary_snapshot
    from ...database.clinical_connection import selected

    # 管理路由仍绑定业务库；只有临床筛选读取进入固定来源，退出后恢复。
    if fixed_cdm():
        with selected(ordinary_snapshot()):
            return _options(
                store,
                institute_id=institute_id,
                scope=scope,
                scoped_institute_id=scoped_inst,
            )
    return _options(
        store,
        institute_id=institute_id,
        scope=scope,
        scoped_institute_id=scoped_inst,
    )


def _options(store, *, institute_id, scope, scoped_institute_id=None):
    from ...database.models.cdm import InpatRegistration, MedicalRecordFrontpage
    from ..clinical_read import clinical_query
    from ..qc_workspace.record_repository import RecordRepository
    from ..qc_rule_sets import list_sichuan_rule_sets

    from ...database.clinical_connection import configured
    from ..running_qc_inpatient_adapter import (
        InpatientRosterAdapterError,
        get_active_inpatient_roster_adapter,
    )

    effective_query_institute = institute_id or scoped_institute_id
    inpatient_adapter = get_active_inpatient_roster_adapter() if str(scope or "").strip().lower() == "running" else None
    if inpatient_adapter is not None:
        try:
            inpatient_opts = inpatient_adapter.list_institutes_and_departments(
                institute_id=effective_query_institute
            )
        except InpatientRosterAdapterError as exc:
            raise HTTPException(exc.status_code, exc.user_message) from exc
        institutes = inpatient_opts["institutes"]
        filters = {"departments": inpatient_opts["departments"]}
    elif configured():
        from ..clinical_case_catalog import schedule_options

        clinical_options = schedule_options(scope=scope, institute_id=effective_query_institute)
        institutes = clinical_options["institutes"]
        filters = clinical_options
    else:
        with store.sessions() as session:
            institutes = sorted(
                {
                    str(row[0]).strip()
                    for model in (InpatRegistration, MedicalRecordFrontpage)
                    for row in clinical_query(session, model.institute_id).distinct().all()
                    if row[0] and str(row[0]).strip()
                }
            )
        filters = (
            RecordRepository(session_factory=store.sessions).get_record_filters(
                scope=scope, department=None, institute_id=effective_query_institute
            )
            if effective_query_institute
            else {"departments": []}
        )
    if scoped_institute_id is not None:
        institutes = [item for item in institutes if item == scoped_institute_id]
        if not institutes:
            filters = {"departments": []}
    if institute_id and institute_id not in institutes:
        raise HTTPException(422, "请选择已同步机构")
    return {
        "institutes": institutes,
        "departments": filters["departments"],
        "rule_sets": [
            {
                "key": item["rule_set_key"],
                "name": item["rule_set_name"],
                "scope": item["scope"],
                "description": item["description"],
            }
            for item in list_sichuan_rule_sets()
            if item["rule_set_key"] != "luxian_0916_qc_v1"
        ],
    }


def validate_definition(store, actor_id, data: PlanInput):
    assert_plan_institute_scope(store, actor_id, data.institute_id)
    selected = data.model_dump()
    choices = options(store, actor_id, institute_id=data.institute_id, scope=data.scope)
    if data.department and data.department not in choices["departments"]:
        raise HTTPException(422, "所选科室不在当前机构和场景中")
    from ..qc_rule_sets import get_sichuan_rule_set
    from ..luxian_0609.phase_scope import get_luxian_0609_acceptance_only_rule_ids

    rule_set = get_sichuan_rule_set(data.rule_set_key)
    if rule_set is None or data.rule_set_key == "luxian_0916_qc_v1":
        raise HTTPException(422, "未知质控规则集")
    if (
        rule_set.scope not in (None, "", "all", data.scope)
        and data.rule_set_key != "luxian_0609_qc_v1"
    ):
        raise HTTPException(422, "规则集与病历场景不一致")
    if data.rule_ids and data.rule_set_key != "luxian_0609_qc_v1":
        raise HTTPException(422, "该规则集仅支持整套定时运行")
    if (
        len(data.rule_ids) != len(set(data.rule_ids))
        or not set(data.rule_ids).issubset(rule_set.rule_ids)
        or set(data.rule_ids) & set(get_luxian_0609_acceptance_only_rule_ids())
    ):
        raise HTTPException(422, "规则选择不在正式可运行范围")
    if data.scope == "running" and data.rule_set_key == "luxian_0609_qc_v1":
        terminal_only = _running_excluded_terminal_rule_ids()
        if data.rule_ids and (set(data.rule_ids) & terminal_only):
            raise HTTPException(422, "运行病历质控计划不可包含终末专属规则（E组）")
        if data.rule_ids:
            filtered = _filter_running_rule_ids(data.rule_ids)
            if not filtered:
                raise HTTPException(422, "所选规则均不在运行病历适用可执行范围内（已被阻断或暂停）")
    return selected


def project_plan(row):
    def iso(value):
        return value.replace(tzinfo=timezone.utc).isoformat() if value else None

    definition = json.loads(row["definition_json"])
    definition.setdefault("evaluation_cutoff_time", DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME)
    definition.setdefault("trigger_mode", "scheduled")
    return {
        "id": row["id"],
        **definition,
        "run_time": definition.get("time_of_day"),
        "enabled": row["enabled"],
        "revision": row["revision"],
        "next_run_at": iso(row["next_due"]),
        "last_status": row["last_status"],
        "last_job_id": row["last_job_id"],
    }


def project_run(row):
    return {
        "id": row["id"],
        "local_date": row["local_date"],
        "state": row["state"],
        "scheduled_for": row["scheduled_for"].replace(tzinfo=timezone.utc).isoformat(),
        "job_id": row["job_id"] if row["state"] == "submitted" else None,
        "reason": row["reason"],
        "attempts": row["attempts"],
    }


class BatchAdmission:
    """复用手工入口的规则/快照/Gateway/Outbox/旧Worker链。"""

    def __init__(self, store):
        self.store = store

    def job_status(self, job_id):
        from ..custom_qc_workspace_service import CustomQCWorkspaceService, _session

        workspace = CustomQCWorkspaceService(readonly=True)
        with _session() as session:
            status = session.execute(
                sa.select(workspace._batch_job_table.c.status).where(
                    workspace._batch_job_table.c.id == job_id
                )
            ).scalar_one_or_none()
        return status or "missing"

    def verify_running_source_availability(
        self,
        definition: dict,
        *,
        running_as_of: str | None = None,
    ) -> dict:
        """执行运行质控批量调度前校验独立在院数据源可用性；不可用时抛 503 延迟恢复，禁止回退出院库。"""
        from ...database import clinical_connection
        from ..running_qc_inpatient_adapter import (
            InpatientRosterAdapterError,
            get_active_inpatient_roster_adapter,
            is_inpatient_roster_adapter_enabled,
        )

        adapter = get_active_inpatient_roster_adapter()
        if adapter is not None or is_inpatient_roster_adapter_enabled():
            if adapter is None:
                raise HTTPException(
                    503,
                    "独立在院数据源只读适配器尚未就绪，已拒绝回退出院库，待恢复后重试",
                )
            try:
                probe = adapter.probe_availability(running_as_of)
            except InpatientRosterAdapterError as exc:
                raise HTTPException(exc.status_code, exc.user_message) from exc
            return {
                **probe,
                "inpatient_adapter": True,
            }

        selection = clinical_connection.current_selection()
        if isinstance(selection, dict) and selection.get("id"):
            return {
                "available": True,
                "source_id": str(selection.get("id")),
            }
        if clinical_connection.configured():
            try:
                engine = clinical_connection.get_engine()
                with engine.connect() as conn:
                    conn.execute(sa.text("SELECT 1"))
            except Exception as exc:
                raise HTTPException(503, "运行质控临床数据源暂不可用，待恢复后重试") from exc
            return {"available": True, "source_id": "independent_cdm"}
        return {"available": True, "source_id": "legacy_pg"}

    async def submit(self, claimed, run):
        from ...routers.qc_sichuan import (
            admit_workspace_batch_job,
            SichuanWorkspaceBatchJobCreateRequest,
            get_qc_service,
            _run_sichuan_workspace_batch_job,
        )
        from ..custom_qc_workspace_service import CustomQCWorkspaceService
        from ..detached_task_runner import submit_detached_task
        from ..qc_dispatch.dispatcher import should_submit_detached_qc_task
        from ..product_activation import get_product_activation_service
        from ..qc_rule_sets import get_sichuan_rule_set

        workspace = CustomQCWorkspaceService(readonly=True)
        existing = workspace.get_scheduled_batch_job(scheduled_run_id=run["id"])
        if existing:
            if existing["created_by"] != claimed["owner_id"]:
                raise HTTPException(403, "计划任务账号不匹配")
            try:
                require_manager(self.store, claimed["owner_id"])
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
                # 只补登记先前已接纳的任务，保留重叠保护；账号失效不重新投递。
                return existing["id"]
            get_product_activation_service().enforce()
            if existing["status"] == "queued" and should_submit_detached_qc_task(
                existing
            ):
                # 重复投递仍由原Worker领取CAS控制；不新建任务或重置结果。
                submit_detached_task(
                    "daily_qc_recover", _run_sichuan_workspace_batch_job, existing["id"]
                )
            return existing["id"]
        person = require_manager(self.store, claimed["owner_id"])
        get_product_activation_service().enforce()
        current = self.store.current(claimed["id"])
        if not current or not current["enabled"]:
            raise HTTPException(409, "schedule_disabled")
        definition = json.loads(run["definition_json"])
        scoped_inst = _scoped_institute(person)
        if scoped_inst is not None and definition.get("institute_id") != scoped_inst:
            raise HTTPException(403, "计划机构超出管理员授权范围")
        is_running_scope = str(definition.get("scope") or "").strip().lower() == "running"
        local_day = date.fromisoformat(run["local_date"])
        running_as_of = (
            evaluation_cutoff_datetime(local_day, definition).isoformat(timespec="seconds")
            if is_running_scope
            else None
        )
        source_check = None
        if is_running_scope:
            source_check = self.verify_running_source_availability(
                definition, running_as_of=running_as_of
            )
        start, end = effective_date_window(local_day, definition)
        explicit_rule_ids = [
            str(r).strip() for r in (definition.get("rule_ids") or []) if str(r).strip()
        ]
        effective_rule_ids = list(explicit_rule_ids)
        if is_running_scope and definition.get("rule_set_key") == "luxian_0609_qc_v1":
            if explicit_rule_ids:
                effective_rule_ids = _filter_running_rule_ids(explicit_rule_ids)
                if not effective_rule_ids:
                    raise HTTPException(
                        422,
                        "所选规则均不在运行病历适用可执行范围内（已被阻断或暂停），已拒绝调度执行",
                    )
            else:
                rule_set = get_sichuan_rule_set(definition["rule_set_key"])
                effective_rule_ids = _filter_running_rule_ids(
                    list(rule_set.rule_ids) if rule_set else []
                )
        payload = SichuanWorkspaceBatchJobCreateRequest(
            rule_set_key=definition["rule_set_key"],
            rule_ids=effective_rule_ids if (effective_rule_ids or explicit_rule_ids) else None,
            scope=definition["scope"],
            department=definition["department"] or None,
            date_field=definition["date_field"],
            start_date=start,
            end_date=end,
            run_mode="parallel",
        )
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/internal/daily-qc",
                "headers": [],
            }
        )
        scheduled_origin = {
            "run_id": run["id"],
            "plan_id": claimed["id"],
            "scheduled_for": run["scheduled_for"]
            .replace(tzinfo=timezone.utc)
            .isoformat(),
            "institute_id": definition["institute_id"],
            "max_records": definition["max_records"],
            "trigger_mode": definition.get("trigger_mode") or "scheduled",
        }
        if is_running_scope:
            from .contracts import RUNNING_BATCH_SHARD_SIZE

            scheduled_origin.update(
                {
                    "evaluation_cutoff_time": definition.get("evaluation_cutoff_time")
                    or DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
                    "running_as_of": running_as_of,
                    "qc_date": run["local_date"],
                    "no_admission_date_window": True,
                    "shard_size": RUNNING_BATCH_SHARD_SIZE,
                    "excluded_terminal_rule_ids": sorted(_running_excluded_terminal_rule_ids()),
                    **(
                        {"source_id": source_check["source_id"]}
                        if isinstance(source_check, dict) and source_check.get("source_id")
                        else {}
                    ),
                    **(
                        {
                            "inpatient_source_mode": "inpatient_roster_v1",
                            "inpatient_roster_batch_id": source_check.get("batch_id"),
                            "inpatient_roster_sha256": source_check.get("sha256"),
                            "inpatient_roster_observed_at": source_check.get("observed_at"),
                        }
                        if isinstance(source_check, dict) and source_check.get("inpatient_adapter")
                        else {}
                    ),
                }
            )
        result = await admit_workspace_batch_job(
            request,
            payload,
            {**person, "roles": list(person["roles"])},
            await get_qc_service(),
            scheduled_origin=scheduled_origin,
        )
        job_id = result["data"]["id"]
        if job_id != run["job_id"]:
            raise RuntimeError("scheduled_job_identity_mismatch")
        return job_id


async def tick(store, admission, now=None, *, limit=20):
    """每轮至多处理20个计划；不重试任何已经完成的临床任务。"""
    now = now or datetime.now(timezone.utc)
    states = []
    for _ in range(limit):
        claimed = store.claim(now)
        if not claimed:
            break
        run = None
        try:
            status = (
                admission.job_status(claimed["last_job_id"])
                if claimed["last_job_id"]
                else None
            )
            if status in {"completed", "failed"}:
                try:
                    from ..workstation.qc_home_snapshot_store import (
                        schedule_qc_home_snapshot_warmup,
                    )

                    claimed_def = json.loads(claimed.get("definition_json") or "{}")
                    schedule_qc_home_snapshot_warmup(
                        reason="daily_qc_schedule_terminal",
                        institute_id=claimed_def.get("institute_id"),
                    )
                except Exception:
                    pass
            run = store.prepare(claimed, now, previous_job_status=status)
            if run is None:
                continue
            if run["state"] != "submitting":
                store.release(claimed)
                states.append(run["state"])
                continue
            if (utc_naive(now) - run["scheduled_for"]).total_seconds() > 3600:
                # 旧回执可以补登记；过期且尚未建任务的周期不能在恢复时补发。
                if admission.job_status(run["job_id"]) == "missing":
                    store.finish(claimed, run["id"], "missed", now, reason="missed")
                    states.append("missed")
                    continue
            if run["attempts"] > 3:
                # 只查固定ID：创建成功但回执丢失仍可收口；禁止借恢复重复开新轮。
                if admission.job_status(run["job_id"]) == "missing":
                    store.finish(
                        claimed,
                        run["id"],
                        "failed",
                        now,
                        reason="recovery_budget_exhausted",
                    )
                    states.append("failed")
                    continue
            job_id = await admission.submit(claimed, run)
            store.finish(claimed, run["id"], "submitted", now, job_id=job_id)
            states.append("submitted")
        except HTTPException as exc:
            if exc.status_code >= 500 and run is not None:
                store.defer(claimed, run["id"], now)
                states.append("pending_recovery")
                continue
            state = (
                "empty"
                if exc.status_code == 422
                and exc.detail == "当前筛选条件下没有可执行病历"
                else "failed"
            )
            reason = (
                "empty"
                if state == "empty"
                else "disabled"
                if exc.detail == "schedule_disabled"
                else "permission_denied"
                if exc.status_code == 403
                else "admission_rejected"
            )
            if run:
                store.finish(claimed, run["id"], state, now, reason=reason)
            states.append(state)
        except Exception:
            # 异常可能发生在任务已提交后：保留pending，租约到期再按固定ID恢复。
            if run is not None:
                store.defer(claimed, run["id"], now)
            states.append("pending_recovery")
        finally:
            if run is None or run["state"] != "submitting":
                store.release(claimed)
    return states

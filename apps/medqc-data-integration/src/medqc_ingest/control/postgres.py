"""独立控制库仓储：范围校验、事务领取、token隔离、差量持久化和不变事件历史。"""

from __future__ import annotations

import copy
import importlib
import re
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from medqc_ingest.config import PassfilePostgresSettings
from medqc_ingest.control.memory import MemoryJobRepository, canonical, iso, utc
from medqc_ingest.control.models import ControlError

_LOCK = (20261101, 4001)


def validate_control_database(name: str) -> str:
    if not re.fullmatch(r"medqc_sync_control(?:_acceptance_[0-9]{14})?", name):
        raise ControlError("database_scope", "control.database", 400)
    return name


def _uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        raise ControlError("invalid_identifier", "control.identifier", 400) from None


class PostgresJobRepository:
    """共享Memory状态机，但每次只锁定/载入受影响的作业或计划，不扫描全部历史。"""

    def __init__(self, settings: PassfilePostgresSettings) -> None:
        validate_control_database(settings.database)
        if settings.host not in {"127.0.0.1", "::1", "localhost"} or settings.user in {
            "postgres",
            "medqc_owner",
            "medqc_control_owner",
        }:
            raise ControlError("runtime_identity", "control.repository_settings", 400)
        if not isinstance(settings, PassfilePostgresSettings):
            raise ControlError("passfile_required", "control.repository_settings", 400)
        self.settings = settings

    def _connect(self, readonly: bool) -> Any:
        driver = importlib.import_module("psycopg2")
        connection = driver.connect(
            **self.settings.connection_kwargs(),
            application_name="medqc_sync_control",
            options="-c timezone=UTC -c default_transaction_read_only="
            + ("on" if readonly else "off"),
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT current_database(),session_user,current_user,"
                    "current_setting('transaction_read_only')"
                )
                row = cursor.fetchone()
                if row != (
                    self.settings.database,
                    self.settings.user,
                    self.settings.user,
                    "on" if readonly else "off",
                ):
                    raise ControlError("runtime_identity", "control.repository_connection", 503)
            # 001不能接受新版任务；ready、读取、提交和领取共享同一前置检查。
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT column_name,data_type FROM information_schema.columns "
                    "WHERE table_schema='sync_control' AND table_name='job' "
                    "AND column_name IN ('binding_identity','next_retry_at')"
                )
                if dict(cursor.fetchall()) != {
                    "binding_identity": "character varying",
                    "next_retry_at": "timestamp with time zone",
                }:
                    raise ControlError("migration_required", "control.requires_002", 503)
            connection.rollback()
            return connection
        except BaseException:
            connection.close()
            raise

    @staticmethod
    def _load_day_work(
        cursor: Any, store: MemoryJobRepository, day: str, interfaces: Sequence[str]
    ) -> None:
        # 同一条语句取得一致快照。按日期筛实际单元，同时保留有任务声明但无单元的异常作业。
        cursor.execute(
            """
            WITH day_units AS (
                SELECT job_id, jsonb_agg(record_json) AS units
                FROM sync_control.job_unit
                WHERE record_json->>'interface_name'=ANY(%(names)s)
                  AND (record_json->>'source_date'=%(day)s OR record_json->>'source_date' IS NULL)
                GROUP BY job_id
            )
            SELECT j.record_json, u.units
            FROM sync_control.job j LEFT JOIN day_units u USING(job_id)
            WHERE ((j.record_json->'request'->'interfaces' ?| %(names)s OR u.units IS NOT NULL)
                   AND (j.record_json->'request'->>'start_date' IS NULL
                       OR j.record_json->'request'->>'end_date' IS NULL
                       OR %(day)s BETWEEN j.record_json->'request'->>'start_date'
                                     AND j.record_json->'request'->>'end_date'))
               OR u.units @> jsonb_build_array(jsonb_build_object('source_date',%(day)s::text))
            """,
            {"day": day, "names": list(interfaces)},
        )
        for job, units in cursor.fetchall():
            store.jobs[job["job_id"]] = job
            for unit in units or ():
                store.job_units[unit["unit_id"]] = unit

    @staticmethod
    def _load_day_marker(
        cursor: Any, store: MemoryJobRepository, schedule_id: str, day: str
    ) -> None:
        cursor.execute(
            "SELECT record_json FROM sync_control.event WHERE schedule_id=%s "
            "AND record_json->>'kind'='partial_day_recorded' "
            "AND record_json->'details'->>'day'=%s",
            (schedule_id, day),
        )
        store.events = [r[0] for r in cursor.fetchall()]

    def _load(self, connection: Any, method: str, args: tuple[Any, ...]) -> MemoryJobRepository:
        with connection.cursor() as cursor:
            if method not in {
                "get_job",
                "list_jobs",
                "units",
                "list_recovery",
                "list_schedules",
                "get_schedule",
                "due_schedules",
                "partial_day_inventory",
                "partial_day_recorded",
            }:
                if method == "submit" and args[2].startswith("schedule:diagnosis-followup:"):
                    cursor.execute("SET LOCAL lock_timeout='150ms'")
                else:
                    cursor.execute("SET LOCAL lock_timeout='10s'")
                cursor.execute("SELECT pg_advisory_xact_lock(%s,%s)", _LOCK)
            cursor.execute("SELECT clock_timestamp()")
            now: datetime = cursor.fetchone()[0]
            store = MemoryJobRepository(clock=lambda: now)
            if method == "partial_day_inventory":
                self._load_day_work(cursor, store, args[0], args[1])
                return store
            if method in {"partial_day_recorded", "enqueue_partial_day"}:
                schedule_id = _uuid(args[0])
                day = args[1] if method == "partial_day_recorded" else args[2]
                if method == "enqueue_partial_day":
                    cursor.execute(
                        "SELECT record_json FROM sync_control.schedule "
                        "WHERE schedule_id=%s FOR UPDATE",
                        (schedule_id,),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        raise ControlError("not_found", "control.schedule", 404)
                    store.schedules[schedule_id] = row[0]
                self._load_day_marker(cursor, store, schedule_id, day)
                if method == "enqueue_partial_day" and not store.events:
                    # 与普通 submit/claim 共用事务级 advisory lock，并阻止其他连接直接修改候选行。
                    cursor.execute(
                        "LOCK TABLE sync_control.job, sync_control.job_unit "
                        "IN SHARE ROW EXCLUSIVE MODE"
                    )
                    names = store.schedules[schedule_id]["config"]["request"]["interfaces"]
                    self._load_day_work(cursor, store, day, names)
                return store
            job_where, schedule_where = "false", "false"
            job_args: tuple[Any, ...] = ()
            schedule_args: tuple[Any, ...] = ()
            if method == "submit":
                job_where, job_args = "idempotency_key=%s", (args[2],)
                if args[2].startswith("schedule:diagnosis-followup:"):
                    # 同一周期与出院日不能因执行身份变化而绕过旧任务预算。
                    prefix = args[2].rsplit(":", 2)[0]
                    job_where = "idempotency_key LIKE %s"
                    job_args = (prefix + ":%:" + args[0]["start_date"],)
            elif method == "enqueue_discharge_roster":
                job_where = (
                    "record_json->>'source'='schedule' AND "
                    "record_json->'request'->>'start_date'=%s AND "
                    "record_json->'request'->'daily_dual_evidence'->>'four_documents'='true' AND "
                    "record_json->'request'->'interfaces'->>0=%s"
                )
                job_args = (args[0]["start_date"], args[0]["interfaces"][0])
            elif method == "claim":
                job_where = (
                    "status IN ('running','recovery_required') OR job_id=(SELECT job_id "
                    "FROM sync_control.job WHERE status='queued' "
                    "OR (status='failed' AND next_retry_at<=clock_timestamp() "
                    "AND (record_json->>'attempt_count')::int<=%s "
                    "AND (record_json->>'attempt_count')::int<="
                    "COALESCE((record_json->'retry_policy'->>'limit')::int,0) "
                    "AND NOT COALESCE((record_json->>'cancel_requested')::boolean,false)) "
                    "ORDER BY starts_with(idempotency_key,'schedule:diagnosis-followup:'),"
                    "created_at,job_id LIMIT 1)"
                )
                job_args = (args[2] if len(args) > 2 else 2,)
            elif method == "list_jobs":
                if type(args[0]) is not int or not 1 <= args[0] <= 200:
                    raise ControlError("invalid_limit", "control.list", 400)
                job_where = (
                    "job_id IN (SELECT job_id FROM sync_control.job "
                    "ORDER BY created_at DESC,job_id DESC LIMIT %s)"
                )
                job_args = (args[0],)
            elif method == "list_recovery":
                job_where = "status='recovery_required'"
            elif method in {
                "get_job",
                "units",
                "heartbeat",
                "cancel",
                "retry",
                "retry_transient",
                "start_unit",
                "finish_unit",
                "finish_job",
                "mark_recovery",
                "reconcile",
                "bind_execution",
            }:
                job_where, job_args = "job_id=%s", (_uuid(args[0]),)
            elif method == "list_schedules":
                schedule_where = "true"
            elif method == "due_schedules":
                schedule_where, schedule_args = "enabled AND next_fire_at<=%s", (iso(utc(args[0])),)
            elif method in {
                "get_schedule",
                "update_schedule",
                "save_disabled_schedule",
                "set_schedule_enabled",
                "enqueue_schedule",
            }:
                schedule_where, schedule_args = "schedule_id=%s", (_uuid(args[0]),)
            cursor.execute(
                "SELECT record_json || jsonb_build_object('lease_expires_at',lease_expires_at, "
                "'binding_identity',binding_identity,'next_retry_at',next_retry_at) "
                "FROM sync_control.job WHERE " + job_where,
                job_args,
            )
            store.jobs = {row[0]["job_id"]: row[0] for row in cursor.fetchall()}
            job_ids = list(store.jobs)
            if job_ids:
                cursor.execute(
                    "SELECT record_json FROM sync_control.job_unit WHERE job_id=ANY(%s::uuid[])",
                    (job_ids,),
                )
                store.job_units = {row[0]["unit_id"]: row[0] for row in cursor.fetchall()}
                if method not in {"get_job", "list_jobs", "units", "list_recovery"}:
                    cursor.execute(
                        "SELECT record_json FROM sync_control.job_attempt "
                        "WHERE job_id=ANY(%s::uuid[])",
                        (job_ids,),
                    )
                    store.attempts = {row[0]["attempt_id"]: row[0] for row in cursor.fetchall()}
            cursor.execute(
                "SELECT record_json FROM sync_control.schedule WHERE " + schedule_where,
                schedule_args,
            )
            store.schedules = {row[0]["schedule_id"]: row[0] for row in cursor.fetchall()}
            if method == "enqueue_schedule":
                request = args[3]
                day = request.get("start_date")
                if (
                    day
                    and request.get("end_date") == day
                    and request.get("profile") == "accepted_manual"
                ):
                    self._load_day_marker(cursor, store, _uuid(args[0]), day)
                cursor.execute(
                    "SELECT record_json FROM sync_control.schedule_fire "
                    "WHERE schedule_id=%s AND fire_at=%s",
                    (_uuid(args[0]), iso(utc(args[2]))),
                )
                store.fires = {
                    r[0]["schedule_id"] + ":" + iso(utc(r[0]["fire_at"])): r[0]
                    for r in cursor.fetchall()
                }
            return store

    @staticmethod
    def _snapshot(store: MemoryJobRepository) -> dict[str, Any]:
        return copy.deepcopy(
            {
                name: getattr(store, name)
                for name in (
                    "jobs",
                    "job_units",
                    "attempts",
                    "schedules",
                    "fires",
                )
            }
        )

    def _flush(self, connection: Any, before: dict[str, Any], store: MemoryJobRepository) -> None:
        specs = (
            (
                "jobs",
                "job",
                (
                    "job_id",
                    "idempotency_key",
                    "request_hash",
                    "status",
                    "created_at",
                    "updated_at",
                    "lease_expires_at",
                    "binding_identity",
                    "next_retry_at",
                ),
                ("job_id",),
            ),
            ("job_units", "job_unit", ("unit_id", "job_id", "sequence", "status"), ("unit_id",)),
            (
                "attempts",
                "job_attempt",
                ("attempt_id", "job_id", "number", "status"),
                ("attempt_id",),
            ),
            (
                "schedules",
                "schedule",
                ("schedule_id", "version", "enabled", "next_fire_at"),
                ("schedule_id",),
            ),
            (
                "fires",
                "schedule_fire",
                ("schedule_id", "fire_at", "job_id", "version"),
                ("schedule_id", "fire_at"),
            ),
        )
        with connection.cursor() as cursor:
            for attribute, table, columns, primary_key in specs:
                current = cast(dict[str, dict[str, Any]], getattr(store, attribute))
                for key, record in current.items():
                    if before[attribute].get(key) == record:
                        continue
                    fields = (*columns, "record_json")
                    updates = ",".join(
                        f"{field}=EXCLUDED.{field}" for field in fields if field not in primary_key
                    )
                    conflict = "DO NOTHING" if attribute == "fires" else f"DO UPDATE SET {updates}"
                    cursor.execute(
                        f"INSERT INTO sync_control.{table} ({','.join(fields)}) "
                        f"VALUES ({','.join('%s' for _ in fields)}) ON CONFLICT "
                        f"({','.join(primary_key)}) {conflict}",
                        tuple(record.get(field) for field in columns) + (canonical(record),),
                    )
                    if attribute == "fires" and cursor.rowcount != 1:
                        raise ControlError("schedule_conflict", "control.schedule_fire", 409)
            for event in store.events[before.get("event_count", 0) :]:
                cursor.execute(
                    "INSERT INTO sync_control.event "
                    "(event_id,job_id,schedule_id,created_at,record_json) VALUES (%s,%s,%s,%s,%s)",
                    (
                        event["event_id"],
                        event["job_id"],
                        event["schedule_id"],
                        event["at"],
                        canonical(event),
                    ),
                )

    def _call(self, method: str, *args: Any, readonly: bool = False, **kwargs: Any) -> Any:
        try:
            with closing(self._connect(readonly)) as connection, connection:
                store = self._load(connection, method, args)
                if readonly:
                    return getattr(store, method)(*args, **kwargs)
                before = self._snapshot(store)
                before["event_count"] = len(store.events)
                result = getattr(store, method)(*args, **kwargs)
                self._flush(connection, before, store)
                return result
        except ControlError:
            raise
        except Exception as exc:
            if (method == "submit" and args[2].startswith("schedule:diagnosis-followup:")
                    and getattr(exc, "pgcode", None) in {"55P03", "40001", "40P01"}):
                raise ControlError("diagnosis_submit_busy", "control.submit", 503) from None
            raise ControlError("storage_unavailable", "control.repository", 503) from None

    def submit(
        self, request: dict[str, Any], actor_id: str, idempotency_key: str, source: str = "manual"
    ) -> dict[str, Any]:
        return cast(
            dict[str, Any], self._call("submit", request, actor_id, idempotency_key, source)
        )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return cast(dict[str, Any] | None, self._call("get_job", job_id, readonly=True))

    def enqueue_discharge_roster(
        self, request: dict[str, Any], *, restored_policy: str | None = None
    ) -> dict[str, Any]:
        if restored_policy is not None and not (
            self.settings.host == "127.0.0.1"
            and 1024 < self.settings.port < 65536 and self.settings.port != 5432
            and re.fullmatch(r"medqc_sync_control_acceptance_[0-9]{14}", self.settings.database)
        ):
            raise ControlError("configuration_error", "runtime_isolated_control_target", 503)
        return cast(dict[str, Any], self._call(
            "enqueue_discharge_roster", request, restored_policy=restored_policy
        ))

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self._call("list_jobs", limit, readonly=True))

    def claim(
        self,
        worker_id: str,
        lease_seconds: int = 180,
        retry_limit: int = 2,
        retry_delays: tuple[float, ...] = (30.0, 120.0),
    ) -> dict[str, Any] | None:
        return cast(
            dict[str, Any] | None,
            self._call("claim", worker_id, lease_seconds, retry_limit, retry_delays),
        )

    def bind_execution(self, job_id: str, token: str, identity: str) -> bool:
        return cast(bool, self._call("bind_execution", job_id, token, identity))

    def heartbeat(self, job_id: str, token: str, lease_seconds: int = 180) -> bool:
        return cast(bool, self._call("heartbeat", job_id, token, lease_seconds))

    def cancel(self, job_id: str, actor_id: str) -> dict[str, Any]:
        return cast(dict[str, Any], self._call("cancel", job_id, actor_id))

    def retry(self, job_id: str, actor_id: str) -> dict[str, Any]:
        return cast(dict[str, Any], self._call("retry", job_id, actor_id))

    def retry_transient(self, job_id: str, actor_id: str, maximum: int = 2) -> bool:
        return cast(bool, self._call("retry_transient", job_id, actor_id, maximum))

    def due_retry_jobs(self, maximum: int = 2) -> list[str]:
        with closing(self._connect(True)) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT j.job_id::text FROM sync_control.job j WHERE j.status='failed' "
                # RX01b 无执行身份及任务级重试元数据，不自动拾取其历史失败单元。
                "AND j.record_json ? 'binding_identity' AND j.record_json ? 'next_retry_at' "
                "AND j.record_json->'request'->>'plan_version'='2' "
                "AND (COALESCE(j.record_json->'error'->>'failure_scope','')<>'global' "
                "OR j.record_json->'error'->>'retry_policy'='bounded') AND EXISTS("
                "SELECT 1 FROM sync_control.job_unit u WHERE u.job_id=j.job_id AND "
                "u.status='failed' AND u.record_json->'result'->>'retry_policy'='bounded' "
                "AND (u.record_json->>'execution_attempts')::int<=%s AND "
                "(u.record_json->>'retry_at')::timestamptz<=now()) "
                "ORDER BY j.created_at,j.job_id LIMIT 100",
                (maximum,),
            )
            return [row[0] for row in cursor.fetchall()]

    def latest_daily_cache_units(
        self,
        days: list[str],
        interfaces: tuple[str, ...] = ("web.mr", "web.daily_course_record"),
    ) -> list[dict[str, Any]]:
        with closing(self._connect(True)) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                WITH latest_extract AS (
                    SELECT DISTINCT ON (
                           e.record_json->>'source_date',e.record_json->>'interface_name')
                           e.job_id,e.status,e.record_json
                    FROM sync_control.job_unit e JOIN sync_control.job j USING(job_id)
                    WHERE e.record_json->>'phase'='extract'
                    AND e.record_json->>'source_date'=ANY(%s)
                    AND e.record_json->>'interface_name'=ANY(%s)
                    AND j.record_json->'request'->>'plan_version'='2'
                    AND j.record_json->'request'->>'mode'='replay'
                    AND NOT (j.record_json->'request' ? 'cohort_id')
                    ORDER BY e.record_json->>'source_date',e.record_json->>'interface_name',
                             j.created_at DESC,j.job_id DESC,e.sequence
                )
                SELECT p.record_json || jsonb_build_object(
                           'extract_batch',CASE WHEN e.status='succeeded'
                           THEN e.record_json->'result'->'batch_id' END)
                FROM latest_extract e JOIN sync_control.job_unit p ON p.job_id=e.job_id
                AND p.record_json->>'phase'='publish'
                AND p.record_json->>'source_date'=e.record_json->>'source_date'
                AND p.record_json->>'interface_name'=e.record_json->>'interface_name'
                """,
                (days, list(interfaces)),
            )
            return [row[0] for row in cursor.fetchall()]

    def units(self, job_id: str) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self._call("units", job_id, readonly=True))

    def partial_day_inventory(
        self, day: str, interfaces: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        return cast(
            dict[str, dict[str, Any]],
            self._call("partial_day_inventory", day, interfaces, readonly=True),
        )

    def partial_day_recorded(self, schedule_id: str, day: str) -> bool:
        return cast(bool, self._call("partial_day_recorded", schedule_id, day, readonly=True))

    def enqueue_partial_day(
        self,
        schedule_id: str,
        version: int,
        day: str,
        request: dict[str, Any] | None,
        expect_proofs: dict[str, Any],
        *,
        fire_at: str | None = None,
        next_fire: str | None = None,
    ) -> dict[str, Any] | None:
        return cast(
            dict[str, Any] | None,
            self._call(
                "enqueue_partial_day",
                schedule_id,
                version,
                day,
                request,
                expect_proofs,
                fire_at=fire_at,
                next_fire=next_fire,
            ),
        )

    def start_unit(self, job_id: str, token: str, unit_id: str) -> bool:
        return cast(bool, self._call("start_unit", job_id, token, unit_id))

    def finish_unit(
        self, job_id: str, token: str, unit_id: str, status: str, result: dict[str, Any]
    ) -> bool:
        return cast(bool, self._call("finish_unit", job_id, token, unit_id, status, result))

    def finish_job(
        self, job_id: str, token: str, status: str, error: dict[str, Any] | None = None
    ) -> bool:
        return cast(bool, self._call("finish_job", job_id, token, status, error))

    def mark_recovery(self, job_id: str, token: str, reason: str) -> bool:
        return cast(bool, self._call("mark_recovery", job_id, token, reason))

    def list_recovery(self) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self._call("list_recovery", readonly=True))

    def reconcile(
        self, job_id: str, actor_id: str, decision: str, proof: dict[str, Any]
    ) -> dict[str, Any]:
        return cast(dict[str, Any], self._call("reconcile", job_id, actor_id, decision, proof))

    def create_schedule(self, config: dict[str, Any], actor_id: str) -> dict[str, Any]:
        return cast(dict[str, Any], self._call("create_schedule", config, actor_id))

    def save_disabled_schedule(
        self, schedule_id: str, version: int | None, config: dict[str, Any], actor_id: str
    ) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            self._call("save_disabled_schedule", schedule_id, version, config, actor_id),
        )

    def list_schedules(self) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self._call("list_schedules", readonly=True))

    def get_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        return cast(dict[str, Any] | None, self._call("get_schedule", schedule_id, readonly=True))

    def update_schedule(
        self, schedule_id: str, version: int, changes: dict[str, Any], actor_id: str
    ) -> dict[str, Any]:
        return cast(
            dict[str, Any], self._call("update_schedule", schedule_id, version, changes, actor_id)
        )

    def set_schedule_enabled(
        self, schedule_id: str, version: int, enabled: bool, actor_id: str
    ) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            self._call("set_schedule_enabled", schedule_id, version, enabled, actor_id),
        )

    def due_schedules(self, now: str) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], self._call("due_schedules", now, readonly=True))

    def enqueue_schedule(
        self,
        schedule_id: str,
        version: int,
        fire_at: str,
        request: dict[str, Any],
        next_fire_at: str,
    ) -> dict[str, Any] | None:
        return cast(
            dict[str, Any] | None,
            self._call("enqueue_schedule", schedule_id, version, fire_at, request, next_fire_at),
        )

    def close(self) -> None:
        """连接均由单次操作拥有；无常驻连接需要关闭。"""


def initialize_control(
    connection: Any,
    database: str,
    *,
    owner: str = "medqc_owner",
    worker_role: str = "medqc_job_worker",
    api_role: str = "medqc_job_api",
) -> None:
    validate_control_database(database)
    roles: Sequence[str] = (owner, worker_role, api_role)
    if (
        any(not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", role) for role in roles)
        or len(set(roles)) != 3
    ):
        raise ControlError("invalid_role", "control.initialize_roles", 400)
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "control_migrations/001_job_control.sql"
    if not path.is_file():
        path = Path(__file__).resolve().parent / "migrations/001_job_control.sql"
    body = path.read_text(encoding="utf-8")
    reliability = path.with_name("002_execution_identity_retry.sql").read_text(encoding="utf-8")
    if not reliability.startswith("BEGIN;") or not reliability.rstrip().endswith("COMMIT;"):
        raise ControlError("migration_contract", "control.initialize", 500)
    if not body.startswith("BEGIN;") or not body.rstrip().endswith("COMMIT;"):
        raise ControlError("migration_contract", "control.initialize", 500)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(),current_setting('transaction_read_only')")
            if cursor.fetchone() != (database, "off"):
                raise ControlError("database_scope", "control.initialize_identity", 400)
            cursor.execute(
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname<>'information_schema' "
                "AND c.relkind IN ('r','p','v','m','S')"
            )
            if cursor.fetchone()[0]:
                raise ControlError("database_not_empty", "control.initialize", 409)
            cursor.execute(
                "SELECT rolname,rolcanlogin,rolsuper,rolcreatedb,rolcreaterole,rolbypassrls,"
                "rolreplication FROM pg_roles WHERE rolname=ANY(%s)",
                (list(roles),),
            )
            actual = {r[0]: r[1:] for r in cursor.fetchall()}
            if actual != {
                owner: (False, False, False, False, False, False),
                worker_role: (True, False, False, False, False, False),
                api_role: (True, False, False, False, False, False),
            }:
                raise ControlError("role_contract", "control.initialize_roles", 400)
            for runtime_role in (worker_role, api_role):
                cursor.execute("SELECT pg_has_role(%s,%s,'MEMBER')", (runtime_role, owner))
                if cursor.fetchone()[0]:
                    raise ControlError("runtime_is_owner", "control.initialize_roles", 400)
            cursor.execute(f'SET LOCAL ROLE "{owner}"')
            cursor.execute(body[len("BEGIN;") :].rstrip()[: -len("COMMIT;")])
            cursor.execute(reliability[len("BEGIN;") :].rstrip()[: -len("COMMIT;")])
            for role in (worker_role, api_role):
                cursor.execute(f'GRANT CONNECT ON DATABASE "{database}" TO "{role}"')
                cursor.execute(f'GRANT USAGE ON SCHEMA sync_control TO "{role}"')
                cursor.execute(f'GRANT SELECT ON ALL TABLES IN SCHEMA sync_control TO "{role}"')
                cursor.execute(f'GRANT INSERT ON sync_control.event TO "{role}"')
                for table in ("job", "job_unit", "schedule"):
                    cursor.execute(f'GRANT INSERT,UPDATE ON sync_control.{table} TO "{role}"')
            cursor.execute(f'GRANT INSERT,UPDATE ON sync_control.job_attempt TO "{worker_role}"')
            cursor.execute(f'GRANT INSERT ON sync_control.schedule_fire TO "{worker_role}"')
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def upgrade_control_reliability(
    connection: Any, database: str, *, owner: str = "medqc_owner"
) -> None:
    """显式升级已存在的001控制库；不创建库/角色，不迁入任何数据面内容。"""
    validate_control_database(database)
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", owner):
        raise ControlError("invalid_role", "control.upgrade_owner", 400)
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[3] / "control_migrations/002_execution_identity_retry.sql"
    )
    if not path.is_file():
        path = Path(__file__).resolve().parent / "migrations/002_execution_identity_retry.sql"
    body = path.read_text(encoding="utf-8")
    if not body.startswith("BEGIN;") or not body.rstrip().endswith("COMMIT;"):
        raise ControlError("migration_contract", "control.upgrade", 500)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(),current_setting('transaction_read_only')")
            if cursor.fetchone() != (database, "off"):
                raise ControlError("database_scope", "control.upgrade_identity", 400)
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema='sync_control' AND table_type='BASE TABLE'"
            )
            if {r[0] for r in cursor.fetchall()} != {
                "job",
                "job_unit",
                "job_attempt",
                "schedule",
                "schedule_fire",
                "event",
            }:
                raise ControlError("migration_contract", "control.upgrade_schema", 409)
            cursor.execute(
                "SELECT rolcanlogin,rolsuper,rolcreatedb,rolcreaterole,rolbypassrls,"
                "rolreplication FROM pg_roles WHERE rolname=%s",
                (owner,),
            )
            if cursor.fetchone() != (False, False, False, False, False, False):
                raise ControlError("role_contract", "control.upgrade_owner", 400)
            cursor.execute(f'SET LOCAL ROLE "{owner}"')
            cursor.execute(body[len("BEGIN;") :].rstrip()[: -len("COMMIT;")])
        connection.commit()
    except BaseException:
        connection.rollback()
        raise

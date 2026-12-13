"""已保存任务结果的持久提醒；不参与执行判定或 Canonical 结果读取。"""

import json
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import MetaData, Table, and_, exists, inspect, or_, select, update

from ..database import connection as db_connection
from .defect_rectification_service import _effective_persistent_roles
from .user_scope_owner import user_owner_options
from .sample_validation_rule_sets import is_workspace_batch_draft_id

SOURCE = "v5_qc_result_ready"
ROLES = {"admin", "qc_manager", "qc_staff", "sync_admin", "super_admin"}


def _qc_schema(connection) -> str | None:
    if connection.dialect.name == "sqlite":
        return None
    return (
        "qc"
        if str(getattr(db_connection, "DB_SCHEMA_MODE", "") or "").strip().lower()
        == "split"
        else None
    )


def result_tables(session):
    connection = session.connection()
    schema = _qc_schema(connection)
    inspector = inspect(connection)
    names = ("custom_qc_batch_jobs", "luxian_0609_record_result_envelopes")
    if not all(inspector.has_table(name, schema=schema) for name in names):
        return None
    metadata = MetaData()
    tables = tuple(
        Table(name, metadata, schema=schema, autoload_with=connection) for name in names
    )
    required = (
        {"id", "created_by", "status", "parent_job_id", "scene"},
        {
            "id",
            "job_id",
            "root_job_id",
            "created_by",
            "result_count",
            "institute_id",
            "patient_id",
            "visit_id",
        },
    )
    return (
        tables
        if all(keys <= set(table.c.keys()) for table, keys in zip(tables, required))
        else None
    )


def _parse_json_dict(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _is_deliverable_job(job_row) -> tuple[bool, bool]:
    """返回 (是否允许发布结果就绪通知, 是否为部分完成)。"""
    status = str(job_row.get("status") or "").strip().lower()
    if status == "completed":
        return True, False
    if status == "failed":
        summary = _parse_json_dict(job_row.get("summary_json"))
        if str(summary.get("execution_status") or "").strip().lower() == "partial_failed":
            return True, True
    return False, False


def _collect_retry_lineage_job_ids(session, *, jobs, current_job_row, recipient_id) -> set[str]:
    """沿 retry_lineage 收集同一拥有者的前序血缘任务 ID（不含当前任务）。"""
    current_job_id = str(current_job_row.get("id") or "").strip()
    filters = _parse_json_dict(current_job_row.get("filters_json"))
    lineage = filters.get("retry_lineage")
    if not isinstance(lineage, dict):
        return set()
    root_job_id = str(lineage.get("root_job_id") or "").strip()
    source_job_id = str(lineage.get("source_job_id") or "").strip()
    if not root_job_id and not source_job_id:
        return set()
    queue = [jid for jid in (source_job_id, root_job_id) if jid and jid != current_job_id]
    visited = {current_job_id}
    lineage_ids: set[str] = set()
    while queue and len(visited) < 64:
        candidate_id = queue.pop(0)
        if candidate_id in visited:
            continue
        visited.add(candidate_id)
        candidate = (
            session.execute(
                select(jobs.c.id, jobs.c.created_by, jobs.c.filters_json).where(
                    jobs.c.id == candidate_id
                )
            )
            .mappings()
            .first()
        )
        if candidate is None or candidate["created_by"] != recipient_id:
            continue
        lineage_ids.add(str(candidate["id"]))
        cand_lineage = _parse_json_dict(candidate.get("filters_json")).get("retry_lineage")
        if isinstance(cand_lineage, dict):
            for key in ("source_job_id", "root_job_id"):
                next_id = str(cand_lineage.get(key) or "").strip()
                if next_id and next_id not in visited:
                    queue.append(next_id)
    return lineage_ids


def ready_predicate(session, actor, notification):
    if not actor["roles"] & ROLES:
        return False
    tables = result_tables(session)
    if not tables:
        return False
    jobs, envelopes = tables
    status_ready = jobs.c.status == "completed"
    if "summary_json" in jobs.c:
        # 仅放行真正落有可交付信封的部分完成任务（partial_failed），绝不放行纯失败、已取消或无信封任务。
        partial_failed_marker = or_(
            jobs.c.summary_json.contains('"execution_status": "partial_failed"'),
            jobs.c.summary_json.contains('"execution_status":"partial_failed"'),
        )
        status_ready = or_(
            jobs.c.status == "completed",
            and_(
                jobs.c.status == "failed",
                jobs.c.summary_json.is_not(None),
                partial_failed_marker,
            ),
        )
    conditions = [
        jobs.c.id == notification.record_id,
        jobs.c.created_by == actor["id"],
        status_ready,
        jobs.c.parent_job_id.is_(None),
        jobs.c.scene.in_(("running", "final")),
        envelopes.c.id == notification.related_id,
        envelopes.c.job_id == jobs.c.id,
        envelopes.c.root_job_id == jobs.c.id,
        envelopes.c.created_by == jobs.c.created_by,
        envelopes.c.result_count > 0,
        *(
            getattr(envelopes.c, key) == getattr(notification, key)
            for key in ("institute_id", "patient_id", "visit_id")
        ),
    ]
    if actor["institute_id"] and "sync_admin" not in actor["roles"]:
        conditions.append(envelopes.c.institute_id == actor["institute_id"])
    elif not actor["roles"] & {"admin", "super_admin"}:
        return False
    return and_(
        notification.source_key == SOURCE,
        notification.identity_version == 1,
        notification.related_type == "qc_result_ready",
        exists(
            select(jobs.c.id)
            .select_from(jobs.join(envelopes, envelopes.c.root_job_id == jobs.c.id))
            .where(*conditions)
        ),
    )


def publish_result_ready(session, *, job_row, jobs, envelopes, now):
    """只由成功写入正式结果的事务调用，叶子子任务不得单独提醒。"""
    db_job = (
        session.execute(select(jobs).where(jobs.c.id == job_row["id"]))
        .mappings()
        .first()
    )
    effective_job = {**job_row, **dict(db_job)} if db_job is not None else dict(job_row)
    if (
        effective_job.get("scene") not in {"running", "final"}
        or effective_job.get("parent_job_id")
        or not is_workspace_batch_draft_id(effective_job.get("draft_id"))
    ):
        return
    deliverable, is_partial = _is_deliverable_job(effective_job)
    if not deliverable:
        return
    from ..database.models.v36_reports import SysUser
    from .doctor_notification_service import Notification

    # 旧版本库仍可执行原任务，但尚未具备现代消息字段时不启用新能力。
    connection = session.connection()
    schema = _qc_schema(connection)
    inspector = inspect(connection)
    if not inspector.has_table("notifications", schema=schema):
        return
    columns = {
        column["name"]
        for column in inspector.get_columns("notifications", schema=schema)
    }
    if (
        not {"identity_version", "source_key", "institute_id", "patient_id", "visit_id"}
        <= columns
    ):
        return
    recipient = session.execute(
        select(SysUser).where(
            SysUser.id == effective_job["created_by"], SysUser.is_active.is_(True)
        ),
        execution_options=user_owner_options(session),
    ).scalar_one_or_none()
    if (
        not recipient
        or not _effective_persistent_roles(recipient.role, recipient.roles_json) & ROLES
    ):
        return
    rows = (
        session.execute(
            select(envelopes)
            .where(
                envelopes.c.job_id == effective_job["id"],
                envelopes.c.root_job_id == effective_job["id"],
                envelopes.c.created_by == recipient.id,
                envelopes.c.result_count > 0,
            )
            .order_by(
                envelopes.c.institute_id, envelopes.c.patient_id, envelopes.c.visit_id
            )
        )
        .mappings()
        .all()
    )
    if not rows or any(
        not all(
            row.get(key)
            for key in (
                "institute_id",
                "patient_id",
                "visit_id",
                "rule_set_key",
                "rule_set_version",
            )
        )
        for row in rows
    ):
        return
    roles = _effective_persistent_roles(recipient.role, recipient.roles_json)
    if recipient.institute_id and "sync_admin" not in roles:
        if any(row["institute_id"] != recipient.institute_id for row in rows):
            return
    elif not roles & {"admin", "super_admin"}:
        return
    # 父任务刷新会重建信封，但不是新执行；重试的启动时刻/执行令牌才是新一轮。
    generation = [
        effective_job.get("started_at"),
        effective_job.get("filters_json"),
        [row["envelope_json"] for row in rows],
    ]
    if effective_job.get("job_kind") == "parent":
        generation.extend(
            tuple(row)
            for row in session.execute(
                select(jobs.c.id, jobs.c.started_at, jobs.c.filters_json)
                .where(jobs.c.parent_job_id == effective_job["id"])
                .order_by(jobs.c.id)
            ).all()
        )
    notice_id = str(
        uuid5(
            NAMESPACE_URL,
            f"{SOURCE}:{effective_job['id']}:" + json.dumps(generation, default=str),
        )
    )
    first = rows[0]
    values = dict(
        related_id=first["id"],
        institute_id=first["institute_id"],
        patient_id=first["patient_id"],
        visit_id=first["visit_id"],
    )
    existing = session.execute(
        update(Notification)
        .where(
            Notification.id == notice_id,
            Notification.source_key == SOURCE,
            Notification.recipient_id == recipient.id,
        )
        .values(**values)
    )
    if not existing.rowcount:
        label = {"running": "运行", "final": "终末"}[effective_job["scene"]]
        task_name = effective_job.get("rule_name") or f"{label}质控任务"
        content = (
            f"{task_name} · {len(rows)} 份病历的质控结果已保存（部分未完成）。"
            if is_partial
            else f"{task_name} · {len(rows)} 份病历的质控结果已保存。"
        )
        session.add(
            Notification(
                id=notice_id,
                type="qc_result_ready",
                title=f"{label}质控结果已就绪",
                content=content,
                record_id=effective_job["id"],
                identity_version=1,
                source_key=SOURCE,
                severity="info",
                recipient_id=recipient.id,
                related_type="qc_result_ready",
                is_read=False,
                created_at=now,
                **values,
            )
        )
        # 在保存点内显式 flush，确保新通知落库成功后才退出旧通知未读，失败时由上层保存点回滚。
        session.flush()
    # 新一轮补跑已真正交付可查信封后，同接收人/同机构范围/同血缘旧通知仅退出未读，保留原 record_id。
    lineage_job_ids = _collect_retry_lineage_job_ids(
        session,
        jobs=jobs,
        current_job_row=effective_job,
        recipient_id=recipient.id,
    )
    if lineage_job_ids:
        delivered_institutes = sorted(
            {str(row["institute_id"]) for row in rows if row.get("institute_id")}
        )
        if delivered_institutes:
            read_values = {"is_read": True}
            if "read_at" in columns:
                read_values["read_at"] = now
            session.execute(
                update(Notification)
                .where(
                    Notification.source_key == SOURCE,
                    Notification.recipient_id == recipient.id,
                    Notification.record_id.in_(sorted(lineage_job_ids)),
                    Notification.institute_id.in_(delivered_institutes),
                    Notification.is_read.is_(False),
                )
                .values(**read_values)
            )

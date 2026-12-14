"""已保存任务结果的持久提醒；不参与执行判定或 Canonical 结果读取。"""

import json
import logging
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import MetaData, Table, and_, exists, inspect, select, update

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


def ready_predicate(session, actor, notification):
    if not actor["roles"] & ROLES:
        return False
    tables = result_tables(session)
    if not tables:
        return False
    jobs, envelopes = tables
    conditions = [
        jobs.c.id == notification.record_id,
        jobs.c.created_by == actor["id"],
        jobs.c.status.in_(("completed", "failed")),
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
        other = envelopes.alias()
        conditions.extend((
            envelopes.c.institute_id == actor["institute_id"],
            ~exists(select(other.c.id).where(
                other.c.job_id == jobs.c.id,
                other.c.institute_id != actor["institute_id"],
            )),
        ))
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


def deliverable(status, summary):
    return status == "completed" or (
        status == "failed" and summary.get("execution_status") == "partial_failed"
    )


_PENDING = "result_ready_pending"
_SKIPPED_INELIGIBLE = "ineligible"


def publish_result_ready(
    session, *, job_row, jobs, envelopes, now, delivered_ids=None, delivery_job_id=None,
    retry_pending=False,
):
    """主结果必须提交，通知失败单独回滚并保留重试标记。重放仍校验当前权限和信封。"""
    if job_row.get("parent_job_id"):
        return False
    # 主事务异常必须原样抛出，不能在 begin_nested 自动 flush 时误归为通知异常。
    session.flush()
    row = session.execute(select(
        jobs.c.id, jobs.c.created_by, jobs.c.scene, jobs.c.status, jobs.c.summary_json,
        jobs.c.parent_job_id, jobs.c.draft_id, jobs.c.started_at, jobs.c.filters_json,
        jobs.c.job_kind, jobs.c.rule_name,
    ).where(jobs.c.id == job_row["id"]).with_for_update()).mappings().one()
    summary = json.loads(row["summary_json"] or "{}")
    delivery_key = delivery_job_id or row["id"]
    pending = summary.get(_PENDING) or {}
    failed = pending.get(delivery_key)
    if retry_pending:
        if not failed:
            return False
        delivered_ids = failed.get("delivered_ids")
    elif delivery_job_id:
        # 原始尝试保留失败状态，补齐后只通知新形成的完整信封。
        if not delivered_ids or not deliverable(
            job_row.get("status"), json.loads(job_row.get("summary_json") or "{}")
        ):
            return False
    elif not deliverable(row["status"], summary):
        return False
    if row["status"] not in {"completed", "failed"}:
        return False
    try:
        with session.begin_nested():
            sent = _publish(
                session, job_row=row, jobs=jobs, envelopes=envelopes, now=now,
                delivered_ids=delivered_ids,
            )
    except Exception as exc:
        if not session.is_active:
            raise
        # 不保存 SQL、绑定参数、病历标识或异常正文。
        # 初轮先成功的病例与后续补齐的病例属于不同交付。重投不能把后来新增的信封算进去。
        if delivered_ids is None:
            delivered_ids = session.scalars(select(envelopes.c.id).where(
                envelopes.c.job_id == row["id"], envelopes.c.root_job_id == row["id"],
                envelopes.c.created_by == row["created_by"], envelopes.c.result_count > 0,
            )).all()
        summary.setdefault(_PENDING, {})[delivery_key] = {
            "reason_code": "result_ready_notification_failed",
            "attempts": (failed or {}).get("attempts", 0) + 1,
            "delivered_ids": sorted(delivered_ids),
            "last_attempt_at": now.isoformat(),
        }
        logging.getLogger(__name__).warning(
            "任务 %s 的就绪通知待重投，异常类型 %s", row["id"], type(exc).__name__
        )
        sent = False
    else:
        if sent == _SKIPPED_INELIGIBLE:
            if not failed:
                return False
            # 失权或停用期间不发信、不标 delivered，记录跳过原因供调度退避；复权后仍可恢复重投。
            pending[delivery_key] = {
                **failed,
                "last_skip_reason": "recipient_ineligible",
                "ineligible_attempts": int(failed.get("ineligible_attempts") or 0) + 1,
                "last_attempt_at": now.isoformat(),
            }
            sent = False
        else:
            if not failed or not sent:
                return bool(sent)
            del pending[delivery_key]
            if not pending:
                del summary[_PENDING]
    session.execute(jobs.update().where(jobs.c.id == row["id"]).values(
        summary_json=json.dumps(summary, ensure_ascii=False)
    ))
    return bool(sent)


def retry_pending_result_ready(session, *, job_id, now, delivery_job_id=None):
    """供内部恢复操作在独立事务中使用，由调用方提交。重复调用不会重新发出。"""
    tables = result_tables(session)
    if not tables:
        return False
    return publish_result_ready(
        session, job_row={"id": job_id}, jobs=tables[0], envelopes=tables[1],
        now=now, delivery_job_id=delivery_job_id, retry_pending=True,
    )


def _delivered_scope(rows):
    return {
        (row["institute_id"], row["patient_id"], row["visit_id"], row["rule_set_key"],
         row["rule_set_version"], item["rule_id"], item.get("rule_version"))
        for row in rows for item in json.loads(row["envelope_json"])["items"]
    }


def _retire_superseded(session, job_row, jobs, envelopes, rows, now):
    """只有已交付范围覆盖同一材料的旧通知时才退出未读。旧链接仍指向原始任务。"""
    if not json.loads(job_row["filters_json"] or "{}").get("retry_lineage"):
        return
    from .doctor_notification_service import Notification
    from .material_job_lineage import resolve_material_job_id

    ancestors = {}

    def lookup(job_id):
        # 交付和重投都先锁本轮，再沿唯一前驱链向旧轮加锁，避免旧重投与替代同时提交。
        row = session.execute(select(
            jobs.c.id, jobs.c.created_by, jobs.c.scene, jobs.c.parent_job_id,
            jobs.c.job_kind, jobs.c.filters_json, jobs.c.summary_json,
        ).where(
            jobs.c.id == job_id, jobs.c.created_by == job_row["created_by"],
        ).with_for_update()).mappings().first()
        ancestors[job_id] = row
        return row

    resolve_material_job_id(job_row, lookup)
    current = _delivered_scope(rows)
    for previous in ancestors.values():
        if previous["scene"] != job_row["scene"] or previous["job_kind"] == "parent":
            continue
        prior = session.execute(select(envelopes).where(
            envelopes.c.job_id == previous["id"],
            envelopes.c.root_job_id == previous["id"],
            envelopes.c.created_by == job_row["created_by"],
        )).mappings().all()
        if not prior or not _delivered_scope(prior) <= current:
            continue
        prior_ids = {row["id"] for row in prior}
        # 旧通知尚未成功入库也可能已经被替代，不能让滞后的重投重新制造未读。
        summary = json.loads(previous["summary_json"] or "{}")
        pending = summary.get(_PENDING) or {}
        replaced = [
            key for key, marker in pending.items()
            if marker.get("delivered_ids") and set(marker["delivered_ids"]) <= prior_ids
        ]
        if replaced:
            for key in replaced:
                del pending[key]
            if not pending:
                del summary[_PENDING]
            session.execute(jobs.update().where(jobs.c.id == previous["id"]).values(
                summary_json=json.dumps(summary, ensure_ascii=False)
            ))
        session.execute(update(Notification).where(
            Notification.source_key == SOURCE,
            Notification.record_id == previous["id"],
            Notification.recipient_id == job_row["created_by"],
            Notification.related_id.in_(prior_ids),
            Notification.is_read.is_(False),
        ).values(is_read=True, read_at=now))


def _publish(session, *, job_row, jobs, envelopes, now, delivered_ids):
    """只由成功写入正式结果的事务调用，叶子子任务不得单独提醒。"""
    if (
        job_row.get("scene") not in {"running", "final"}
        or job_row.get("parent_job_id")
        or not is_workspace_batch_draft_id(job_row.get("draft_id"))
    ):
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
            SysUser.id == job_row["created_by"], SysUser.is_active.is_(True)
        ),
        execution_options=user_owner_options(session),
    ).scalar_one_or_none()
    if not recipient:
        return _SKIPPED_INELIGIBLE
    roles = _effective_persistent_roles(recipient.role, recipient.roles_json)
    if not roles & ROLES:
        return _SKIPPED_INELIGIBLE
    rows = (
        session.execute(
            select(envelopes)
            .where(
                envelopes.c.job_id == job_row["id"],
                envelopes.c.root_job_id == job_row["id"],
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
    if recipient.institute_id and "sync_admin" not in roles:
        if any(row["institute_id"] != recipient.institute_id for row in rows):
            return _SKIPPED_INELIGIBLE
    elif not roles & {"admin", "super_admin"}:
        return _SKIPPED_INELIGIBLE
    if delivered_ids is not None:
        selected = set(delivered_ids)
        rows = [row for row in rows if row["id"] in selected]
        if not rows or len(rows) != len(selected):
            return
    # 父任务刷新会重建信封，但不是新执行；重试的启动时刻/执行令牌才是新一轮。
    generation = [
        job_row.get("started_at"),
        job_row.get("filters_json"),
        [row["envelope_json"] for row in rows],
    ]
    if job_row.get("job_kind") == "parent":
        generation.extend(
            tuple(row)
            for row in session.execute(
                select(jobs.c.id, jobs.c.started_at, jobs.c.filters_json)
                .where(jobs.c.parent_job_id == job_row["id"])
                .order_by(jobs.c.id)
            ).all()
        )
    notice_id = str(
        uuid5(
            NAMESPACE_URL,
            f"{SOURCE}:{job_row['id']}:" + json.dumps(generation, default=str),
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
    if existing.rowcount:
        return True
    label = {"running": "运行", "final": "终末"}[job_row["scene"]]
    session.add(
        Notification(
            id=notice_id,
            type="qc_result_ready",
            title=f"{label}质控结果已就绪",
            content=f"{job_row.get('rule_name') or label + '质控任务'} · {len(rows)} 份病历的质控结果已保存。",
            record_id=job_row["id"],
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
    session.flush()
    if job_row["status"] == "completed":
        _retire_superseded(session, job_row, jobs, envelopes, rows, now)
    return True

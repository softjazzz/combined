"""仅供 MDT 独立消费进程调用。领取、续租及写回都是短事务，模型调用在事务外。"""

from dataclasses import dataclass, field
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import async_job_store as store
from ..clinical_source_contract import KEYS
from ..doctor_notification_service import Notification
from .repository import JOB_TYPE, MaterialRepository, as_json, audit, register_job, request_key


@dataclass(frozen=True)
class Lease:
    job_id: str
    material_id: str
    actor_id: str
    source_id: str
    binding: str
    token: str = field(repr=False)
    request: dict = field(repr=False)


_ALLOWED_ERRORS = {
    "source_changed",
    "access_revoked",
    "privacy_blocked",
    "model_unavailable",
    "extraction_failed",
    "invalid_draft",
    "generation_failed",
}
_FENCE = """
    job_id=:job_id AND material_id=:material_id AND status='generating'
    AND lease_token=:token AND lease_until>clock_timestamp()
"""
_RETURN = "RETURNING material_id,job_id,created_by,attempts,stage,percent,completed_batches,total_batches,error_code"


def _notify(session, row):
    # 消息中心按 recipient_id 读取系统消息。通知不写病例坐标、证据或问题。
    session.execute(
        Notification.__table__.insert().values(
            id=str(uuid4()),
            type="system",
            source_key="mdt_material_ready",
            title="MDT 讨论材料已生成",
            content="请从病历速读的 MDT 入口查看草稿并核对依据。",
            severity="info",
            recipient_id=row["created_by"],
            related_type="mdt_material",
            related_id=row["material_id"],
            is_read=False,
        )
    )


def _sync_job(session, row, status):
    """同事务更新任务摘要。只写固定枚举、进度计数及内部 ID。"""
    payload = {k: row[k] for k in ("material_id", "stage", "completed_batches", "total_batches")}
    updated = session.execute(
        text("""
        UPDATE qc.qc_async_jobs SET
            status=:status, payload=:payload, progress_pct=:percent, attempt_count=:attempts,
            error_code=:error, updated_at=timezone('UTC',clock_timestamp()),
            last_heartbeat_at=timezone('UTC',clock_timestamp()),
            started_at=coalesce(started_at,timezone('UTC',clock_timestamp())),
            finished_at=CASE WHEN :terminal THEN timezone('UTC',clock_timestamp()) ELSE NULL END
        WHERE id=:id AND job_type=:kind AND business_id=:material_id AND queue_name='mdt'
            AND requested_by=:actor_id AND status IN ('queued','running')
    """),
        dict(
            status=status,
            payload=as_json(payload),
            percent=row["percent"],
            attempts=row["attempts"],
            error=row["error_code"],
            terminal=store.is_terminal_status(status),
            id=row["job_id"],
            kind=JOB_TYPE,
            material_id=row["material_id"],
            actor_id=row["created_by"],
        ),
    )
    if updated.rowcount != 1:
        raise RuntimeError("mdt_job_registration_missing")
    if store.is_terminal_status(status):
        store._event(session, job_id=row["job_id"], event_type=status, new_status=status)
        audit(session, row["material_id"], row["created_by"], status, error_code=row["error_code"])


def _recover(session, max_attempts):
    # 正常路径原子登记。对账只覆盖仍在生成的材料，绝不重放已完成或已失败版本。
    conflicts = session.execute(
        text("""
        UPDATE qc.mdt_material m
        SET lease_token=NULL,lease_until=NULL,status='failed',error_code='generation_failed',
            model_active=0,model_waiting=0
        FROM qc.qc_async_jobs j
        WHERE m.status='generating' AND j.id=m.job_id AND (
            j.job_type<>:kind OR j.queue_name IS DISTINCT FROM 'mdt' OR
            j.requested_by IS DISTINCT FROM m.created_by OR j.business_id IS DISTINCT FROM m.material_id
            OR j.status NOT IN ('queued','running'))
        RETURNING m.material_id,m.created_by
    """),
        {"kind": JOB_TYPE},
    ).mappings()
    for row in conflicts:
        audit(session, row["material_id"], row["created_by"], "failed", error_code="registration_conflict")
    missing = session.execute(
        text("""
        SELECT m.material_id,m.job_id,m.created_by FROM qc.mdt_material m
        WHERE m.status='generating' AND NOT EXISTS (
            SELECT 1 FROM qc.qc_async_jobs j WHERE j.id=m.job_id
        ) ORDER BY m.created_at FOR UPDATE OF m
    """)
    ).mappings()
    for row in missing:
        register_job(session, row["material_id"], row["job_id"], row["created_by"])
    # 先使过期令牌失效，防止旧进程写回；达到上限的任务终结，不留下空草稿。
    expired = session.execute(
        text(f"""
        UPDATE qc.mdt_material
        SET lease_token=NULL,lease_until=NULL,model_active=0,model_waiting=0,model_last_grant_at=NULL,
            status=CASE WHEN attempts>=:cap THEN 'failed' ELSE 'generating' END,
            error_code=CASE WHEN attempts>=:cap THEN 'lease_expired' ELSE NULL END
        WHERE status='generating' AND lease_until<=clock_timestamp()
        {_RETURN}
    """),
        {"cap": max_attempts},
    ).mappings()
    for row in expired:
        _sync_job(session, row, store.JOB_STATUS_FAILED if row["error_code"] else store.JOB_STATUS_QUEUED)


def _intact(row):
    payload = row["inputs_json"]
    return (
        isinstance(payload, dict)
        and all(payload.get(k) == row[k] for k in (*KEYS, "source_content_hash", "mode"))
        and row["dedup_key"]
        == request_key(row["created_by"], row["source_id"], row["source_binding"], payload)
    )


class JobQueue:
    def __init__(self, repo: MaterialRepository, *, max_active=2, lease_seconds=90, max_attempts=3):
        if min(max_active, lease_seconds, max_attempts) < 1:
            raise ValueError("mdt_invalid_queue_limits")
        self.engine = repo.engine
        self.max_active = max_active
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts

    def claim(self) -> Lease | None:
        with Session(self.engine) as session, session.begin():
            # 只序列化 MDT 的配额检查与领取；不持有任何质控锁，不占用质控执行器。
            session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('mdt:claim',0))"))
            _recover(session, self.max_attempts)
            active = session.scalar(
                text("SELECT count(*) FROM qc.mdt_material WHERE lease_token IS NOT NULL")
            )
            if active >= self.max_active:
                return None
            token = str(uuid4())
            row = (
                session.execute(
                    text(f"""
                WITH candidate AS (
                    SELECT m.material_id FROM qc.mdt_material m
                    WHERE m.status='generating' AND m.lease_token IS NULL
                      AND NOT EXISTS (
                        SELECT 1 FROM qc.mdt_material a WHERE a.lease_token IS NOT NULL
                         AND (a.institute_id,a.patient_id,a.visit_id)=(m.institute_id,m.patient_id,m.visit_id)
                      )
                    ORDER BY m.created_at,m.material_id LIMIT 1 FOR UPDATE OF m SKIP LOCKED
                )
                UPDATE qc.mdt_material SET lease_token=:token,
                    lease_until=clock_timestamp()+make_interval(secs=>:seconds),
                    attempts=attempts+1,stage='S1',percent=1,completed_batches=0,total_batches=0
                WHERE material_id=(SELECT material_id FROM candidate)
                {_RETURN},source_id,source_binding,inputs_json,institute_id,patient_id,visit_id,
                    source_content_hash,mode,dedup_key
            """),
                    {"token": token, "seconds": self.lease_seconds},
                )
                .mappings()
                .first()
            )
            if not row:
                return None
            # 仅恢复原始请求，不能用后改的 JSON 把另一例的有权数据写入当前材料。
            if not _intact(row):
                failed = (
                    session.execute(
                        text(f"""
                    UPDATE qc.mdt_material
                    SET status='failed',lease_token=NULL,lease_until=NULL,error_code='source_changed'
                    WHERE material_id=:id {_RETURN}
                """),
                        {"id": row["material_id"]},
                    )
                    .mappings()
                    .one()
                )
                _sync_job(session, failed, store.JOB_STATUS_FAILED)
                return None
            _sync_job(session, row, store.JOB_STATUS_RUNNING)
            return Lease(
                job_id=row["job_id"],
                material_id=row["material_id"],
                actor_id=row["created_by"],
                source_id=row["source_id"],
                binding=row["source_binding"],
                token=token,
                request=row["inputs_json"],
            )

    def _update(self, lease, changes, params, status):
        with Session(self.engine) as session, session.begin():
            row = (
                session.execute(
                    text(f"""
                UPDATE qc.mdt_material SET {changes} WHERE {_FENCE} {_RETURN}
            """),
                    dict(params, job_id=lease.job_id, material_id=lease.material_id, token=lease.token),
                )
                .mappings()
                .first()
            )
            if not row:
                return False
            _sync_job(session, row, status)
            if status == store.JOB_STATUS_SUCCEEDED:
                _notify(session, row)
            return True

    def heartbeat(self, lease: Lease) -> bool:
        return self._update(
            lease,
            "lease_until=clock_timestamp()+make_interval(secs=>:seconds)",
            {"seconds": self.lease_seconds},
            store.JOB_STATUS_RUNNING,
        )

    def progress(
        self, lease: Lease, *, stage: str, percent: int, completed_batches=0, total_batches=0
    ) -> bool:
        if (
            stage not in {"S1", "S2", "S3", "S4", "S5", "S6", "S7"}
            or not 0 <= percent <= 100
            or not 0 <= completed_batches <= total_batches
        ):
            raise ValueError("mdt_invalid_progress")
        return self._update(
            lease,
            """
            lease_until=clock_timestamp()+make_interval(secs=>:seconds),
            stage=greatest(stage,:stage),percent=greatest(percent,:percent),
            completed_batches=greatest(completed_batches,:done),total_batches=greatest(total_batches,:total)
        """,
            dict(
                seconds=self.lease_seconds,
                stage=stage,
                percent=min(percent, 99),
                done=completed_batches,
                total=total_batches,
            ),
            store.JOB_STATUS_RUNNING,
        )

    def complete(self, lease: Lease, *, content: dict, evidence: dict, stats: dict, model_info: dict) -> bool:
        if not content or not isinstance(content, dict) or not isinstance(evidence, dict):
            raise ValueError("mdt_empty_draft")
        return self._update(
            lease,
            """
            status='draft',stage='S7',percent=100,lease_token=NULL,lease_until=NULL,model_active=0,model_waiting=0,
            content_json=cast(:content as jsonb),evidence_json=cast(:evidence as jsonb),
            stats_json=cast(:stats as jsonb),model_info_json=cast(:model_info as jsonb)
        """,
            dict(
                content=as_json(content),
                evidence=as_json(evidence),
                stats=as_json(stats),
                model_info=as_json(model_info),
            ),
            store.JOB_STATUS_SUCCEEDED,
        )

    def fail(self, lease: Lease, error_code: str, *, diagnostic: dict | None = None) -> bool:
        code = error_code if error_code in _ALLOWED_ERRORS else "generation_failed"
        if isinstance(diagnostic, dict) and diagnostic:
            return self._update(
                lease,
                "status='failed',error_code=:code,lease_token=NULL,lease_until=NULL,model_active=0,model_waiting=0,"
                "model_info_json=cast(:diag as jsonb)",
                {"code": code, "diag": as_json({"failure_diagnostic": diagnostic})},
                store.JOB_STATUS_FAILED,
            )
        return self._update(
            lease,
            "status='failed',error_code=:code,lease_token=NULL,lease_until=NULL,model_active=0,model_waiting=0",
            {"code": code},
            store.JOB_STATUS_FAILED,
        )

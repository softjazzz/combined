"""仅接收已重验权限和取材指纹的请求。每次读仍绑定发起人、临床源及本次住院。"""

import json
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .. import async_job_store as store
from ..case_material_snapshot import fingerprint
from ..clinical_source_contract import KEYS
from .access import generation_enabled, reauthorize

JOB_TYPE = "mdt_material"
_SCOPE = """
    created_by=:actor_id AND source_id=:source_id AND source_binding=:binding
    AND institute_id=:institute_id AND patient_id=:patient_id AND visit_id=:visit_id
"""
_SUMMARY = "material_id,job_id,version,status,created_at,mode,cutoff_time"


class RevisionConflictError(Exception):
    """基准材料版本在并发修改后已漂移，禁止静默覆盖重新生成。"""


def as_json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def request_key(actor_id: str, source_id: str, binding: str, request: dict) -> str:
    return fingerprint([actor_id, source_id, binding, request])


def _scope(actor_id, source_id, binding, identity):
    params = {key: identity[key] for key in KEYS}
    if not all(isinstance(value, str) and value.strip() for value in (actor_id, source_id, *params.values())):
        raise ValueError("mdt_missing_scope")
    return dict(params, actor_id=actor_id, source_id=source_id, binding=binding)


def audit(session, material_id, operator, event_type, *, block_id=None, **payload):
    session.execute(
        text("""
        INSERT INTO qc.mdt_material_event(event_id,material_id,event_type,operator,block_id,payload_json)
        VALUES (:event_id,:material_id,:event_type,:operator,:block_id,cast(:payload as jsonb))
    """),
        dict(
            event_id=str(uuid4()),
            material_id=material_id,
            event_type=event_type,
            operator=operator,
            block_id=block_id,
            payload=as_json(payload),
        ),
    )


def register_job(session: Session, material_id: str, job_id: str, actor_id: str) -> None:
    # 公共 create_job 自行提交，无法与材料原子化。这里只写同一任务表并复用其事件合同。
    # 不把病例三键、讨论点、证据或正文复制到通用任务表。
    session.execute(
        text("""
        INSERT INTO qc.qc_async_jobs
           (id,job_number,job_type,business_type,business_id,source_module,status,queue_name,
            requested_by,payload,queued_at)
        VALUES (:job_id,:number,:kind,:kind,:material_id,'mdt','queued','mdt',
                :actor_id,:payload,timezone('UTC',clock_timestamp()))
    """),
        dict(
            job_id=job_id,
            number=store._job_number(JOB_TYPE),
            kind=JOB_TYPE,
            material_id=material_id,
            actor_id=actor_id,
            payload=as_json({"material_id": material_id}),
        ),
    )
    store._event(
        session,
        job_id=job_id,
        event_type="accepted",
        new_status=store.JOB_STATUS_QUEUED,
        operator_id=actor_id,
    )


class MaterialRepository:
    def __init__(self, engine: Engine):
        if engine is None or engine.dialect.name != "postgresql":
            raise RuntimeError("mdt_postgresql_required")
        self.engine = engine

    def submit_material(
        self,
        *,
        actor_id: str,
        source_id: str,
        binding: str,
        request: dict,
        expected_material_id: str | None = None,
        expected_revision: int | None = None,
        director: bool = False,
    ) -> dict:
        """按病例串行分配版本；活跃去重键含时点、锚点、原输入、来源和发起人。"""
        params = _scope(actor_id, source_id, binding, request)
        if request.get("confirmed") is not True or not request.get("source_content_hash"):
            raise ValueError("mdt_confirmation_required")
        key = request_key(actor_id, source_id, binding, request)
        case_key = fingerprint([request[k] for k in KEYS])
        with Session(self.engine) as session, session.begin():
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": "mdt:case:" + case_key},
            )
            if expected_material_id is not None and expected_revision is not None:
                # 在同一事务内对基准材料加行锁并核验病例三键、来源绑定、权限及修订号，消除并发竞态窗口。
                base_row = (
                    session.execute(
                        text("""
                    SELECT revision, status FROM qc.mdt_material
                    WHERE source_id=:source_id AND source_binding=:binding
                      AND institute_id=:institute_id AND patient_id=:patient_id AND visit_id=:visit_id
                      AND (:director OR created_by=:actor_id)
                      AND material_id=:expected_mid
                    FOR UPDATE
                """),
                        dict(params, director=director, expected_mid=expected_material_id),
                    )
                    .mappings()
                    .first()
                )
                if (
                    not base_row
                    or base_row["status"] == "archived"
                    or base_row["revision"] != expected_revision
                ):
                    raise RevisionConflictError("mdt_revision_conflict")
            existing = (
                session.execute(
                    text("""
                SELECT material_id,job_id FROM qc.mdt_material
                WHERE dedup_key=:key AND status='generating'
            """),
                    {"key": key},
                )
                .mappings()
                .first()
            )
            if existing:
                return dict(existing)
            material_id, job_id = str(uuid4()), str(uuid4())
            anchor = request.get("anchor") or {}
            session.execute(
                text("""
                INSERT INTO qc.mdt_material (
                    material_id, job_id, institute_id,patient_id,visit_id,version,created_by,
                    source_id,source_binding,source_content_hash,inputs_json,dedup_key,status,
                    cutoff_time,mode,is_post_discharge,anchor_type,anchor_record_id,consult_record_id
                )
                SELECT :material_id,:job_id,:institute_id,:patient_id,:visit_id,coalesce(max(version),0)+1,:actor_id,
                       :source_id,:binding,:source_hash,cast(:inputs as jsonb),:key,'generating',
                       :cutoff_time,:mode,:is_post,:anchor_type,:anchor_id,:consult_id
                FROM qc.mdt_material
                WHERE institute_id=:institute_id AND patient_id=:patient_id AND visit_id=:visit_id
            """),
                dict(
                    params,
                    material_id=material_id,
                    job_id=job_id,
                    key=key,
                    source_hash=request["source_content_hash"],
                    inputs=as_json(request),
                    mode=request["mode"],
                    cutoff_time=request["cutoff_time"],
                    is_post=request["mode"] == "post_discharge",
                    anchor_type=anchor.get("anchor_type"),
                    anchor_id=anchor.get("anchor_record_id"),
                    consult_id=request.get("consult_record_id"),
                ),
            )
            register_job(session, material_id, job_id, actor_id)
            audit(session, material_id, actor_id, "generate", job_id=job_id)
        return {"material_id": material_id, "job_id": job_id}

    def list_materials(
        self, *, actor_id, source_id, binding, identity, limit=10, history=False, before_version=None
    ) -> list[dict]:
        """仅用于未开启审核的准备页，不把已签署的版本误显示为失败任务。"""
        params = _scope(actor_id, source_id, binding, identity)
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(f"""
                SELECT {_SUMMARY} FROM qc.mdt_material WHERE {_SCOPE}
                    AND status IN ('generating','draft','failed')
                    AND (NOT :history OR status='draft')
                    AND version < :before
                ORDER BY version DESC LIMIT :count
            """),
                dict(params, count=max(1, min(50, limit)), history=history, before=before_version or 2**31),
            ).mappings()
            return [dict(row) for row in rows]

    def get_material(self, material_id, *, actor_id, source_id, binding, identity) -> dict | None:
        params = _scope(actor_id, source_id, binding, identity)
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    text(f"""
                SELECT {_SUMMARY},revision,content_json,stats_json,inputs_json,source_content_hash,
                       dedup_key,created_by,source_id,source_binding
                FROM qc.mdt_material WHERE {_SCOPE} AND material_id=:id
            """),
                    dict(params, id=material_id),
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def audit_preview(self, row, *, actor_id, source_id, binding, identity, history):
        # 取材期间不占用行锁。返回前只为仍属该账号、病例和来源的同一版草稿记账。
        params = _scope(actor_id, source_id, binding, identity)
        with self.engine.begin() as conn:
            current = conn.execute(
                text(f"""
                SELECT revision FROM qc.mdt_material
                WHERE {_SCOPE} AND material_id=:material_id AND status='draft'
                    AND version=:version AND dedup_key=:dedup_key FOR SHARE
            """),
                {**params, **{k: row[k] for k in ("material_id", "version", "dedup_key")}},
            ).scalar_one_or_none()
            if current != row["revision"]:
                raise HTTPException(409, "mdt_revision_conflict")
            if not generation_enabled():
                raise HTTPException(404, "未开放 MDT 材料入口")
            reauthorize(actor_id, identity, history_read=history)
            audit(conn, row["material_id"], actor_id, "view", revision=current)

    def get_job(self, job_id, *, actor_id, source_id, binding, identity) -> dict | None:
        params = _scope(actor_id, source_id, binding, identity)
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    text(f"""
                SELECT material_id,job_id,stage,percent,completed_batches,total_batches,error_code,
                    CASE WHEN status='failed' THEN 'failed'
                         WHEN status<>'generating' THEN 'succeeded'
                         WHEN lease_token IS NULL THEN 'queued' ELSE 'running' END AS status
                FROM qc.mdt_material WHERE {_SCOPE} AND job_id=:id
            """),
                    dict(params, id=job_id),
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

"""按有效材料租约分配模型名额。等待与调用均不占用数据库连接。"""

import asyncio
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.engine import Engine

from .jobs import Lease
from .repository import request_key


# 每个病例最多一个活动租约。已有等待者之间按最久未获配者优先，刚进入者先取一次。
# 部署参数切换期间按活跃参与者更严格的总限额执行。
_LIVE = """
    WITH live AS (
        SELECT material_id,model_active,model_waiting,model_total_limit,model_case_limit,
               model_last_grant_at,created_at
        FROM qc.mdt_material
        WHERE lease_token IS NOT NULL AND lease_until>clock_timestamp()
    )
    SELECT material_id,
        greatest(clock_timestamp(),(SELECT max(model_last_grant_at) FROM live)+interval '1 microsecond') AS grant_at
    FROM live
    WHERE model_waiting>0 AND model_active<model_case_limit
      AND (SELECT sum(model_active)<min(model_total_limit) FROM live WHERE model_active+model_waiting>0)
    ORDER BY model_last_grant_at NULLS FIRST,created_at,material_id LIMIT 1
"""
_VALID = """
    material_id=:material_id AND job_id=:job_id AND status='generating'
    AND lease_token=:token AND lease_until>clock_timestamp()
    AND created_by=:actor AND source_id=:source AND source_binding=:binding AND dedup_key=:dedup_key
"""


class _Permit:
    def __init__(self, engine, lease, total, per_case):
        self.engine = engine
        self.params = {
            "material_id": lease.material_id,
            "job_id": lease.job_id,
            "token": lease.token,
            "actor": lease.actor_id,
            "source": lease.source_id,
            "binding": lease.binding,
            "dedup_key": request_key(lease.actor_id, lease.source_id, lease.binding, lease.request),
            "total": total,
            "per_case": per_case,
        }
        self.state = "new"

    def poll(self):
        with self.engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('mdt:model',0))"))
            if self.state == "new":
                valid = conn.execute(
                    text(f"""
                    UPDATE qc.mdt_material SET
                        model_waiting=model_waiting+1,
                        model_total_limit=CASE WHEN model_waiting+model_active=0 THEN :total ELSE least(model_total_limit,:total) END,
                        model_case_limit=CASE WHEN model_waiting+model_active=0 THEN :per_case ELSE least(model_case_limit,:per_case) END
                    WHERE {_VALID}
                """),
                    self.params,
                ).rowcount
            else:
                valid = conn.scalar(
                    text(f"SELECT 1 FROM qc.mdt_material WHERE {_VALID} FOR UPDATE"), self.params
                )
            if not valid:
                raise PermissionError("mdt_invalid_lease")
            winner = conn.execute(text(_LIVE)).mappings().first()
            granted = winner is not None and winner["material_id"] == self.params["material_id"]
            if granted:
                if not conn.execute(
                    text(f"""
                    UPDATE qc.mdt_material SET model_active=model_active+1,
                        model_waiting=model_waiting-1,model_last_grant_at=:grant_at
                    WHERE {_VALID} AND model_waiting>0
                """),
                    dict(self.params, grant_at=winner["grant_at"]),
                ).rowcount:
                    raise PermissionError("mdt_invalid_lease")
        self.state = "active" if granted else "waiting"

    def release(self):
        # 释放时仍检查令牌，过期进程不能扣减下一任的额度。
        column = "model_active" if self.state == "active" else "model_waiting"
        with self.engine.begin() as conn:
            conn.execute(
                text(f"""
                UPDATE qc.mdt_material SET {column}={column}-1 WHERE {_VALID} AND {column}>0
            """),
                self.params,
            )


@asynccontextmanager
async def model_slot(engine: Engine, lease: Lease, *, total: int = 8, per_case: int = 4):
    """包围一次模型调用；不得把长时模型请求放进领取事务。"""
    if not isinstance(total, int) or not isinstance(per_case, int) or min(total, per_case) < 1:
        raise ValueError("mdt_invalid_model_limits")
    permit = _Permit(engine, lease, total, per_case)
    try:
        while permit.state != "active":
            # 取消协程不会终止正在提交的工作线程，待它落实后才能判断释放哪种计数。
            operation = asyncio.create_task(asyncio.to_thread(permit.poll))
            try:
                await asyncio.shield(operation)
            except asyncio.CancelledError:
                await operation
                raise
            if permit.state == "waiting":
                await asyncio.sleep(0.1)
        yield
    finally:
        if permit.state != "new":
            await asyncio.shield(asyncio.to_thread(permit.release))

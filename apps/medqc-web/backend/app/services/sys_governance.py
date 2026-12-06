"""System auth, dictionary normalization, and observability retention governance (P1-2).

Covers three operational database pillars:
1. ``sys_users.token_version`` column-aware read/bump helpers so logout, password
   change/reset, and admin role/status mutations revoke active JWT access & refresh
   tokens immediately while remaining backward-compatible with minimal SQLite fixtures.
2. Canonical clinical department name normalization (NFKC width unification + alias
   table) and deterministic builtin RBAC role metadata for ``sys_departments`` / ``sys_roles``.
3. Daily LLM observability rollup table (``sys.llm_call_daily_stats``), login audit
   best-effort persistence, and bounded-batch retention pruning for ``sys.llm_call_events``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import logging
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence
import unicodedata
import uuid

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    text,
)

logger = logging.getLogger(__name__)

LLM_DAILY_STATS_TABLE_NAME = "llm_call_daily_stats"

# Builtin RBAC roles seeded into sys.sys_roles
BUILTIN_SYS_ROLES: Sequence[Dict[str, Any]] = (
    {"role_code": "super_admin", "role_name": "超级管理员", "description": "平台全局超级管理员，拥有跨院区全量配置与账号权限", "is_builtin": True},
    {"role_code": "sync_admin", "role_name": "数据同步管理员", "description": "负责 EMR 数据同步、任务治理与系统全局配置", "is_builtin": True},
    {"role_code": "admin", "role_name": "系统管理员", "description": "机构系统管理员，负责本机构账号审批与配置管理", "is_builtin": True},
    {"role_code": "qc_manager", "role_name": "质控科主任", "description": "全院病历质控负责人，管理质控任务、规则与统计报告", "is_builtin": True},
    {"role_code": "qc_staff", "role_name": "质控专员", "description": "执行终末/运行病历质控抽检与复核", "is_builtin": True},
    {"role_code": "dept_director", "role_name": "科主任", "description": "本科室病历质量监管与整改督办", "is_builtin": True},
    {"role_code": "dept_qc", "role_name": "科室质控员", "description": "负责本科室质控缺陷跟进与反馈协调", "is_builtin": True},
    {"role_code": "coder", "role_name": "编码员", "description": "病案首页诊断与手术编码核对人员", "is_builtin": True},
    {"role_code": "doctor", "role_name": "临床医生", "description": "临床经治/主管医生，查看本人病历质控结果并提交整改反馈", "is_builtin": True},
)

# Common clinical department abbreviations & variant aliases -> canonical display name
DEPARTMENT_CANONICAL_ALIASES: Dict[str, str] = {
    "ICU": "重症医学科(ICU)",
    "重症医学科": "重症医学科(ICU)",
    "重症监护室": "重症医学科(ICU)",
    "心内科": "心血管内科",
    "呼吸内科": "呼吸与危重症医学科",
    "普外科": "普通外科",
    "神内科": "神经内科",
    "神外科": "神经外科",
    "肿瘤科": "肿瘤血液科",
    "骨科": "骨科烧伤科",
}

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_department_name(raw: Any, *, apply_aliases: bool = False) -> str:
    """Canonicalize department names across EMR / QC / user tables.

    Uses NFKC width normalization so full-width variants such as
    ``重症医学科（ICU）`` and ``重症医学科(ICU)`` unify deterministically.
    """
    if raw is None:
        return ""
    value = unicodedata.normalize("NFKC", str(raw))
    value = _WHITESPACE_RE.sub(" ", value).strip()
    if not value:
        return ""
    # Remove spaces directly adjacent to parentheses: "重症医学科 (ICU)" -> "重症医学科(ICU)"
    value = re.sub(r"\s*\(\s*", "(", value)
    value = re.sub(r"\s*\)\s*", ")", value)
    if apply_aliases:
        alias = DEPARTMENT_CANONICAL_ALIASES.get(value) or DEPARTMENT_CANONICAL_ALIASES.get(value.upper())
        if alias:
            return alias
    return value


def canonical_department_code(canonical_name: str) -> str:
    """Generate a stable <=20-char department dictionary code."""
    normalized = normalize_department_name(canonical_name)
    digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:8].upper()
    return f"DEPT_{digest}"


def build_llm_call_daily_stats_table(
    metadata: Optional[MetaData] = None, *, schema: Optional[str] = "sys"
) -> Table:
    """Define the daily LLM observability rollup table ``sys.llm_call_daily_stats``."""
    md = metadata if metadata is not None else MetaData()
    return Table(
        LLM_DAILY_STATS_TABLE_NAME,
        md,
        Column("id", String(64), primary_key=True),
        Column("stat_date", Date, nullable=False),
        Column("provider_code", String(64), nullable=False, server_default=""),
        Column("model", String(128), nullable=False, server_default=""),
        Column("business_scene", String(64), nullable=False, server_default=""),
        Column("total_calls", Integer, nullable=False, server_default="0"),
        Column("success_calls", Integer, nullable=False, server_default="0"),
        Column("error_calls", Integer, nullable=False, server_default="0"),
        Column("input_tokens", BigInteger, nullable=False, server_default="0"),
        Column("output_tokens", BigInteger, nullable=False, server_default="0"),
        Column("total_tokens", BigInteger, nullable=False, server_default="0"),
        Column("cached_input_tokens", BigInteger, nullable=False, server_default="0"),
        Column("avg_latency_ms", Float, nullable=False, server_default="0"),
        Column("updated_at", DateTime(timezone=True), nullable=False),
        UniqueConstraint(
            "stat_date",
            "provider_code",
            "model",
            "business_scene",
            name="uq_llm_call_daily_stats_dim",
        ),
        Index("ix_llm_call_daily_stats_date_model", "stat_date", "model"),
        schema=schema,
    )


def _resolve_sys_schema(connection: Any) -> Optional[str]:
    dialect = getattr(getattr(connection, "dialect", None), "name", "")
    if dialect != "postgresql":
        return None
    insp = sa.inspect(connection)
    if insp.has_table("sys_users", schema="sys"):
        return "sys"
    if insp.has_table("sys_users", schema="public"):
        return "public"
    schemas = set(insp.get_schema_names())
    return "sys" if "sys" in schemas else "public"


def _quote_table(schema: Optional[str], table_name: str) -> str:
    if schema:
        return f'"{schema}"."{table_name}"'
    return f'"{table_name}"'


def apply_sys_governance_schema(connection: Any) -> Dict[str, Any]:
    """Idempotently apply P1-2 DDL on PostgreSQL (split or single) and SQLite."""
    dialect = getattr(getattr(connection, "dialect", None), "name", "")
    schema = _resolve_sys_schema(connection)
    insp = sa.inspect(connection)
    applied: Dict[str, Any] = {
        "dialect": dialect,
        "schema": schema,
        "added_token_version": False,
        "created_daily_stats": False,
        "indexes_ensured": [],
    }

    if insp.has_table("sys_users", schema=schema):
        cols = {c["name"] for c in insp.get_columns("sys_users", schema=schema)}
        if "token_version" not in cols:
            q_users = _quote_table(schema, "sys_users")
            if dialect == "postgresql":
                connection.execute(
                    text(f"ALTER TABLE {q_users} ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 1")
                )
            else:
                connection.execute(
                    text(f"ALTER TABLE {q_users} ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")
                )
            applied["added_token_version"] = True

        existing_idx = {idx["name"] for idx in insp.get_indexes("sys_users", schema=schema)}
        if "ix_sys_users_is_active_role" not in existing_idx:
            q_users = _quote_table(schema, "sys_users")
            if dialect == "postgresql":
                connection.execute(
                    text(
                        f'CREATE INDEX IF NOT EXISTS "ix_sys_users_is_active_role" '
                        f"ON {q_users} (is_active, role)"
                    )
                )
            else:
                connection.execute(
                    text(
                        'CREATE INDEX IF NOT EXISTS "ix_sys_users_is_active_role" '
                        f"ON {q_users} (is_active, role)"
                    )
                )
            applied["indexes_ensured"].append("ix_sys_users_is_active_role")

    if insp.has_table("llm_call_events", schema=schema):
        existing_idx = {idx["name"] for idx in insp.get_indexes("llm_call_events", schema=schema)}
        if "ix_llm_call_events_created_at_status" not in existing_idx:
            q_events = _quote_table(schema, "llm_call_events")
            connection.execute(
                text(
                    'CREATE INDEX IF NOT EXISTS "ix_llm_call_events_created_at_status" '
                    f"ON {q_events} (created_at, status)"
                )
            )
            applied["indexes_ensured"].append("ix_llm_call_events_created_at_status")

    daily_tbl = build_llm_call_daily_stats_table(schema=schema)
    if not insp.has_table(LLM_DAILY_STATS_TABLE_NAME, schema=schema):
        daily_tbl.metadata.create_all(bind=connection, checkfirst=True)
        applied["created_daily_stats"] = True

    return applied


def _sys_users_has_token_version(session: Any, owner_schema: Optional[str]) -> bool:
    conn = session.connection() if hasattr(session, "connection") else None
    if conn is None:
        return False
    insp = sa.inspect(conn)
    if not insp.has_table("sys_users", schema=owner_schema):
        return False
    cols = {c["name"] for c in insp.get_columns("sys_users", schema=owner_schema)}
    return "token_version" in cols


def read_user_token_version(
    session: Any, owner_schema: Optional[str], user_id: str
) -> tuple[int, bool]:
    """Return ``(token_version, enforced)`` for ``user_id``.

    ``enforced`` is True when the backing ``sys_users`` table has the
    ``token_version`` column (migrated to 067+).
    """
    if not _sys_users_has_token_version(session, owner_schema):
        return 1, False
    q_users = _quote_table(owner_schema, "sys_users")
    value = session.execute(
        text(f"SELECT COALESCE(token_version, 1) FROM {q_users} WHERE id = :uid"),
        {"uid": str(user_id)},
    ).scalar()
    try:
        return max(1, int(value or 1)), True
    except (TypeError, ValueError):
        return 1, True


def bump_user_token_version_in_session(
    session: Any, owner_schema: Optional[str], user_id: str
) -> Optional[int]:
    """Atomically increment ``sys_users.token_version`` inside an active session."""
    if not _sys_users_has_token_version(session, owner_schema):
        return None
    q_users = _quote_table(owner_schema, "sys_users")
    session.execute(
        text(
            f"UPDATE {q_users} SET token_version = COALESCE(token_version, 1) + 1 "
            f"WHERE id = :uid"
        ),
        {"uid": str(user_id)},
    )
    new_val = session.execute(
        text(f"SELECT COALESCE(token_version, 1) FROM {q_users} WHERE id = :uid"),
        {"uid": str(user_id)},
    ).scalar()
    return int(new_val) if new_val is not None else None


def record_login_audit_event(
    *,
    user_id: Optional[str],
    username: Optional[str],
    email: Optional[str],
    outcome: str,
    reason: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    trace_id: Optional[str] = None,
) -> bool:
    """Best-effort, non-blocking write to ``login_audit_logs``.

    Silently returns False when DB is unconfigured or the table does not exist
    (e.g. minimal SQLite unit tests). Never stores credentials.
    """
    try:
        from ..database import connection as db_conn

        session_factory = getattr(db_conn, "SessionLocal", None)
        if session_factory is None:
            return False
        with session_factory() as session:
            conn = session.connection()
            dialect = getattr(getattr(conn, "dialect", None), "name", "")
            insp = sa.inspect(conn)
            target_schema: Optional[str] = None
            if dialect == "postgresql":
                if insp.has_table("login_audit_logs", schema="sys"):
                    target_schema = "sys"
                elif insp.has_table("login_audit_logs", schema="public"):
                    target_schema = "public"
                else:
                    return False
            else:
                if not insp.has_table("login_audit_logs"):
                    return False

            q_tbl = _quote_table(target_schema, "login_audit_logs")
            session.execute(
                text(
                    f"INSERT INTO {q_tbl} "
                    "(id, user_id, username, email, outcome, reason, ip_address, user_agent, trace_id, created_at) "
                    "VALUES (:id, :user_id, :username, :email, :outcome, :reason, :ip_address, :user_agent, :trace_id, :created_at)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "user_id": (str(user_id)[:36] if user_id else None),
                    "username": (str(username)[:50] if username else None),
                    "email": (str(email)[:100] if email else None),
                    "outcome": str(outcome or "unknown")[:20],
                    "reason": (str(reason)[:255] if reason else None),
                    "ip_address": (str(ip_address)[:64] if ip_address else None),
                    "user_agent": (str(user_agent)[:500] if user_agent else None),
                    "trace_id": (str(trace_id)[:64] if trace_id else None),
                    "created_at": datetime.utcnow(),
                },
            )
            session.commit()
            return True
    except Exception:
        logger.debug("Best-effort login_audit_logs write skipped", exc_info=True)
        return False


def rollup_and_prune_llm_call_events(
    connection: Any,
    *,
    retention_days: int = 90,
    prune: bool = False,
    batch_size: int = 5000,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Roll up daily LLM metrics into ``llm_call_daily_stats`` and optionally prune old events."""
    dialect = getattr(getattr(connection, "dialect", None), "name", "")
    schema = _resolve_sys_schema(connection)
    insp = sa.inspect(connection)
    if not insp.has_table("llm_call_events", schema=schema):
        return {"rolled_up_groups": 0, "expired_candidates": 0, "pruned_rows": 0}

    daily_tbl = build_llm_call_daily_stats_table(schema=schema)
    if not insp.has_table(LLM_DAILY_STATS_TABLE_NAME, schema=schema):
        daily_tbl.metadata.create_all(bind=connection, checkfirst=True)

    q_events = _quote_table(schema, "llm_call_events")
    ts_now = now if now is not None else datetime.now(timezone.utc)
    if ts_now.tzinfo is None:
        ts_now = ts_now.replace(tzinfo=timezone.utc)
    cutoff = ts_now - timedelta(days=max(1, int(retention_days)))

    date_expr = "DATE(created_at)" if dialect != "postgresql" else "(created_at AT TIME ZONE 'UTC')::date"
    agg_rows = connection.execute(
        text(
            f"""
            SELECT
                {date_expr} AS stat_date,
                COALESCE(provider_code, '') AS provider_code,
                COALESCE(model, '') AS model,
                COALESCE(business_scene, '') AS business_scene,
                COUNT(*) AS total_calls,
                SUM(CASE WHEN status IN ('success', 'ok', 'completed') THEN 1 ELSE 0 END) AS success_calls,
                SUM(CASE WHEN status NOT IN ('success', 'ok', 'completed') THEN 1 ELSE 0 END) AS error_calls,
                COALESCE(SUM(COALESCE(input_tokens, 0)), 0) AS input_tokens,
                COALESCE(SUM(COALESCE(output_tokens, 0)), 0) AS output_tokens,
                COALESCE(SUM(COALESCE(total_tokens, 0)), 0) AS total_tokens,
                COALESCE(SUM(COALESCE(cached_input_tokens, 0)), 0) AS cached_input_tokens,
                COALESCE(AVG(COALESCE(latency_ms, 0)), 0) AS avg_latency_ms
            FROM {q_events}
            GROUP BY 1, 2, 3, 4
            ORDER BY 1 ASC, 2 ASC, 3 ASC, 4 ASC
            """
        )
    ).mappings().all()

    rollup_payload: List[Dict[str, Any]] = []
    dates_touched: set[date] = set()
    for r in agg_rows:
        raw_d = r["stat_date"]
        d_obj = date.fromisoformat(str(raw_d)[:10]) if not isinstance(raw_d, date) else raw_d
        dates_touched.add(d_obj)
        dim_key = "|".join((d_obj.isoformat(), str(r["provider_code"]), str(r["model"]), str(r["business_scene"])))
        row_id = hashlib.sha256(dim_key.encode("utf-8")).hexdigest()[:40]
        rollup_payload.append(
            {
                "id": row_id,
                "stat_date": d_obj,
                "provider_code": str(r["provider_code"])[:64],
                "model": str(r["model"])[:128],
                "business_scene": str(r["business_scene"])[:64],
                "total_calls": int(r["total_calls"] or 0),
                "success_calls": int(r["success_calls"] or 0),
                "error_calls": int(r["error_calls"] or 0),
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
                "total_tokens": int(r["total_tokens"] or 0),
                "cached_input_tokens": int(r["cached_input_tokens"] or 0),
                "avg_latency_ms": round(float(r["avg_latency_ms"] or 0.0), 2),
                "updated_at": ts_now,
            }
        )

    if dates_touched:
        connection.execute(daily_tbl.delete().where(daily_tbl.c.stat_date.in_(sorted(dates_touched))))
        for i in range(0, len(rollup_payload), 500):
            connection.execute(daily_tbl.insert(), rollup_payload[i : i + 500])

    expired_candidates = int(
        connection.execute(
            text(f"SELECT COUNT(*) FROM {q_events} WHERE created_at < :cutoff"),
            {"cutoff": cutoff},
        ).scalar()
        or 0
    )

    pruned_rows = 0
    if prune and expired_candidates > 0:
        safe_batch = max(100, int(batch_size))
        while True:
            if dialect == "postgresql":
                res = connection.execute(
                    text(
                        f"DELETE FROM {q_events} WHERE ctid IN ("
                        f"SELECT ctid FROM {q_events} WHERE created_at < :cutoff LIMIT :lim)"
                    ),
                    {"cutoff": cutoff, "lim": safe_batch},
                )
            else:
                res = connection.execute(
                    text(
                        f"DELETE FROM {q_events} WHERE rowid IN ("
                        f"SELECT rowid FROM {q_events} WHERE created_at < :cutoff LIMIT :lim)"
                    ),
                    {"cutoff": cutoff, "lim": safe_batch},
                )
            deleted = int(getattr(res, "rowcount", 0) or 0)
            pruned_rows += deleted
            if deleted < safe_batch:
                break

    return {
        "rolled_up_groups": len(rollup_payload),
        "expired_candidates": expired_candidates,
        "pruned_rows": pruned_rows,
        "cutoff_utc": cutoff.isoformat(),
    }

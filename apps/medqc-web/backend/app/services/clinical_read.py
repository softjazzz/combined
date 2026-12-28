"""临床只读入口使用 Bundle 的来源；不改变连接池、ORM元数据或写入会话。"""

import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import MetaData, Table, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Query, Session, aliased


def clinical_read_schema() -> str | None:
    from .bundles.assembly import _default_source_schema
    from .clinical_demo_ward.clock import is_demo_active

    if is_demo_active():
        return None
    return "cdm" if _default_source_schema() == "cdm" else None


def clinical_query(session: Session, *entities: Any) -> Query:
    query = session.query(*entities)
    if clinical_read_schema():
        query = query.execution_options(schema_translate_map={None: "cdm"})
    return query


def clinical_read_table(table: Table) -> Table:
    if clinical_read_schema() and table.schema is None:
        return table.to_metadata(MetaData(), schema="cdm")
    return table


def clinical_read_model(model: type[Any]) -> Any:
    """混合临床/质控 JOIN 只限定临床模型，不迁移质控结果的读取来源。"""
    if clinical_read_schema():
        return aliased(model, clinical_read_table(model.__table__), adapt_on_names=True)
    return model


def clinical_table_sql(table_name: str) -> str:
    # 调用者只传代码维护的表名，仍检查标识符，不能插入任意SQL或指定其他schema。
    if not re.fullmatch(r"[a-z][a-z0-9_]*", table_name):
        raise ValueError("invalid_clinical_table_name")
    return f"cdm.{table_name}" if clinical_read_schema() else table_name


def is_pg_privilege_or_missing_error(error: BaseException | None) -> bool:
    """识别 PostgreSQL 权限拒绝 (42501) 或缺表 (42P01)，其他故障继续上抛。"""
    if not isinstance(error, ProgrammingError):
        return False
    orig = getattr(error, "orig", None)
    code = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    return code in {"42501", "42P01"}


def optional_frontpage_unavailable(error: BaseException | None) -> bool:
    """仅首页展示读可隔离缺表与拒读，其他数据库故障继续抛出。"""
    return is_pg_privilege_or_missing_error(error)


def filter_pg_readable_columns(
    conn: Any,
    schema: str | None,
    table_name: str,
    columns: Iterable[str],
) -> list[str]:
    """在 PostgreSQL 上仅返回当前账号具备 SELECT 权限且存在的列；非 PG 原样返回，缺表或拒读返回空列表。"""
    candidate_columns = list(
        dict.fromkeys(str(col).strip() for col in columns if str(col or "").strip())
    )
    if not candidate_columns:
        return []
    bind = conn.get_bind() if hasattr(conn, "get_bind") else conn
    if getattr(getattr(bind, "dialect", None), "name", "") != "postgresql":
        return candidate_columns
    target_schema = (schema or "public").strip()
    try:
        with conn.begin_nested():
            meta = conn.execute(
                text(
                    """
                    SELECT c.oid, has_table_privilege(current_user, c.oid, 'SELECT') AS readable
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = :schema AND c.relname = :table
                    """
                ),
                {"schema": target_schema, "table": table_name},
            ).mappings().one_or_none()
            if meta is None:
                return []
            oid = meta["oid"]
            attr_rows = conn.execute(
                text(
                    """
                    SELECT a.attname,
                           has_column_privilege(current_user, a.attrelid, a.attnum, 'SELECT') AS readable
                    FROM pg_attribute a
                    WHERE a.attrelid = :oid
                      AND a.attnum > 0
                      AND NOT a.attisdropped
                    """
                ),
                {"oid": oid},
            ).mappings().all()
            if attr_rows:
                if meta.get("readable"):
                    existing = {str(row["attname"]) for row in attr_rows}
                    return [col for col in candidate_columns if col in existing]
                readable_cols = {
                    str(row["attname"]) for row in attr_rows if row.get("readable")
                }
                return [col for col in candidate_columns if col in readable_cols]
            if meta.get("readable"):
                return candidate_columns
            readable: list[str] = []
            for col in candidate_columns:
                allowed = conn.execute(
                    text("SELECT has_column_privilege(current_user, :oid, :column, 'SELECT')"),
                    {"oid": oid, "column": col},
                ).scalar_one()
                if allowed:
                    readable.append(col)
            return readable
    except ProgrammingError as exc:
        if is_pg_privilege_or_missing_error(exc):
            return []
        return candidate_columns
    except Exception:
        return candidate_columns


def is_synced_clinical_table(table_name: str) -> bool:
    from .etl_sync import _CDM_SYNC_TABLE_NAMES

    return table_name in _CDM_SYNC_TABLE_NAMES or table_name in {
        "medical_records", "medical_documents", "hospitalization_status_projection",
    }


def clinical_adapter_table(table_name: str) -> str:
    """通用适配器只对未限定的临床 SELECT 指定来源，保留其他 owner。"""
    if clinical_read_schema() and "." not in table_name and is_synced_clinical_table(table_name):
        return clinical_table_sql(table_name)
    return table_name

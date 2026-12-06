"""
SQLAlchemy 适配客户端 — 替代 Supabase PostgREST

设计目标：
- 保持 .table().select().eq().execute() 链式 API 不变
- 24 个路由文件零改动
- get_supabase() 返回本适配客户端而非 Supabase Client
- 支持同步 execute() 和异步 execute_async()
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text, create_engine
from sqlalchemy.orm import sessionmaker

logger = logging.getLogger(__name__)

_SCHEMA_OWNED_TABLES = {
    "user_llm_configs": "public.user_llm_configs",
}


_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_ALLOWED_OR_OPS: Dict[str, str] = {
    "ilike": "ILIKE",
    "like": "LIKE",
    "eq": "=",
    "neq": "!=",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
    "cs": "=",
    "is": "IS",
}


def _quote_identifier(identifier: str) -> str:
    value = str(identifier or "")
    if not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError("invalid_database_identifier")
    return f'"{value}"'


def _quote_qualified_identifier(identifier: str) -> str:
    parts = str(identifier or "").split(".")
    if not parts or any(not _IDENTIFIER_RE.fullmatch(part) for part in parts):
        raise ValueError("invalid_database_identifier")
    return ".".join(f'"{part}"' for part in parts)

# ==================== 连接池（复用 database/connection.py 的配置逻辑） ====================

_engine = None
_SessionLocal = None


def _get_session_factory():
    """获取或创建 SQLAlchemy Session 工厂"""
    global _engine, _SessionLocal
    if _SessionLocal is not None:
        return _SessionLocal

    from dotenv import load_dotenv
    from pathlib import Path
    # __file__ = app/core/supabase_client.py → 往上三级到 backend/.env
    _env_path = Path(__file__).parent.parent.parent / ".env"
    load_dotenv(_env_path)

    db_url = os.getenv("DATABASE_URL", "")
    if not db_url:
        logger.warning("DATABASE_URL 未设置，SQLAlchemy 适配客户端不可用")
        return None

    from ..database.schema_hygiene import resolve_database_search_path

    schema_mode = os.getenv("DB_SCHEMA_MODE", "single").strip().lower()
    search_path = resolve_database_search_path(
        schema_mode,
        os.getenv("DB_SEARCH_PATH", ""),
        default_split="public,qc,sys,cdm,legacy",
    )

    engine_kwargs = {}
    if db_url.startswith("sqlite"):
        engine_kwargs["connect_args"] = {"check_same_thread": False}
    else:
        connect_args = {
            "connect_timeout": int(os.getenv("DB_CONNECT_TIMEOUT_SECONDS", "5")),
        }
        if search_path:
            connect_args["options"] = f"-csearch_path={search_path}"

        engine_kwargs.update({
            "pool_size": int(os.getenv("DB_POOL_SIZE", "10")),
            "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "20")),
            "pool_timeout": int(os.getenv("DB_POOL_TIMEOUT_SECONDS", "5")),
            "pool_recycle": int(os.getenv("DB_POOL_RECYCLE_SECONDS", "1800")),
            "pool_use_lifo": True,
            "connect_args": connect_args,
        })

    _engine = create_engine(db_url, pool_pre_ping=True, **engine_kwargs)
    _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
    logger.info(
        "SQLAlchemy 适配客户端连接池就绪: %s (schema_mode=%s, search_path=%s)",
        db_url.split("@")[-1] if "@" in db_url else db_url,
        schema_mode,
        search_path or "<default>",
    )
    if schema_mode == "split":
        from ..database.schema_hygiene import warn_if_split_schema_shadow_conflicts

        warn_if_split_schema_shadow_conflicts(_engine)
    return _SessionLocal


# ==================== Response 对象 ====================

class _Response:
    """兼容 Supabase 响应格式"""
    def __init__(self, data: Any = None, count: Optional[int] = None):
        self.data = data
        self.count = count


# ==================== Query Builder ====================

class _Query:
    """
    模拟 Supabase PostgREST 的链式查询构建器。
    支持的方法: select, eq, in_, is_, neq, gte, lte, gt, lt, like, ilike,
                or_, order, limit, range, single, insert, update, delete
    """

    def __init__(self, session_factory, table_name: str):
        self._session_factory = session_factory
        self._table = table_name
        self._method = "SELECT"
        self._columns = "*"
        self._filters: List[Tuple[str, str, Any]] = []  # (column, op, value)
        self._or_filters: List[str] = []  # raw OR filter strings
        self._orders: List[Tuple[str, bool]] = []  # (column, ascending)
        self._limit_val: Optional[int] = None
        self._range_val: Optional[Tuple[int, int]] = None
        self._single: bool = False
        self._count_mode: Optional[str] = None
        self._payload: Any = None

    # ---------- 方法设置 ----------

    def select(self, columns: str = "*", count: Optional[str] = None) -> _Query:
        self._method = "SELECT"
        self._columns = columns or "*"
        if count:
            self._count_mode = count
        return self

    def insert(self, payload: Any) -> _Query:
        self._method = "INSERT"
        self._payload = payload
        return self

    def update(self, payload: Any) -> _Query:
        self._method = "UPDATE"
        self._payload = payload
        return self

    def delete(self) -> _Query:
        self._method = "DELETE"
        return self

    # ---------- 过滤器 ----------

    def eq(self, column: str, value: Any) -> _Query:
        self._filters.append((column, "=", value))
        return self

    def neq(self, column: str, value: Any) -> _Query:
        self._filters.append((column, "!=", value))
        return self

    def gt(self, column: str, value: Any) -> _Query:
        self._filters.append((column, ">", value))
        return self

    def gte(self, column: str, value: Any) -> _Query:
        self._filters.append((column, ">=", value))
        return self

    def lt(self, column: str, value: Any) -> _Query:
        self._filters.append((column, "<", value))
        return self

    def lte(self, column: str, value: Any) -> _Query:
        self._filters.append((column, "<=", value))
        return self

    def like(self, column: str, pattern: str) -> _Query:
        self._filters.append((column, "LIKE", pattern))
        return self

    def ilike(self, column: str, pattern: str) -> _Query:
        self._filters.append((column, "ILIKE", pattern))
        return self

    def in_(self, column: str, values: list) -> _Query:
        self._filters.append((column, "IN", values))
        return self

    def is_(self, column: str, value: Any) -> _Query:
        self._filters.append((column, "IS", value))
        return self

    def is_not(self, column: str, value: Any) -> _Query:
        if value is not None and not isinstance(value, bool):
            raise ValueError("IS NOT only accepts NULL or boolean")
        self._filters.append((column, "IS NOT", value))
        return self

    def or_(self, filter_str: str) -> _Query:
        """兼容 Supabase 的 or_ 过滤，格式如 'col1.ilike.%val%,col2.ilike.%val%'"""
        self._or_filters.append(filter_str)
        return self

    # ---------- 排序/分页 ----------

    def order(self, column: str, options: Optional[Dict] = None,
              desc: bool = False, **kwargs) -> _Query:
        ascending = True
        if desc:
            ascending = False
        elif isinstance(options, dict) and "ascending" in options:
            ascending = bool(options["ascending"])
        elif "ascending" in kwargs:
            ascending = bool(kwargs["ascending"])
        self._orders.append((column, ascending))
        return self

    def limit(self, n: int) -> _Query:
        self._limit_val = int(n)
        return self

    def range(self, start: int, end: int) -> _Query:
        self._range_val = (start, end)
        return self

    def single(self) -> _Query:
        self._single = True
        self._limit_val = 1
        return self

    # ---------- 构建 SQL ----------

    def _build_where(self) -> Tuple[str, Dict[str, Any]]:
        """构建 WHERE 子句和参数"""
        clauses = []
        params: Dict[str, Any] = {}
        param_idx = 0

        for col, op, val in self._filters:
            quoted_col = _quote_identifier(col)
            pname = f"p{param_idx}"
            param_idx += 1

            if op == "IN":
                if not val:
                    clauses.append("FALSE")
                else:
                    placeholders = ", ".join(f":{pname}_{i}" for i in range(len(val)))
                    clauses.append(f"{quoted_col} IN ({placeholders})")
                    for i, v in enumerate(val):
                        params[f"{pname}_{i}"] = v
            elif op == "IS NOT":
                literal = "NULL" if val is None else ("TRUE" if val else "FALSE")
                clauses.append(f"{quoted_col} IS NOT {literal}")
            elif op == "IS":
                if val is None:
                    clauses.append(f"{quoted_col} IS NULL")
                elif isinstance(val, bool):
                    clauses.append(f'{quoted_col} IS {"TRUE" if val else "FALSE"}')
                else:
                    clauses.append(f"{quoted_col} IS NULL")
            else:
                clauses.append(f"{quoted_col} {op} :{pname}")
                params[pname] = val

        # 处理 or_ 过滤器：强制列名标识符白名单与运算符白名单，杜绝引号逃逸注入
        for or_str in self._or_filters:
            if not isinstance(or_str, str) or not or_str.strip():
                continue
            or_parts: List[str] = []
            last_param_key: Optional[str] = None
            last_op_name: Optional[str] = None
            for raw_part in or_str.split(","):
                part = raw_part.strip()
                segments = part.split(".", 2)
                if len(segments) < 3:
                    # 含逗号的搜索关键词（无三段结构）安全折叠回前一个 like/ilike 参数值，绝不拼接 SQL
                    if last_param_key is not None and last_op_name in {"ilike", "like"}:
                        params[last_param_key] = f"{params[last_param_key]},{raw_part}"
                        continue
                    raise ValueError("invalid_or_filter_clause")

                col, op_name, val = segments[0].strip(), segments[1].strip().lower(), segments[2]
                quoted_col = _quote_identifier(col)
                if op_name not in _ALLOWED_OR_OPS:
                    raise ValueError(f"invalid_or_filter_operator: {op_name}")

                if op_name == "is":
                    val_norm = val.strip().lower()
                    if val_norm == "null":
                        or_parts.append(f"{quoted_col} IS NULL")
                    elif val_norm == "true":
                        or_parts.append(f"{quoted_col} IS TRUE")
                    elif val_norm == "false":
                        or_parts.append(f"{quoted_col} IS FALSE")
                    else:
                        raise ValueError("invalid_or_filter_value")
                    last_param_key = None
                    last_op_name = op_name
                else:
                    sql_op = _ALLOWED_OR_OPS[op_name]
                    pname = f"p{param_idx}"
                    param_idx += 1
                    or_parts.append(f"{quoted_col} {sql_op} :{pname}")
                    params[pname] = val
                    last_param_key = pname
                    last_op_name = op_name
            if or_parts:
                clauses.append(f"({' OR '.join(or_parts)})")

        where = " AND ".join(clauses) if clauses else ""
        return where, params

    def _build_select_sql(self) -> Tuple[str, Dict[str, Any]]:
        where, params = self._build_where()

        # 列选择（简化：忽略关系查询，只取字段名）
        if self._columns == "*":
            cols = "*"
        else:
            # 过滤掉 Supabase 关系语法如 "rel!inner(col)"
            col_parts = []
            for c in self._columns.split(","):
                c = c.strip()
                if "(" not in c:
                    col_parts.append(f'"{c}"' if c != "*" else "*")
            cols = ", ".join(col_parts) if col_parts else "*"

        from ..services.clinical_read import clinical_adapter_table
        sql = f"SELECT {cols} FROM {_quote_qualified_identifier(clinical_adapter_table(self._table))}"
        if where:
            sql += f" WHERE {where}"

        if self._orders:
            order_clauses = [
                f'{_quote_identifier(col)} {"ASC" if asc else "DESC"}'
                for col, asc in self._orders
            ]
            sql += " ORDER BY " + ", ".join(order_clauses)

        if self._range_val:
            offset = self._range_val[0]
            limit = self._range_val[1] - self._range_val[0] + 1
            sql += f" LIMIT {limit} OFFSET {offset}"
        elif self._limit_val is not None:
            sql += f" LIMIT {self._limit_val}"

        return sql, params

    def _build_count_sql(self) -> Tuple[str, Dict[str, Any]]:
        where, params = self._build_where()
        from ..services.clinical_read import clinical_adapter_table
        sql = f"SELECT COUNT(*) FROM {_quote_qualified_identifier(clinical_adapter_table(self._table))}"
        if where:
            sql += f" WHERE {where}"
        return sql, params

    # ---------- 执行 ----------

    def execute(self) -> _Response:
        """同步执行"""
        session_factory = self._session_factory
        if session_factory is None:
            return _Response(data=[], count=0)

        session = session_factory()
        try:
            if self._method == "SELECT":
                return self._exec_select(session)
            elif self._method == "INSERT":
                return self._exec_insert(session)
            elif self._method == "UPDATE":
                return self._exec_update(session)
            elif self._method == "DELETE":
                return self._exec_delete(session)
            else:
                return _Response(data=[])
        except Exception:
            session.rollback()
            logger.error("database_query_failed method=%s table=%s", self._method, self._table)
            raise
        finally:
            session.close()

    async def execute_async(self) -> _Response:
        """异步执行（在线程池中运行同步代码）"""
        from anyio import to_thread
        return await to_thread.run_sync(self.execute)

    def _exec_select(self, session) -> _Response:
        sql, params = self._build_select_sql()
        result = session.execute(text(sql), params)
        rows = [dict(row._mapping) for row in result]

        count = None
        if self._count_mode:
            count_sql, count_params = self._build_count_sql()
            count_result = session.execute(text(count_sql), count_params)
            count = count_result.scalar()

        if self._single:
            data = rows[0] if rows else None
        else:
            data = rows

        return _Response(data=data, count=count)

    @staticmethod
    def _serialize_params(row: dict) -> dict:
        """将 dict/list 类型的值序列化为 JSON 字符串，防止 psycopg2 报错。"""
        import json as _json
        out = {}
        for k, v in row.items():
            if isinstance(v, (dict, list)):
                out[k] = _json.dumps(v, ensure_ascii=False, default=str)
            else:
                out[k] = v
        return out

    def _exec_insert(self, session) -> _Response:
        payload = self._payload
        if isinstance(payload, dict):
            payload = [payload]

        if not payload:
            return _Response(data=[])

        results = []
        for row in payload:
            cols = list(row.keys())
            col_str = ", ".join(_quote_identifier(c) for c in cols)
            val_str = ", ".join(f":{c}" for c in cols)
            sql = (
                f"INSERT INTO {_quote_qualified_identifier(self._table)} "
                f"({col_str}) VALUES ({val_str}) RETURNING *"
            )
            result = session.execute(text(sql), self._serialize_params(row))
            inserted = [dict(r._mapping) for r in result]
            results.extend(inserted)

        session.commit()
        return _Response(data=results)

    def _exec_update(self, session) -> _Response:
        if not self._payload:
            return _Response(data=[])

        where, params = self._build_where()
        set_parts = []
        for key, val in self._payload.items():
            quoted_key = _quote_identifier(key)
            pname = f"set_{key}"
            set_parts.append(f"{quoted_key} = :{pname}")
            # dict/list 需序列化为 JSON 字符串
            if isinstance(val, (dict, list)):
                import json as _json
                params[pname] = _json.dumps(val, ensure_ascii=False, default=str)
            else:
                params[pname] = val

        sql = f"UPDATE {_quote_qualified_identifier(self._table)} SET {', '.join(set_parts)}"
        if where:
            sql += f" WHERE {where}"
        sql += " RETURNING *"

        result = session.execute(text(sql), params)
        rows = [dict(r._mapping) for r in result]
        session.commit()
        return _Response(data=rows)

    def _exec_delete(self, session) -> _Response:
        where, params = self._build_where()
        sql = f"DELETE FROM {_quote_qualified_identifier(self._table)}"
        if where:
            sql += f" WHERE {where}"
        sql += " RETURNING *"

        result = session.execute(text(sql), params)
        rows = [dict(r._mapping) for r in result]
        session.commit()
        return _Response(data=rows)


# ==================== RPC 调用 ====================

class _RpcCall:
    """模拟 Supabase RPC 调用 — 映射为 PG 函数调用"""

    def __init__(self, session_factory, function_name: str, params: Optional[Dict] = None):
        self._session_factory = session_factory
        self._function_name = function_name
        self._params = params or {}

    def execute(self) -> _Response:
        session_factory = self._session_factory
        if session_factory is None:
            return _Response(data=None)

        session = session_factory()
        try:
            # 构建 SELECT function_name(param1 => :p1, ...)
            if self._params:
                param_str = ", ".join(f"{k} => :{k}" for k in self._params)
                sql = f"SELECT * FROM {self._function_name}({param_str})"
            else:
                sql = f"SELECT * FROM {self._function_name}()"

            result = session.execute(text(sql), self._params)
            rows = [dict(r._mapping) for r in result]
            return _Response(data=rows)
        except Exception:
            logger.error("database_rpc_failed function=%s", self._function_name)
            raise
        finally:
            session.close()

    async def execute_async(self) -> _Response:
        from anyio import to_thread
        return await to_thread.run_sync(self.execute)


# ==================== 主客户端 ====================

class _PgClient:
    """SQLAlchemy 版 Supabase 兼容客户端"""

    def __init__(self, session_factory):
        self._session_factory = session_factory

    def table(self, table_name: str) -> _Query:
        canonical_name = _SCHEMA_OWNED_TABLES.get(table_name, table_name)
        return _Query(self._session_factory, canonical_name)

    def rpc(self, function_name: str, params: Optional[Dict] = None) -> _RpcCall:
        return _RpcCall(self._session_factory, function_name, params)


# ==================== 公共 API（替代原 supabase_client.py） ====================

_client: Optional[_PgClient] = None


def get_supabase() -> Optional[_PgClient]:
    """获取数据库客户端（SQLAlchemy 适配版）

    返回值兼容原 Supabase Client 的链式 API：
        sb = get_supabase()
        sb.table("qc_tasks").select("*").eq("id", task_id).execute()

    24 个路由文件无需修改。
    """
    global _client
    if _client is not None:
        return _client

    session_factory = _get_session_factory()
    if session_factory is None:
        logger.warning("无法创建 SQLAlchemy 会话工厂，get_supabase() 返回 None")
        return None

    _client = _PgClient(session_factory)
    logger.info("SQLAlchemy 适配客户端已就绪（替代 Supabase）")
    return _client


async def async_execute(query):
    """统一的异步执行辅助函数（兼容原接口）

    - 若 query 提供异步 execute_async，直接 await；执行期异常直接向上传播，禁止回退二次执行
    - 否则在线程池中运行同步 execute
    """
    import inspect
    from unittest.mock import MagicMock

    exec_async = getattr(query, "execute_async", None)
    if callable(exec_async):
        is_plain_mock_attr = (
            isinstance(exec_async, MagicMock)
            and not inspect.iscoroutinefunction(exec_async)
        )
        if not is_plain_mock_attr:
            result = exec_async()
            if inspect.isawaitable(result):
                return await result
            return result
    from anyio import to_thread
    return await to_thread.run_sync(query.execute)

"""Caché 的 ODBC/JDBC 可选适配器。"""

from __future__ import annotations

import importlib
import re
from collections.abc import Sequence
from contextlib import suppress
from time import monotonic
from typing import Any, cast

from medqc_ingest.config import SourceSettings
from medqc_ingest.domain import ErrorKind, IngestError, InterfaceSpec


class JdbcFailure(IngestError):
    """只保留驱动异常类别和结构化错误码，不解析自由文本。"""

    def __init__(self, stage: str, started: float, cause: Exception) -> None:
        super().__init__(
            ErrorKind.SOURCE_CONNECT if stage == "jdbc_connect" else ErrorKind.SOURCE_QUERY, stage
        )
        self.diagnostic: dict[str, Any] = {"elapsed_ms": int((monotonic() - started) * 1000)}
        pending = [cause]
        seen = set()
        while pending and len(seen) < 12:
            current = pending.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            name = type(current).__name__.split(".")[-1]
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name):
                self.diagnostic.setdefault("jdbc_exception", name)
            with suppress(Exception):
                state = str(current.getSQLState())
                if re.fullmatch("[A-Z0-9]{5}", state):
                    self.diagnostic.update(
                        sqlstate=state,
                        jdbc_exception=name
                        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name)
                        else "SQLException",
                    )
            with suppress(Exception):
                number = int(current.getErrorCode())
                if abs(number) <= 999999:
                    self.diagnostic["native"] = number
            if "sqlstate" in self.diagnostic:
                break
            if isinstance(current, BaseException):
                pending.extend(
                    v
                    for v in (current.__context__, current.__cause__, *current.args)
                    if isinstance(v, BaseException)
                )
            for getter in ("getCause", "getNextException"):
                with suppress(Exception):
                    linked = getattr(current, getter)()
                    if linked is not None:
                        pending.append(linked)


class _DbApiSourceCursor:
    def __init__(self, cursor: Any, *, jdbc: bool = False) -> None:
        self._cursor = cursor
        self._jdbc = jdbc
        description = getattr(cursor, "description", None) or ()
        self._columns = tuple(str(column[0]) for column in description)
        self._source_types = tuple(
            _safe_type_name(column[1] if len(column) > 1 else None) for column in description
        )

    @property
    def columns(self) -> Sequence[str]:
        return self._columns

    @property
    def source_types(self) -> Sequence[str]:
        return self._source_types

    def fetchmany(self, size: int) -> Sequence[Sequence[Any]]:
        started = monotonic()
        try:
            return cast(Sequence[Sequence[Any]], self._cursor.fetchmany(size))
        except Exception as exc:
            if self._jdbc:
                raise JdbcFailure("source_fetchmany", started, exc) from None
            raise IngestError(ErrorKind.SOURCE_QUERY, "source_fetchmany") from None

    def close(self) -> None:
        with suppress(Exception):
            self._cursor.close()


class OdbcSourceAdapter:
    def __init__(self, settings: SourceSettings) -> None:
        self._settings = settings
        self._connection: Any | None = None

    def open(self) -> None:
        try:
            pyodbc = importlib.import_module("pyodbc")
        except ImportError:
            raise IngestError(ErrorKind.CONFIGURATION, "odbc_driver_unavailable") from None
        connection_string = (
            f"DRIVER={{{self._settings.odbc_driver}}};"
            f"SERVER={self._settings.host};PORT={self._settings.port};"
            f"DATABASE={self._settings.namespace};UID={self._settings.user};"
            f"PWD={self._settings.password()};"
        )
        try:
            self._connection = pyodbc.connect(connection_string, autocommit=True, timeout=30)
        except Exception:
            raise IngestError(ErrorKind.SOURCE_CONNECT, "odbc_connect") from None

    def query(self, spec: InterfaceSpec, arguments: Sequence[str]) -> _DbApiSourceCursor:
        if self._connection is None:
            raise IngestError(ErrorKind.SOURCE_CONNECT, "odbc_not_open")
        if len(arguments) != spec.argument_count:
            raise IngestError(ErrorKind.CONFIGURATION, "source_argument_count")
        try:
            cursor = self._connection.cursor()
            placeholders = ",".join("?" for _ in arguments)
            cursor.execute(f"{{CALL {spec.procedure}({placeholders})}}", *arguments)
            return _DbApiSourceCursor(cursor)
        except Exception:
            raise IngestError(ErrorKind.SOURCE_QUERY, "odbc_call") from None

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            with suppress(Exception):
                connection.close()


class JdbcSourceAdapter:
    def __init__(self, settings: SourceSettings) -> None:
        self._settings = settings
        self._connection: Any | None = None

    def open(self) -> None:
        if not self._settings.jdbc_driver or not self._settings.jdbc_url:
            raise IngestError(ErrorKind.CONFIGURATION, "jdbc_settings_missing")
        try:
            jaydebeapi = importlib.import_module("jaydebeapi")
        except ImportError:
            raise IngestError(ErrorKind.CONFIGURATION, "jdbc_driver_unavailable") from None
        started = monotonic()
        try:
            self._connection = jaydebeapi.connect(
                self._settings.jdbc_driver,
                self._settings.jdbc_url,
                [self._settings.user, self._settings.password()],
                list(self._settings.jdbc_jars),
            )
        except Exception as exc:
            raise JdbcFailure("jdbc_connect", started, exc) from None

    def query(self, spec: InterfaceSpec, arguments: Sequence[str]) -> _DbApiSourceCursor:
        if self._connection is None:
            raise IngestError(ErrorKind.SOURCE_CONNECT, "jdbc_not_open")
        if len(arguments) != spec.argument_count:
            raise IngestError(ErrorKind.CONFIGURATION, "source_argument_count")
        started = monotonic()
        try:
            cursor = self._connection.cursor()
            placeholders = ",".join("?" for _ in arguments)
            # Linux Caché JDBC POC验证的是SQL CALL，保持绑定参数，不依赖ODBC escape重写。
            cursor.execute(f"CALL {spec.procedure}({placeholders})", tuple(arguments))
            return _DbApiSourceCursor(cursor, jdbc=True)
        except Exception as exc:
            raise JdbcFailure("jdbc_call", started, exc) from None

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            with suppress(Exception):
                connection.close()


def create_source_adapter(settings: SourceSettings) -> OdbcSourceAdapter | JdbcSourceAdapter:
    if settings.adapter == "odbc":
        return OdbcSourceAdapter(settings)
    if settings.adapter == "jdbc":
        return JdbcSourceAdapter(settings)
    raise IngestError(ErrorKind.CONFIGURATION, "source_adapter_unknown")


def _safe_type_name(value: Any) -> str:
    name = getattr(value, "__name__", None) or type(value).__name__
    safe = "".join(character for character in str(name) if character.isalnum() or character == "_")
    return safe[:64] or "unknown"

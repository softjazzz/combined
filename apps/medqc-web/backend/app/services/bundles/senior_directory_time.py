"""病历池只读装饰已获授权的标准查房文书；调用方提供当前住院的完整目录。"""
from collections import Counter
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from ...database import clinical_connection
from .. import case_material_snapshot
from ..validation_material_source import is_material_copy
from .emr_view import build_documents_tree

_BEIJING = timezone(timedelta(hours=8))
_SQL = text("""
    SELECT document_id, record_datetime
      FROM sync_material.senior_directory_time_current
     WHERE institute_id = :inst AND patient_id = :patient AND visit_id = :visit
       AND document_id IN :ids
""").bindparams(bindparam("ids", expanding=True))
_logger = logging.getLogger(__name__)


def _clock(value):
    if not value:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=_BEIJING)).astimezone(_BEIJING).isoformat()
    except (ValueError, OverflowError):
        return None


def _read(identity, ids):
    try:
        with clinical_connection.get_engine().connect() as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                conn.exec_driver_sql("SET LOCAL statement_timeout = 3000")
            rows = conn.execute(_SQL, dict(zip(("inst", "patient", "visit"), identity), ids=ids)).all()
    except SQLAlchemyError as exc:
        # 可选视图尚未发布或不可读时，原文、提交时间仍可读；日志不含绑定值。
        _logger.warning("查房目录时间读取失败 error_type=%s", type(exc).__name__)
        return {}, "unavailable"
    counts = Counter(row[0] for row in rows)
    return {key: _clock(value) for key, value in rows if counts[key] == 1}, "available"


def decorate(payload, identity):
    if (not all(identity) or not clinical_connection.configured() or case_material_snapshot.current() is not None
            or is_material_copy(identity[1], identity[2])):
        return payload
    docs = payload.get("documents", [])
    senior = [doc for doc in docs if doc.get("doc_type") == "senior_course_record"
              and doc.get("source") == "bundle" and not doc.get("version_id")]
    if not senior:
        return payload
    counts = Counter(doc.get("document_id") for doc in senior)
    ids = [doc["document_id"] for doc in senior if doc.get("document_id") and counts[doc["document_id"]] == 1]
    mapped, status = _read(identity, ids) if ids else ({}, "available")
    projected = {}
    for doc in senior:
        value = mapped.get(doc.get("document_id"))
        source = "clinical"
        if not value:
            value = _clock(doc.get("submit_time"))
            source = "submit"
        if not value:
            # 此标准类型在 022509 的装配器中，缺记录、提交后只会取最后修改或更新时间。
            value = _clock(doc.get("sort_time")) if doc.get("record_time_source") == "fallback_display_time" else None
            source = "update" if value else "missing"
        projected[id(doc)] = {**doc, "directory_time": value, "directory_time_source": source}
    ordered = iter(sorted(projected.values(), key=lambda d: (
        not d["directory_time"], datetime.fromisoformat(d["directory_time"]) if d["directory_time"] else None,
        d.get("document_id") or "", d.get("doc_key") or "",
    )))
    documents = [next(ordered) if id(doc) in projected else doc for doc in docs]
    return {**payload, "documents": documents, "documents_tree": build_documents_tree(documents),
            "senior_directory_time_status": status}

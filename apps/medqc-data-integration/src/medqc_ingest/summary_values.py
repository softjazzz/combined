"""阶段小结候选专用严格标量/时间转换；不改变现有40接口的语义。"""

import re
from datetime import datetime

from medqc_ingest.domain import ErrorKind, IngestError, _temporal_source


def validate_source_rows(columns, rows):
    for row in rows:
        if len(row) != len(columns):
            raise IngestError(ErrorKind.SCHEMA, "row_width_mismatch")
        # 探测仅证明字符串/NULL。未验收CLOB、Java对象或数字键不能靠str()蒙混通过。
        if any(value is not None and not isinstance(value, str) for value in row):
            raise IngestError(ErrorKind.SCHEMA, "summary_source_scalar_unverified")


def project_value(value, target_type):
    if value is not None and not isinstance(value, str):
        # 同样保护从旧raw发布的路径，拒绝已被通用normalize包装的未知对象表示。
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "summary_source_scalar_unverified")
    if target_type == "text":
        return value
    if value is not None and value.strip() and not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?"
        r"(?:Z|[+-]\d{2}:?\d{2})?",
        value.strip(),
    ):
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "summary_timestamp_precision_unconfirmed")
    parsed = _temporal_source(value, "summary_timestamp_invalid")
    if parsed is None:
        return None
    if not isinstance(parsed, datetime):
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "summary_timestamp_precision_unconfirmed")
    if (target_type == "timestamptz" and parsed.tzinfo is None) or (
        target_type == "datetime" and parsed.tzinfo is not None
    ):
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "summary_timestamp_zone_unconfirmed")
    return parsed

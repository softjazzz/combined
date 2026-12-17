"""错误分类仅使用受控码和SQLSTATE；提交未知优先于可重试网络错误。"""

from collections.abc import Mapping
from typing import Any

UNKNOWN_COMMIT = frozenset(
    {
        "commit_data",
        "commit_cdm",
        "commit_publish_lineage",
        "mark_publish_succeeded",
        "mark_batch_succeeded",
        "lease_lost",
        "data_commit_unknown",
        "delivery_source_commit_unconfirmed",
    }
)


def classify(error: Mapping[str, Any], *, uncertain: bool = False) -> dict[str, str]:
    location = error.get("error_location", error.get("location"))
    state = error.get("sqlstate")
    kind = error.get("error_kind", error.get("code", ""))
    if uncertain or location in UNKNOWN_COMMIT:
        return {
            "category": "commit_unknown",
            "retry_policy": "reconcile",
            "failure_scope": "global",
        }
    if state in {"42501", "28P01", "28000"} or kind in {
        "configuration_error",
        "interface_not_registered",
    }:
        return {"category": "access_config", "retry_policy": "manual", "failure_scope": "global"}
    if kind in {"publish_contract_error", "schema_validation_error", "key_validation_error"}:
        return {"category": "contract_data", "retry_policy": "manual", "failure_scope": "unit"}
    # 独立 JDBC 查询超时不阻断其他接口。连接失败及提交未知仍走全局保护。
    if kind == "source_query_error" and "jdbc_exception" in error and state in {"HYT00", "HYT01"}:
        return {"category": "transient", "retry_policy": "manual", "failure_scope": "unit"}
    if state in {"40001", "40P01", "08001", "08003", "08006", "08S01", "HYT00", "HYT01"}:
        return {
            "category": "transient",
            "retry_policy": "bounded",
            "failure_scope": "unit" if state in {"40001", "40P01"} else "global",
        }
    if kind in {"lock_conflict", "daily_technical_failure"}:
        return {"category": "transient", "retry_policy": "bounded", "failure_scope": "unit"}
    if kind in {"source_connect_error", "ingest_connect_error", "cdm_connect_error"}:
        return {"category": "source_unknown", "retry_policy": "manual", "failure_scope": "global"}
    return {"category": "source_unknown", "retry_policy": "manual", "failure_scope": "unit"}

"""锁定单日全量 Caché 计划的声明、复用凭证和应执行单元。"""

from datetime import date
from typing import Any

from medqc_ingest.control.accepted import PROFILE
from medqc_ingest.control.admission import dated_units
from medqc_ingest.control.cache_day_proof import approved_cache_interfaces, valid_cache_dependency
from medqc_ingest.control.models import ControlError


def partial_units(request: dict[str, Any]) -> list[dict[str, Any]]:
    """根据内部凭证构建补集；调用方另外核对来源和已持久化的单元。"""
    invalid = ControlError("invalid_job_request", "partial_cache_day_scope")
    fields = {
        "profile",
        "mode",
        "interfaces",
        "publish",
        "plan_version",
        "start_date",
        "end_date",
        "reused_cache",
    }
    if set(request) - {"units"} != fields:
        raise invalid
    day = request["start_date"]
    try:
        parsed = date.fromisoformat(day)
    except (TypeError, ValueError):
        raise invalid from None
    names = request["interfaces"]
    reused = request["reused_cache"]
    approved = approved_cache_interfaces()
    if (
        request["profile"] != PROFILE
        or request["mode"] != "replay"
        or request["publish"] is not True
        or type(request["plan_version"]) is not int
        or request["plan_version"] != 2
        or day != parsed.isoformat()
        or day != request["end_date"]
        or parsed < date(1900, 1, 1)
        or not isinstance(names, list)
        or not all(isinstance(name, str) for name in names)
        or len(names) != len(approved)
        or set(names) != approved
        or not isinstance(reused, dict)
        or not reused.keys() <= approved
        or not all(valid_cache_dependency(proof) for proof in reused.values())
    ):
        raise invalid
    for key in ("batch", "operation"):
        if len({proof[key] for proof in reused.values()}) != len(reused):
            raise invalid
    return dated_units(sorted(approved - reused.keys()), [day], True)

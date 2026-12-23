"""对有版本约束的来源拒绝逆序或无法排序的变更。批次号不代表源版本。"""

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from medqc_ingest.domain import ErrorKind, IngestError, _project_value, denormalize

ORDERS = {"web.inpat_drug_order", "web.inpat_nondrug_order"}


REVIEW_INTERFACES = ORDERS | {
    "web.exam_item_report", "web.labtest_master", "web.labtest_item", "web.labtest_item_report",
}
REVIEW_COUNTS = ("review_keys", "review_rows", "four_revisited", "four_accounted")


ORDER_REVIEWS = (
    "order_older_window",
    "order_clock_conflict",
    "order_terminal_change",
    "order_name_conflict",
)
_ORDER_NAMES = {"web.inpat_drug_order": "brand_name", "web.inpat_nondrug_order": "order_name"}
_CONTEXT = {"discharge_date", "inpatient_duration"}


def report_identity(row: Mapping[str, Any]) -> tuple[Any, ...]:
    report = row.get("report_id")
    if not isinstance(report, str) or not report.strip():
        raise IngestError(ErrorKind.KEY, "exam_report_id_missing")
    return tuple(row.get(k) for k in ("report_id", "order_id", "application_id", "execution_id"))


def revision(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", value):
        raise IngestError(ErrorKind.KEY, "supply_version_invalid")
    return int(value)


def _clock(row: Mapping[str, Any], key: str) -> datetime | None:
    value = denormalize(row.get(key))
    if value is None:
        return None
    if not isinstance(value, datetime) and not (
        isinstance(value, str)
        and re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", value.strip())
    ):
        raise IngestError(ErrorKind.KEY, "supply_version_unknown")
    return _project_value(row[key], "datetime")


def _regresses(old: Mapping[str, Any], new: Mapping[str, Any], key: str) -> bool:
    before, after = _clock(old, key), _clock(new, key)
    return before is not None and (after is None or after < before)


# 两端共用同一字符集合，只用于状态比较，不改写载荷或投影。
_STATUS_PADDING = " \t\r\n\v\f\u00a0\u3000"
_SQL_PADDING = " || ".join(f"chr({ord(c)})" for c in _STATUS_PADDING)


def _status(value: Any) -> Any:
    return value.strip(_STATUS_PADDING) if isinstance(value, str) else value


def _tied_order(
    interface: str, old: Mapping[str, Any], new: Mapping[str, Any], dated: bool
) -> str | None:
    """同钟只允许已核实的非投影字段和单字段补空，不拼接两个版本。"""
    if old.keys() != new.keys() or interface not in _ORDER_NAMES:
        return "order_clock_conflict"
    delta = {k for k in old if old[k] != new[k]}
    if delta and delta <= _CONTEXT:
        return None
    name = _ORDER_NAMES[interface]
    if delta == {name}:
        if (dated and old[name] is None and isinstance(new[name], str)
                and new[name].strip(_STATUS_PADDING)):
            return None
        return "order_name_conflict"
    if (
        dated
        and interface == "web.inpat_nondrug_order"
        and "carried_datetime" in delta
        and delta <= _CONTEXT | {"carried_datetime", "carrier"}
        and old["carried_datetime"] is None
        and _clock(new, "carried_datetime") is not None
    ):
        return None
    return "order_clock_conflict"


_TERMINAL = ("停止", "撤销", "作废", "取消")
_TRANSITIONS = {
    "新开": ("核实", "执行", *_TERMINAL),
    "核实": ("执行", *_TERMINAL),
    "执行": _TERMINAL,
}
# 未确认的 NULL 时钟推进不开放。事件只能否决矛盾，不能代替版本。
_STARTS = ("prescribed_datetime", "reviewed_datetime")


def _timeline_conflict(old, new, incoming):
    previous = _clock(old, "carried_datetime")
    carried = _clock(new, "carried_datetime")
    if previous and (not carried or carried < previous):
        return True
    if carried and any(
        t and carried < t for r in (old, new) for k in _STARTS if (t := _clock(r, k))
    ):
        return True
    # 执行人仅在原始快照中存在，必须在生成新代际之前比较。
    if _status(old.get("carrier")) and not _status(new.get("carrier")):
        return True
    if incoming == "停止":
        end = _clock(new, "planned_end_datetime")
        if end and carried and end < carried:
            return True
    return False


def _timeline_sql(incoming):
    carried = "EXCLUDED.carried_datetime"
    terms = ["(cdm_row.carried_datetime IS NULL OR "
             "EXCLUDED.carried_datetime >= cdm_row.carried_datetime)"]
    for alias in ("cdm_row", "EXCLUDED"):
        for k in _STARTS:
            terms.append(f"({carried} IS NULL OR {alias}.{k} IS NULL OR {carried}>={alias}.{k})")
    terms.append(f"({incoming} IS DISTINCT FROM '停止' OR {carried} IS NULL OR "
                 "EXCLUDED.planned_end_datetime IS NULL OR "
                 f"(EXCLUDED.planned_end_datetime AT TIME ZONE 'Asia/Shanghai') >= {carried})")
    return " AND ".join(terms)


def order_conflict(
    old: Mapping[str, Any], new: Mapping[str, Any], *, interface: str = ""
) -> str | None:
    """状态推进必须有可比较且严格前进的修改时钟。"""
    current, incoming = _status(old.get("order_status")), _status(new.get("order_status"))
    if current != incoming and (
        incoming not in _TRANSITIONS.get(current, ())
    ):
        return "order_terminal_change"
    try:
        before = _clock(old, "last_modified_datetime")
        after = _clock(new, "last_modified_datetime")
        if _regresses(old, new, "update_time") or _timeline_conflict(old, new, incoming):
            return "order_clock_conflict"
        if before == after:
            return _tied_order(interface, old, new, before is not None)
        if before is None or after is None or after < before:
            return "order_clock_conflict"
    except IngestError as exc:
        if exc.location not in {
            "supply_version_unknown",
            "invalid_datetime",
            "abnormal_clinical_date",
        }:
            raise
        return "order_clock_conflict"
    return None


# 两个接口都没有源修订号。只比较同名、可比的源钟，不能用事件时间或到达次序破平。
DUAL_CLOCK = {"web.labtest_master": "labtest_result_status", "web.anesthesia_record": "document_status"}
_CLOCKS = ("last_modified_datetime", "update_time")
_STAMP = re.compile(
    r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d{1,6})?"
    r"(?:Z|[+-](?:(?:0\d|1[0-3]):?[0-5]\d|14:?00))?"
)


def supply_time(row, key):
    value = denormalize(row.get(key))
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, str) and not _STAMP.fullmatch(value.strip()):
        raise IngestError(ErrorKind.KEY, "dual_invalid_time")
    try:
        result = _clock(row, key)
    except (IngestError, OverflowError, ValueError):
        raise IngestError(ErrorKind.KEY, "dual_invalid_time") from None
    if result is None or not 1900 <= result.year <= 2100:
        raise IngestError(ErrorKind.KEY, "dual_invalid_time")
    return result


# 仅双钟接口防清空使用。固定 Unicode White_Space 和 Python 额外的四个空白分隔符。
_DUAL_BLANK = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _dual_blank(value):
    return value is None or (isinstance(value, str) and not value.strip(_DUAL_BLANK))


def dual_reason(interface, old, new):
    try:
        after = [supply_time(new, k) for k in _CLOCKS]
        if old is None:
            return None
        before = [supply_time(old, k) for k in _CLOCKS]
    except IngestError as exc:
        return exc.location
    if old == new:
        return None
    pairs = [(a, b) for a, b in zip(before, after) if a is not None and b is not None]
    if not pairs or any(a is not None and b is None for a, b in zip(before, after)):
        return "dual_clock_missing"
    ahead = any(b > a for a, b in pairs)
    if any(b < a for a, b in pairs):
        return "dual_clock_conflict" if ahead else "dual_older"
    if not ahead:
        return "dual_same_clock"
    status = DUAL_CLOCK[interface]
    # 没有正式状态变迁合同，不自动接受状态切换或终态改写。
    if old.get(status) != new.get(status) or _status(old.get(status)) in _TERMINAL:
        return "dual_status"
    for key, value in old.items():
        if not _dual_blank(value) and _dual_blank(new.get(key)):
            return "dual_clear"
    return None


def _dual_sql(table, columns):
    status = DUAL_CLOCK["web." + table]
    if not {*_CLOCKS, status} <= set(columns) or not all(
        re.fullmatch("[a-z][a-z0-9_]*", k) for k in columns
    ):
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "supply_column")
    # 固定字符常量，避免在每列重复解析 chr 拼接表达式。
    pad = "'" + _STATUS_PADDING + "'"
    advance = " OR ".join(f"EXCLUDED.{k}>cdm_row.{k}" for k in _CLOCKS)
    terms = [f"({advance})", f"cdm_row.{status} IS NOT DISTINCT FROM EXCLUDED.{status}",
             f"coalesce(btrim(cdm_row.{status},{pad}), '') NOT IN {_TERMINAL}"]
    for k in _CLOCKS:
        terms.append(f"(cdm_row.{k} IS NULL OR EXCLUDED.{k}>=cdm_row.{k})")
    # 仅检查长度，不使用排序规则比较空串，也不改写投影值。
    blank = "'" + _DUAL_BLANK + "'"
    for k in columns:
        terms.append(
            f"(coalesce(length(btrim(cdm_row.{k}::text,{blank})),0)=0 OR "
            f"length(btrim(EXCLUDED.{k}::text,{blank}))>0)"
        )
    return " AND ".join(terms)


def check_change(interface: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> None:
    if "source_revision" in new and "source_revision" not in old:
        # 升级首版只能在原载荷逐列相同的前提下追加字段，不猜测旧版本顺序。
        revision(new["source_revision"])
        if not old.keys() <= new.keys() or any(old[k] != new[k] for k in old):
            raise IngestError(ErrorKind.KEY, "supply_version_baseline_mismatch")
        return
    if "source_revision" in new or "source_revision" in old:
        if interface == "web.exam_item_report" and report_identity(old) != report_identity(new):
            raise IngestError(ErrorKind.KEY, "exam_report_identity_changed")
        if interface == "web.inpat_registration" and old.get("event_id") != new.get("event_id"):
            raise IngestError(ErrorKind.KEY, "registration_event_changed")
        if revision(new.get("source_revision")) <= revision(old.get("source_revision")):
            raise IngestError(ErrorKind.KEY, "supply_version_not_newer")
    elif interface in DUAL_CLOCK:
        if reason := dual_reason(interface, old, new):
            raise IngestError(ErrorKind.KEY, reason)
    elif interface == "web.exam_item_report":
        from medqc_ingest.exam_duplicates import ALLOWED_VARIATIONS

        if any(old.get(k) != new.get(k) for k in (set(old) | set(new)) - ALLOWED_VARIATIONS):
            raise IngestError(ErrorKind.KEY, "exam_duplicate_clinical_conflict")
        if any(_regresses(old, new, k) for k in ("last_modified_datetime", "update_time")):
            raise IngestError(ErrorKind.KEY, "exam_duplicate_order_unproven")
    elif interface in ORDERS:
        if order_conflict(old, new, interface=interface):
            raise IngestError(ErrorKind.KEY, "supply_version_not_newer")


def target_guard(table: str, columns: tuple[str, ...]) -> str:
    if "web." + table in DUAL_CLOCK and "source_revision" not in columns:
        return _dual_sql(table, columns)
    if table == "surgery_safecheck_record" and "surgeon_statement" in columns:
        from medqc_ingest.safecheck import FIELDS

        return "EXCLUDED.last_modified_datetime > cdm_row.last_modified_datetime AND " + " AND ".join(
            f"(NULLIF(btrim(cdm_row.{k}, {_SQL_PADDING}), '') IS NULL OR "
            f"NULLIF(btrim(EXCLUDED.{k}, {_SQL_PADDING}), '') IS NOT NULL)" for k in FIELDS
        )
    if "source_revision" in columns:
        version = "EXCLUDED.source_revision::bigint > cdm_row.source_revision::bigint"
        if table == "inpat_registration":
            return version + " AND cdm_row.event_id=EXCLUDED.event_id"
        if table in {
            "admission_record",
            "first_course_record",
            "consultation_record",
            "exam_item_report",
        }:
            # 切换基线时只可填空；已有非空临床字段必须相等。列名来自固定合同。
            if not all(re.fullmatch("[a-z][a-z0-9_]*", k) for k in columns):
                raise IngestError(ErrorKind.PUBLISH_CONTRACT, "supply_column")
            same = " AND ".join(
                f"(cdm_row.{k} IS NULL OR cdm_row.{k} IS NOT DISTINCT FROM EXCLUDED.{k})"
                for k in columns
            )
            if table == "exam_item_report":
                version += " AND " + " AND ".join(
                    f"cdm_row.{k} IS NOT DISTINCT FROM EXCLUDED.{k}"
                    for k in ("report_id", "application_id", "execution_id", "order_id")
                )
            return f"({version}) OR (cdm_row.source_revision IS NULL AND {same})"
        return version
    if table == "exam_item_report":
        # 旧合同没有修订号。目标端未知来源的临床差异同样禁止覆盖。
        if not all(re.fullmatch("[a-z][a-z0-9_]*", k) for k in columns):
            raise IngestError(ErrorKind.PUBLISH_CONTRACT, "supply_column")
        same = " AND ".join(
            f"cdm_row.{k} IS NOT DISTINCT FROM EXCLUDED.{k}"
            for k in columns
            if k not in ("last_modified_datetime", "update_time")
        )
        return (
            same
            + " AND "
            + " AND ".join(
                f"(cdm_row.{k} IS NULL OR EXCLUDED.{k} >= cdm_row.{k})"
                for k in ("last_modified_datetime", "update_time")
            )
        )
    if table == "diagnosis":
        return (
            "EXCLUDED.diagnosis_updatetime > cdm_row.diagnosis_updatetime AND "
            "EXCLUDED.last_modified_datetime > cdm_row.last_modified_datetime AND "
            "(EXCLUDED.update_time >= cdm_row.update_time OR "
            "(EXCLUDED.update_time IS NULL AND cdm_row.update_time IS NULL))"
        )
    if "web." + table in ORDERS:
        current = f"btrim(cdm_row.order_status, {_SQL_PADDING})"
        incoming = f"btrim(EXCLUDED.order_status, {_SQL_PADDING})"
        allowed = " OR ".join(
            f"({current}='{src}' AND {incoming}='{dst}')"
            for src, targets in _TRANSITIONS.items() for dst in targets
        )
        advancing = (
            "EXCLUDED.last_modified_datetime > cdm_row.last_modified_datetime AND "
            "(cdm_row.update_time IS NULL OR EXCLUDED.update_time >= cdm_row.update_time) AND "
            f"({incoming} IS NOT DISTINCT FROM {current} OR {allowed})"
        )
        if not all(re.fullmatch("[a-z][a-z0-9_]*", k) for k in columns):
            raise IngestError(ErrorKind.PUBLISH_CONTRACT, "supply_column")
        name = _ORDER_NAMES["web." + table]
        fills = [name]
        if table == "inpat_nondrug_order":
            fills.append("carried_datetime")
        # 同钟补空仅允许一列变化，目标其余列（含状态与两个时钟）必须逐列一致。
        options = [advancing]
        for field in fills:
            if field not in columns:
                continue
            same = " AND ".join(
                f"cdm_row.{k} IS NOT DISTINCT FROM EXCLUDED.{k}" for k in columns if k != field
            )
            valid = (
                f"btrim(EXCLUDED.{field}, {_SQL_PADDING}) <> ''"
                if field == name
                else f"EXCLUDED.{field} IS NOT NULL"
            )
            options.append(
                f"cdm_row.last_modified_datetime IS NOT NULL AND cdm_row.{field} IS NULL "
                f"AND {valid} AND {same}"
            )
        options_sql = " OR ".join(f"({part})" for part in options)
        return f"({_timeline_sql(incoming)}) AND ({options_sql})"
    return ""

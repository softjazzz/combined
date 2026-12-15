"""按本次材料执行质控。范围只覆盖新任务计算，历史读回使用已保存的判定版本。"""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Awaitable, Callable, Iterator, ParamSpec, TypeVar


# 仅区分未取得触发材料与已检查非目标材料。住院时间和无关病程不能代替检查/检验。
OBSERVED_TRIGGER_VERSION = "observed-trigger-v1"
_EXAMS = frozenset({"exam_master", "exam_item_report", "inpat_nondrug_order.exam_lab_order"})
_LABS = frozenset({"labtest_item_report"})
_EVENT_TRIGGERS = {
    "LX0609-06-01-01": _EXAMS, "LX0609-06-01-03": _EXAMS,
    "LX0609-06-04-01": _LABS, "LX0609-06-04-02": _LABS,
    "LX0609-05-01-03": frozenset({"inpat_drug_order"}),
    "LX0609-08-02-02": frozenset({"discharge_record"}),
}
# 事件时限与适用范围分开。新增“已看过非目标材料”不改变超时/缺失的判断依据。
_EVENT_SCOPED_RULES = frozenset(_EVENT_TRIGGERS).union({"LX0609-01-01-01", "LX0609-01-02-01"})
# 规则已经检查过本次医嘱或检验，且明确未命中目标。只读到就诊信息或空行不算。
_NAMED_TRIGGERS = {
    "inpat_drug_order": ("generic_name", "brand_name"),
    "inpat_nondrug_order": ("order_name",),
    "labtest_master": ("labtest_subject",),
    "labtest_item_report": ("item_name",),
}
_NAMED_TRIGGER_SOURCES = {
    **{key: frozenset({"inpat_drug_order"}) for key in (
        "LX0609-05-01-04", "LX0609-05-01-06",
    )},
    **{key: frozenset({"inpat_nondrug_order"}) for key in (
        "LX0609-10-02-01", "LX0609-10-02-02", "LX0609-10-03-01",
        "LX0609-02-01-04", "LX0609-02-01-05", "LX0609-09-01-01", "LX0609-09-01-02",
    )},
    **{key: frozenset({"labtest_master", "labtest_item_report"}) for key in (
        "LX0609-06-03-02", "LX0609-06-03-03", "LX0609-06-03-04",
    )},
}
TRIGGER_SOURCES = {**_EVENT_TRIGGERS, **_NAMED_TRIGGER_SOURCES}


def _identifiable_rows(key, rows) -> bool:
    fields = _NAMED_TRIGGERS[key]
    if not rows or not all(
        any(str(row.get(field) or "").strip() not in {"", "-", "未知", "无"} for field in fields)
        for row in rows
    ):
        return False
    if key in {"inpat_nondrug_order", "inpat_drug_order"}:
        from .luxian_0609.source_evidence_reader import _severity_order_state

        states = {_severity_order_state(row) for row in rows}
        return "effective" in states and "unresolved" not in states
    return True


def trigger_rows_identifiable(rule_id: str, materials, selected) -> bool:
    """只收窄已见材料的适用性。未命名的条目可能就是目标事件，不能放行。"""
    sources = _NAMED_TRIGGER_SOURCES.get(rule_id)
    if not sources:
        return True
    if materials is None:
        return False
    for item in selected:
        if item.source_key not in sources or not item.record_count:
            continue
        if not materials.has_source(item.source_key):
            return False
        rows = materials.rows(item.source_key)
        if len(rows) != item.record_count or not _identifiable_rows(item.source_key, rows):
            return False
    return True


def observed_nondrug_refs(snapshot, materials) -> tuple[str, ...]:
    """筛选后的抢救/病危/病重医嘱为空时，区分已读其他医嘱与根本未取到医嘱。"""
    if not material_review_active() or materials is None:
        return ()
    item = next((obs for obs in snapshot.observations if obs.source_key == "inpat_nondrug_order"), None)
    if (item is None or item.query_state.value != "available" or item.completeness.value != "complete"
            or not materials.has_source(item.source_key)):
        return ()
    orders = materials.rows(item.source_key)
    if len(orders) != item.record_count or not _identifiable_rows(item.source_key, orders):
        return ()
    return (item.snapshot_ref.removeprefix("sha256:"),)


_active = ContextVar("qc_material_review", default=False)


def material_review_active() -> bool:
    return _active.get()


def reviewing_material(rule_id: str) -> bool:
    """仅指已按事件单独处理适用性和证据的分支。家族通用入口使用 material_review_active。"""
    return _active.get() and rule_id in _EVENT_SCOPED_RULES


@contextmanager
def material_review() -> Iterator[None]:
    """隔离并发病例，退出和取消时均还原上层上下文。"""
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)


_P = ParamSpec("_P")
_R = TypeVar("_R")


def material_execution(fn: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
    """仅在 LX0609 的两条实际任务入口启用，内层批次继承外层选择。"""
    @wraps(fn)
    async def run(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        from .luxian_0609 import LUXIAN_0609_RULE_SET_KEY

        if material_review_active() or str(kwargs.get("rule_set_key") or "").strip() != LUXIAN_0609_RULE_SET_KEY:
            return await fn(*args, **kwargs)
        with material_review():
            return await fn(*args, **kwargs)

    return run

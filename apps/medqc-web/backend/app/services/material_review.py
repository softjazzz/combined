"""按本次材料执行质控。范围只覆盖新任务计算，历史读回使用已保存的判定版本。"""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Awaitable, Callable, Iterator, ParamSpec, TypeVar


_EVENT_SCOPED_RULES = frozenset({
    "LX0609-01-01-01", "LX0609-01-02-01", "LX0609-05-01-03", "LX0609-08-02-02",
    "LX0609-06-01-01", "LX0609-06-01-03", "LX0609-06-04-01", "LX0609-06-04-02",
})
# 仅区分未取得触发材料与已检查非目标材料。住院时间和无关病程不能代替检查/检验。
OBSERVED_TRIGGER_VERSION = "observed-trigger-v1"
_EXAMS = frozenset({"exam_master", "exam_item_report", "inpat_nondrug_order.exam_lab_order"})
_LABS = frozenset({"labtest_item_report"})
TRIGGER_SOURCES = {
    "LX0609-06-01-01": _EXAMS, "LX0609-06-01-03": _EXAMS,
    "LX0609-06-04-01": _LABS, "LX0609-06-04-02": _LABS,
    "LX0609-05-01-03": frozenset({"inpat_drug_order"}),
    "LX0609-08-02-02": frozenset({"discharge_record"}),
}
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

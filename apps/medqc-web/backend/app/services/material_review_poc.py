"""八规则离线实验入口。按执行上下文隔离，生产请求、历史读回与其他任务不启用。"""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator


_RULES = frozenset({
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
_active = ContextVar("qc_material_review_poc", default=False)


def reviewing_material(rule_id: str) -> bool:
    return _active.get() and rule_id in _RULES


@contextmanager
def offline_material_review() -> Iterator[None]:
    """只在合成实验调用端进入，退出或异常时恢复原有解释方式。"""
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)

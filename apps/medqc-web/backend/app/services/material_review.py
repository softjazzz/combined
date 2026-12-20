"""按本次材料执行质控。范围只覆盖新任务计算，历史读回使用已保存的判定版本。"""

from collections.abc import Mapping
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
# CT/MRI 其余三条规则复用同一套已观察非目标检查触发集合，不加入 _EVENT_SCOPED_RULES，
# 从而只放行基于非目标检查的 trigger_absent_complete，不改变缺失/缺陷的来源护栏。
_OBSERVED_EXAM_TRIGGERS = {
    "LX0609-06-01-02": _EXAMS,
    "LX0609-06-01-04": _EXAMS,
    "LX0609-06-01-05": _EXAMS,
}
# 事件时限与适用范围分开。新增“已看过非目标材料”不改变超时/缺失的判断依据。
_EVENT_SCOPED_RULES = frozenset(_EVENT_TRIGGERS).union({"LX0609-01-01-01", "LX0609-01-02-01"})
# 规则已经检查过本次医嘱或检验，且明确未命中目标。只读到就诊信息或空行不算。
_NAMED_TRIGGERS = {
    "inpat_drug_order": ("generic_name", "brand_name"),
    "inpat_nondrug_order": ("order_name",),
    "inpat_nondrug_order.exam_lab_order": ("order_name",),
    "exam_master": ("exam_name", "item_name", "exam_item_name", "exam_type", "modality", "performed_dept", "description"),
    "exam_item_report": ("item_name", "exam_name", "exam_item_name", "exam_type", "modality", "description", "impression", "record_content"),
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
TRIGGER_SOURCES = {**_EVENT_TRIGGERS, **_OBSERVED_EXAM_TRIGGERS, **_NAMED_TRIGGER_SOURCES}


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
    if rule_id in _OBSERVED_EXAM_TRIGGERS:
        sources = _OBSERVED_EXAM_TRIGGERS[rule_id]
        if materials is None:
            return False
        checked = False
        for item in selected:
            if item.source_key not in sources or not item.record_count:
                continue
            if not materials.has_source(item.source_key):
                return False
            rows = materials.rows(item.source_key)
            if len(rows) != item.record_count or not _identifiable_rows(item.source_key, rows):
                return False
            checked = True
        return checked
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


def submitted_sample_has_sources(*sources: str) -> bool:
    """仅核对已登记客户副本中实际提交的材料，不推断医院同步范围。"""
    from . import case_material_snapshot as material
    from .validation_material_source import (
        COPY_PATIENT_PREFIX, COPY_VISIT_PREFIX, _captured_validation_material,
    )

    state = material.current()
    if not material_review_active() or not state or "automatic_material" in state or not sources:
        return False
    identity = state.get("identity")
    if not (
        isinstance(identity, list) and len(identity) == 3
        and str(identity[1]).startswith(COPY_PATIENT_PREFIX)
        and str(identity[2]).startswith(COPY_VISIT_PREFIX)
        and str(state.get("binding")).startswith("pdf-material-v1:")
    ):
        return False
    # 复用现有来源、院区和就诊校验；缺表不能解释成已检索零行。
    if not _captured_validation_material(*identity):
        return False
    return all(
        state.get("columns", {}).get(key)
        and state.get("read_contract", {}).get("table_identity_columns", {}).get(key)
        and isinstance(state.get("tables", {}).get(key), (list, tuple))
        for key in sources
    )


_SAMPLE_SURGERY_SOURCES = (
    "surgery_record", "surgery_application", "anesthesia_record", "postsurg_firstcourse_record",
    "surgery_safecheck_record", "surgery_inventory_record", "surgery_risk_assessment",
    "presurg_summary", "presurg_discussion", "surgery_inform_consent",
)


def sample_course_candidates_read(materials, keys) -> bool:
    """只在提交副本内评价已读病程。缺来源、无正文、时间不明或截断都不能确认间隔。"""
    from . import case_material_snapshot as material
    from .luxian_0609.positive_evidence_admission import usable_documents
    from .luxian_0609.basic_timeliness_facts import parse_authoritative_datetime
    from .luxian_0609.evidence_material import EvidenceMaterialUnavailable

    if materials is None or not submitted_sample_has_sources(*keys):
        return False
    seen = False
    for key in keys:
        if not materials.has_source(key) or not materials.permits_absence(key):
            return False
        try:
            rows = materials.rows(key)
        except EvidenceMaterialUnavailable:
            return False
        if len(rows) != len(material.current()["tables"][key]) or usable_documents(rows)[1]:
            return False
        for row in rows:
            if (
                row.get("validation_material_state") in {"held", "version_review"}
                or not str(row.get("record_content") or "").strip()
                or not parse_authoritative_datetime(row.get("record_time") or row.get("record_datetime"))
            ):
                return False
            seen = True
    return seen


def pathology_sampling_candidates_read(materials, keys) -> bool:
    """LX0609-06-02-02 专用：严格核验全部合法取材候选文书已完整取得、可读、有效且有权威时间。

    仅在以下两类来源覆盖成立时返回 True：
    1. 已登记客户提交副本（pdf-material-v1）中具备全部目标来源；
    2. CDM 自动取材模式（cdm-auto-v1）下每个目标来源均具备真实已验证完整覆盖证明
       （coverage == "complete"、can_judge_clinical_absence is True、publication 已核验）。
    未证明覆盖的 CDM、空目标文书集合、截断/暂扣/作废/无正文/无时间文书一律返回 False。
    """
    from . import case_material_snapshot as material
    from .automatic_material_scope import bound_scope
    from .luxian_0609.basic_timeliness_facts import parse_authoritative_datetime
    from .luxian_0609.evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable
    from .luxian_0609.positive_evidence_admission import usable_documents

    if materials is None or not keys or not material_review_active():
        return False
    state = material.current()
    if not state:
        return False
    if "automatic_material" in state:
        for key in keys:
            scope = bound_scope(key, materials)
            if not isinstance(scope, Mapping):
                return False
            if (
                scope.get("coverage") != "complete"
                or scope.get("can_judge_clinical_absence") is not True
                or scope.get("status") not in {"available", "empty"}
                or scope.get("publication") in {None, "", "receipt_unverified", "metadata_unavailable"}
            ):
                return False
    elif not submitted_sample_has_sources(*keys):
        return False

    seen = False
    tables = state.get("tables") or {}
    val_docs = (state.get("validation_material") or {}).get("documents") or ()
    for key in keys:
        if not materials.has_source(key) or not materials.permits_absence(key):
            return False
        try:
            rows = materials.rows(key)
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return False
        table_rows = tables.get(key)
        if not isinstance(table_rows, (list, tuple)) or len(rows) != len(table_rows):
            return False
        if not rows and key == "surgery_record" and any(
            isinstance(doc, dict) and doc.get("target_table") == "surgery_record"
            for doc in val_docs
        ):
            return False
        if usable_documents(rows)[1]:
            return False
        for row in rows:
            body = str(
                row.get("record_content")
                or (row.get("surgery_process") if key == "surgery_record" else "")
                or ""
            ).strip()
            moment = parse_authoritative_datetime(
                (row.get("surgery_begin_time") if key == "surgery_record" else None)
                or row.get("record_time")
                or row.get("record_datetime")
            )
            if (
                row.get("validation_material_state") in {"held", "version_review"}
                or not body
                or not moment
            ):
                return False
            seen = True
    return seen


def sample_named_orders():
    """读取本次已核验副本的同次住院医嘱，不用空医嘱证明规则不适用。"""
    from . import case_material_snapshot as material

    key = "inpat_nondrug_order"
    if not submitted_sample_has_sources(key):
        return ()
    state = material.current()
    orders = material.frozen_rows(state["schema"], key, tuple(state["identity"]), 10001)
    return orders if _identifiable_rows(key, orders) else ()


def sample_has_only_non_surgery_orders() -> bool:
    """非手术医嘱须可逐条识别，且副本的手术相关材料均无相反线索。"""
    from . import case_material_snapshot as material
    from .luxian_0609.evidence_snapshot_provider import KNOWN_NON_SURGERY_ORDER_TYPES
    from .luxian_0609.surgery_procedure_catalog import is_non_surgical_procedure_order

    if not submitted_sample_has_sources(*_SAMPLE_SURGERY_SOURCES):
        return False
    state = material.current()
    if state["tables"].get("mr_surgery") or any(state["tables"][name] for name in _SAMPLE_SURGERY_SOURCES) or any(
        doc.get("target_table") in _SAMPLE_SURGERY_SOURCES
        for doc in state["validation_material"]["documents"]
    ):
        return False
    orders = sample_named_orders()
    non_surgical = KNOWN_NON_SURGERY_ORDER_TYPES - {"麻醉"}
    return bool(orders) and all(
        (kind := str(order.get("order_type") or "").strip()) in non_surgical
        or (kind == "手术" and is_non_surgical_procedure_order(order))
        for order in orders
    )


def sample_without_pathology_trigger() -> bool:
    """仅在登记副本中，核对两份空病理来源和本次有效非输血医嘱。文书线索仅阻止快路径排除，不认定已做检查。"""
    from .luxian_0609.pathology_trigger_absence import sample_without_pathology_trigger_fast_path

    return sample_without_pathology_trigger_fast_path()

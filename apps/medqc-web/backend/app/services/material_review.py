"""按本次材料执行质控。范围只覆盖新任务计算，历史读回使用已保存的判定版本。"""

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any, Awaitable, Callable, Iterator, ParamSpec, TypeVar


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


_VERIFIED_CDM_PUBLICATION_STATES = frozenset({"verified", "receipt_verified"})
_VERIFIED_CDM_METADATA_STATES = frozenset({"metadata_available"})
_VERIFIED_CDM_COVERAGE_STATES = frozenset({"complete", "registered_materials_complete"})
_UNHEALTHY_ROW_MATERIAL_STATES = frozenset({"held", "version_review", "conflict", "invalid"})


def _cdm_publication_entry_verified(entry: object) -> bool:
    if not isinstance(entry, Mapping):
        return False
    status = entry.get("status")
    if not isinstance(status, str) or status not in _VERIFIED_CDM_PUBLICATION_STATES:
        return False
    coverage = entry.get("coverage")
    if coverage is not None and coverage != "complete":
        return False
    return True


def cdm_source_coverage_verified(materials, *sources: str) -> bool:
    """严格正向核验 CDM 自动取材下的真实表级覆盖证明（绝不把 CDM 冒充人工提交材料）。

    仅在每个目标来源均满足以下全部条件时返回 True：
    - coverage 属于 {"complete", "registered_materials_complete"}；
    - can_judge_clinical_absence is True；
    - publication 属于 {"verified", "receipt_verified"}；
    - status 与实际行数一致且通过来源健康白名单；
    - 若上下文存在 automatic_material，其全局 publication 状态与逐源/逐行回执无矛盾；
    - materials.has_source(key) 与 materials.permits_absence(key) 均为 True。
    """
    from . import case_material_snapshot as material
    from .automatic_material_scope import bound_scope, source_scope_can_judge_absence_defect

    if materials is None or not sources:
        return False

    state = material.current()
    is_auto_state = isinstance(state, Mapping) and "automatic_material" in state
    tables = (state.get("tables") or {}) if isinstance(state, Mapping) else {}
    auto_sources: Mapping[str, Any] | None = None
    global_pub_rows: Mapping[str, Any] = {}
    if is_auto_state:
        automatic = state.get("automatic_material")
        if not isinstance(automatic, Mapping):
            return False
        global_pub = automatic.get("publication")
        if global_pub is not None:
            if not isinstance(global_pub, Mapping):
                return False
            global_status = global_pub.get("status")
            pub_rows = global_pub.get("rows")
            if (
                not isinstance(global_status, str)
                or global_status not in _VERIFIED_CDM_METADATA_STATES
                or not isinstance(pub_rows, Mapping)
            ):
                return False
            global_pub_rows = pub_rows
        raw_auto_sources = automatic.get("sources")
        if not isinstance(raw_auto_sources, Mapping):
            return False
        auto_sources = raw_auto_sources

    for key in sources:
        base_key = key.split(".")[0]
        if not materials.has_source(key) or not materials.permits_absence(key):
            return False
        scope = bound_scope(key, materials)
        if not isinstance(scope, Mapping):
            return False
        if auto_sources is not None:
            state_scope = auto_sources.get(key, auto_sources.get(base_key))
            if not isinstance(state_scope, Mapping):
                return False
            for field in ("coverage", "can_judge_clinical_absence", "status", "publication"):
                if scope.get(field) != state_scope.get(field):
                    return False
        pub_val = scope.get("publication")
        cov_val = scope.get("coverage")
        if (
            not source_scope_can_judge_absence_defect(scope)
            or not isinstance(cov_val, str)
            or cov_val.strip().lower() not in _VERIFIED_CDM_COVERAGE_STATES
            or scope.get("can_judge_clinical_absence") is not True
            or not isinstance(pub_val, str)
            or pub_val.strip().lower() not in _VERIFIED_CDM_PUBLICATION_STATES
        ):
            return False
        meta_status = scope.get("publication_metadata_status")
        if meta_status is not None and (
            not isinstance(meta_status, str)
            or meta_status not in _VERIFIED_CDM_METADATA_STATES
        ):
            return False
        if is_auto_state and base_key in tables:
            table_rows = tables.get(base_key)
            if not isinstance(table_rows, (list, tuple)):
                return False
            expected_statuses = {"available", "rows_present"} if table_rows else {"empty", "zero_rows"}
            if str(scope.get("status") or "").strip().lower() not in expected_statuses:
                return False
            scope_ev = scope.get("publication_evidence")
            if scope_ev is not None:
                if (
                    isinstance(scope_ev, (str, bytes))
                    or not isinstance(scope_ev, (list, tuple))
                    or (table_rows and len(scope_ev) != len(table_rows))
                    or not all(_cdm_publication_entry_verified(entry) for entry in scope_ev)
                ):
                    return False
        global_entries = global_pub_rows.get(key, global_pub_rows.get(base_key))
        if global_entries is not None:
            if (
                isinstance(global_entries, (str, bytes))
                or not isinstance(global_entries, (list, tuple))
                or not all(_cdm_publication_entry_verified(entry) for entry in global_entries)
            ):
                return False
    return True


def source_coverage_proven(materials, *sources: str) -> bool:
    """分层接口 ①：真实表级覆盖证明消费（支持 PDF 登记提交样本 OR CDM 合法已验证覆盖）。

    严禁把 CDM 自动取材冒充人工提交材料，严禁未验证空表通过。
    """
    from . import case_material_snapshot as material
    from .automatic_material_scope import bound_scope, source_scope_can_judge_absence_defect

    if materials is None or not sources:
        return False

    if not material_review_active():
        for key in sources:
            if not materials.has_source(key) or not materials.permits_absence(key):
                return False
            scope = bound_scope(key, materials)
            if scope is not None and not source_scope_can_judge_absence_defect(scope):
                return False
        return True

    state = material.current()
    if isinstance(state, Mapping) and "automatic_material" not in state:
        if not submitted_sample_has_sources(*sources):
            return False
        val_mat = state.get("validation_material") or {}
        excluded = val_mat.get("excluded_document_ids") or {}
        if isinstance(excluded, Mapping) and any(excluded.get(key) for key in sources):
            return False
        return all(materials.has_source(key) and materials.permits_absence(key) for key in sources)

    return cdm_source_coverage_verified(materials, *sources)


def single_document_deficiency_evaluable(
    row: Mapping[str, Any] | None,
    *,
    source_key: str = "",
    materials=None,
    body_fields: Sequence[str] = ("record_content", "content"),
    require_document_id: bool = True,
) -> bool:
    """分层接口 ②：单份文书内部缺项判定前提。

    文书本身存在、具备合法业务身份、未作废/未冻结/未截断且正文含实质临床内容（非空模板/纯签名）时
    返回 True，允许对该单份文书内部缺项直接判定 non_compliant，而不被整表缺失保护误降级。
    """
    from .automatic_material_scope import bound_scope, source_scope_query_healthy
    from .luxian_0609.extended_document.shared import has_substantive_course_body_068
    from .luxian_0609.positive_evidence_admission import (
        business_identity_pairs,
        document_content_integrity_issue,
        document_validity_issue,
        has_substantive_clinical_content,
    )

    if not isinstance(row, Mapping):
        return False
    if require_document_id:
        has_id = bool(str(row.get("document_id") or "").strip())
        if not has_id and source_key:
            has_id = bool(business_identity_pairs(source_key, row))
        if not has_id:
            return False
    if row.get("validation_material_state") in _UNHEALTHY_ROW_MATERIAL_STATES:
        return False
    if document_validity_issue(row):
        return False
    texts = tuple(row.get(field) for field in body_fields if row.get(field) is not None)
    if document_content_integrity_issue(row, texts=texts, uses_full_body=True):
        return False
    if not any(has_substantive_clinical_content(text) for text in texts):
        return False
    if (
        "record_content" in body_fields
        and str(row.get("record_content") or "").strip()
        and not has_substantive_course_body_068(row)
        and not any(
            has_substantive_clinical_content(row.get(field))
            for field in body_fields
            if field != "record_content"
        )
    ):
        return False
    if source_key and materials is not None:
        scope = bound_scope(source_key, materials)
        if scope is not None and not source_scope_query_healthy(scope):
            return False
    return True


def document_deficiency_evaluable_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    source_key: str = "",
    materials=None,
    body_fields: Sequence[str] = ("record_content", "content"),
    require_document_id: bool = True,
) -> tuple[Mapping[str, Any], ...]:
    """筛选满足单份文书内部缺项判定前提的完整有效文书行。"""
    return tuple(
        row
        for row in rows
        if single_document_deficiency_evaluable(
            row,
            source_key=source_key,
            materials=materials,
            body_fields=body_fields,
            require_document_id=require_document_id,
        )
    )


# H01 业务口径：按具体质控点划分四类材料充分性原型，严禁一刀切要求整表覆盖，亦严禁批量设 coverage=True。
H01_SINGLE_DOCUMENT_CONTENT_RULES: dict[str, tuple[str, tuple[str, ...]]] = {
    "LX0609-01-01-02": ("admission_record", ("chief_complaint", "record_content")),
    "LX0609-01-02-02": ("first_course_record", ("differential_diagnosis", "diagnosis_discussion", "record_content")),
    "LX0609-04-01-04": ("presurg_summary", ("record_content", "content")),
    "LX0609-04-01-05": ("presurg_discussion", ("record_content", "content", "host_summary", "discuss_staff")),
    "LX0609-04-02-08": ("death_record", ("record_content", "death_reason", "treatment_course")),
    "LX0609-08-01-02": ("discharge_record", ("discharge_order", "discharge_medications", "record_content")),
    "LX0609-08-01-04": ("discharge_record", ("discharge_order", "treatment_course", "record_content")),
    "LX0609-08-01-05": ("discharge_record", ("treatment_course", "record_content")),
    "LX0609-09-01-02": ("rescue_record", ("record_content",)),
}
H01_MULTI_DOCUMENT_ANY_OF_RULES = frozenset({
    "LX0609-03-01-04",
    "LX0609-03-01-05",
    "LX0609-06-02-02",
    "LX0609-06-02-03",
    "LX0609-06-03-05",
    "LX0609-06-03-06",
    "LX0609-06-04-01",
    "LX0609-06-04-02",
    "LX0609-10-02-01",
    "LX0609-10-02-02",
})
H01_FULL_EVENT_SET_RULES = frozenset({
    "LX0609-03-01-01",
    "LX0609-04-01-01",
    "LX0609-04-02-01",
    "LX0609-04-04-03",
    "LX0609-04-05-03",
    "LX0609-05-02-01",
    "LX0609-06-01-01",
    "LX0609-06-01-02",
    "LX0609-06-01-03",
    "LX0609-06-01-04",
    "LX0609-06-01-05",
    "LX0609-06-02-01",
    "LX0609-06-03-02",
    "LX0609-06-03-03",
    "LX0609-06-03-04",
    "LX0609-10-01-01",
})
H01_FULL_TIME_WINDOW_RULES = frozenset({
    "LX0609-02-01-01",
    "LX0609-02-01-02",
    "LX0609-02-01-03",
    "LX0609-02-01-04",
    "LX0609-02-01-05",
    "LX0609-05-01-03",
    "LX0609-05-01-04",
    "LX0609-05-01-06",
    "LX0609-08-02-01",
    "LX0609-08-02-02",
})


def rule_material_sufficiency_archetype(rule_id: str) -> str:
    """返回规则所属 H01 材料充分性原型（四分类）。"""
    if rule_id in H01_SINGLE_DOCUMENT_CONTENT_RULES:
        return "single_document_content"
    if rule_id in H01_MULTI_DOCUMENT_ANY_OF_RULES:
        return "multi_document_any_of"
    if rule_id in H01_FULL_EVENT_SET_RULES:
        return "full_event_set"
    if rule_id in H01_FULL_TIME_WINDOW_RULES:
        return "full_time_window"
    return "other"


def single_document_content_defect_evaluable(
    rule_id: str,
    materials,
    *,
    source_key: str | None = None,
    rows: Sequence[Mapping[str, Any]] | None = None,
) -> bool:
    """H01-1 单份文书内容型规则充分性判定：

    已取得身份可靠、正式有效、内容完整、未截断的目标文书时，允许直接进入内容缺失判违规，
    无需额外要求无关病程表提供整表覆盖证明；绝不伪造 coverage=True。
    """
    from .luxian_0609.evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable

    spec = H01_SINGLE_DOCUMENT_CONTENT_RULES.get(rule_id)
    if spec is None or materials is None:
        return False
    expected_key, body_fields = spec
    key = source_key or expected_key
    if key != expected_key:
        return False
    if rows is None:
        if not materials.has_source(key):
            return False
        try:
            rows = materials.rows(key)
        except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
            return False
    if not rows:
        return False
    valid = document_deficiency_evaluable_rows(
        rows,
        source_key=key,
        materials=materials,
        body_fields=body_fields,
        require_document_id=True,
    )
    return bool(valid) and len(valid) == len(rows)


def window_course_records_minimally_sufficient(
    materials,
    source_keys: Sequence[str] = ("daily_course_record", "senior_course_record"),
    *,
    window_rows: Sequence[Mapping[str, Any]] | None = None,
    min_complete_rows: int = 1,
    allow_submit_time_fallback: bool = False,
) -> bool:
    """分层接口 ③：窗口内病程充分性判定（带严格覆盖充分性保护）。

    严禁在来源覆盖未证明（unproven / empty_unconfirmed / metadata_unavailable /
    can_judge_clinical_absence != True）时仅凭窗口内采集到 1 份完整病程就推定“整个时间窗
    没有任何相关评价/记录”并放行 non_compliant！
    仅在满足以下全部条件时返回 True：
    1. 全部必要来源的覆盖已证明（source_coverage_proven）或为已登记完整提交样本
       （sample_course_candidates_read），且无 empty_unconfirmed/缺表/读取失败/截断/版本冲突；
    2. 目标窗口内实际存在 >= min_complete_rows 份完整合法、含实质临床内容的病程记录。
    窗内 0 份病程或来源覆盖未证明一律返回 False。
    """
    from .automatic_material_scope import (
        bound_scope,
        source_scope_can_judge_absence_defect,
    )
    from .luxian_0609.basic_timeliness_facts import parse_authoritative_datetime
    from .luxian_0609.evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable
    from .luxian_0609.extended_document.shared import has_substantive_course_body_068
    from .luxian_0609.positive_evidence_admission import (
        document_content_integrity_issue,
        document_validity_issue,
        has_substantive_clinical_content,
    )

    if materials is None or not source_keys or min_complete_rows < 1:
        return False
    if not (
        source_coverage_proven(materials, *source_keys)
        or sample_course_candidates_read(materials, source_keys)
    ):
        return False

    collected_rows: list[Mapping[str, Any]] = []
    for key in source_keys:
        scope = bound_scope(key, materials)
        if scope is not None and not source_scope_can_judge_absence_defect(scope):
            return False
        if not materials.has_source(key) or not materials.permits_absence(key):
            return False
        try:
            rows = materials.rows(key)
        except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
            return False
        if window_rows is None:
            collected_rows.extend(rows)

    candidate_rows = window_rows if window_rows is not None else collected_rows
    time_fields = (
        ("record_time", "record_datetime", "submit_time", "submit_datetime")
        if allow_submit_time_fallback
        else ("record_time", "record_datetime")
    )
    complete_count = 0
    for row in candidate_rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("validation_material_state") in _UNHEALTHY_ROW_MATERIAL_STATES:
            continue
        if document_validity_issue(row):
            continue
        body = row.get("record_content") or row.get("content")
        if document_content_integrity_issue(row, texts=(body,), uses_full_body=True):
            continue
        if not has_substantive_clinical_content(body) or not has_substantive_course_body_068(row):
            continue
        if window_rows is None and not any(
            parse_authoritative_datetime(row.get(field)) is not None for field in time_fields
        ):
            continue
        complete_count += 1
        if complete_count >= min_complete_rows:
            return True
    return False


def positive_evidence_sufficient(
    materials,
    source_keys: Sequence[str],
    *,
    rows: Sequence[Mapping[str, Any]] = (),
    require_substantive_body: bool = False,
) -> bool:
    """分层接口 ④a：正向证据直通前提核验（已有合法非截断正向证据且读取来源健康）。"""
    from .automatic_material_scope import bound_scope, source_scope_query_healthy
    from .luxian_0609.positive_evidence_admission import (
        document_content_integrity_issue,
        document_validity_issue,
        has_substantive_clinical_content,
    )

    if materials is None or not source_keys:
        return False
    for key in source_keys:
        scope = bound_scope(key, materials)
        if scope is not None and not source_scope_query_healthy(scope):
            return False
    if not rows:
        return True
    valid_found = False
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("validation_material_state") in _UNHEALTHY_ROW_MATERIAL_STATES:
            continue
        if document_validity_issue(row):
            continue
        body = row.get("record_content") or row.get("content")
        if document_content_integrity_issue(row, texts=(body,), uses_full_body=True):
            continue
        if require_substantive_body and not has_substantive_clinical_content(body):
            continue
        valid_found = True
    return valid_found


def narrative_exclusion_evidence_available(
    materials,
    *,
    narrative_sources: Sequence[str] = (
        "discharge_record",
        "daily_course_record",
        "senior_course_record",
        "first_course_record",
    ),
    event_sources: Sequence[str] = (),
    require_discharge_record: bool = False,
) -> bool:
    """分层接口 ④b：出院/病程正文驱动的非事件 LLM 排除前提核验（严禁空表直接判 NA）。

    仅在至少具备 1 份完整、合法、未截断且含实质临床正文的出院或病程文书
    （require_discharge_record=True 时必须具备有效出院记录），且显式传入的 event_sources
    均已完成健康/合法空表查询（非 table_missing/failed/truncated）时返回 True。
    """
    from .automatic_material_scope import (
        bound_scope,
        source_scope_query_healthy,
        source_scope_query_readable_or_unconfirmed_empty,
    )
    from .luxian_0609.evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable

    if materials is None or not narrative_sources:
        return False
    for key in event_sources:
        scope = bound_scope(key, materials)
        if scope is not None and not source_scope_query_readable_or_unconfirmed_empty(scope):
            return False

    has_discharge_narrative = False
    has_any_narrative = False
    for key in narrative_sources:
        if not materials.has_source(key):
            continue
        scope = bound_scope(key, materials)
        if scope is not None and not source_scope_query_healthy(scope):
            continue
        try:
            rows = materials.rows(key)
        except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable):
            continue
        body_fields = (
            ("record_content", "treatment_course", "discharge_condition", "admission_condition")
            if key == "discharge_record"
            else ("record_content", "content", "case_characteristic")
        )
        valid_rows = document_deficiency_evaluable_rows(
            rows,
            source_key=key,
            materials=materials,
            body_fields=body_fields,
            require_document_id=False,
        )
        if valid_rows:
            has_any_narrative = True
            if key == "discharge_record":
                has_discharge_narrative = True
    if require_discharge_record:
        return has_discharge_narrative
    return has_any_narrative


def course_candidates_sufficient(
    materials,
    keys: Sequence[str],
    *,
    allow_submit_time_fallback: bool = False,
    allow_empty_when_proven: bool = False,
) -> bool:
    """统一核验 PDF 登记提交样本 OR CDM 合法已验证覆盖下的病程/手术候选是否完整可读、有效且有时间。"""
    from . import case_material_snapshot as material
    from .luxian_0609.basic_timeliness_facts import parse_authoritative_datetime
    from .luxian_0609.evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable
    from .luxian_0609.positive_evidence_admission import usable_documents

    if materials is None or not keys:
        return False
    if not source_coverage_proven(materials, *keys):
        return False
    state = material.current()
    tables = (state.get("tables") or {}) if isinstance(state, Mapping) else {}
    time_fields = (
        ("record_time", "record_datetime", "submit_time", "submit_datetime")
        if allow_submit_time_fallback
        else ("record_time", "record_datetime")
    )
    seen = False
    for key in keys:
        try:
            rows = materials.rows(key)
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return False
        base_key = key.split(".")[0]
        if base_key in tables:
            table_rows = tables.get(base_key)
            if not isinstance(table_rows, (list, tuple)) or len(rows) != len(table_rows):
                return False
        if usable_documents(rows)[1]:
            return False
        row_time_fields = ("surgery_begin_time", *time_fields) if key == "surgery_record" else time_fields
        for row in rows:
            body = str(
                row.get("record_content")
                or (row.get("surgery_process") if key == "surgery_record" else "")
                or ""
            ).strip()
            if (
                row.get("validation_material_state") in _UNHEALTHY_ROW_MATERIAL_STATES
                or not body
                or not any(parse_authoritative_datetime(row.get(f)) is not None for f in row_time_fields)
            ):
                return False
            seen = True
    return True if allow_empty_when_proven else seen


def pathology_sampling_candidates_read(materials, keys) -> bool:
    """LX0609-06-02-02 专用：严格核验全部合法取材候选文书已完整取得、可读、有效且有权威时间。

    仅在以下两类来源覆盖成立时返回 True：
    1. 已登记客户提交副本（pdf-material-v1）中具备全部目标来源；
    2. CDM 自动取材模式（cdm-auto-v1）下采用严格正向认可发布证明集合：
       - 全局 automatic_material.publication.status == "metadata_available" 且 rows 为合法映射；
       - 每个目标来源均具备 coverage == "complete"、can_judge_clinical_absence is True、
         publication 属于正向已核验集合（verified / receipt_verified）、
         status 与实际行数一致（有行须为 available，空表须为 empty），
         且来源级与全局发布元数据及逐行回执证据无矛盾。
    任何 failed / unknown / receipt_unverified / metadata_unavailable / 缺失 / 空值 /
    异常类型 / 未知未来枚举 / 覆盖与发布矛盾一律返回 False。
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

    is_automatic = "automatic_material" in state
    tables = state.get("tables") or {}
    if is_automatic:
        automatic = state.get("automatic_material")
        if not isinstance(automatic, Mapping):
            return False
        global_pub = automatic.get("publication")
        if not isinstance(global_pub, Mapping):
            return False
        global_status = global_pub.get("status")
        global_pub_rows = global_pub.get("rows")
        if (
            not isinstance(global_status, str)
            or global_status not in _VERIFIED_CDM_METADATA_STATES
            or not isinstance(global_pub_rows, Mapping)
        ):
            return False
        auto_sources = automatic.get("sources")
        if not isinstance(auto_sources, Mapping):
            return False
        for key in keys:
            scope = bound_scope(key, materials)
            state_scope = auto_sources.get(key)
            if not isinstance(scope, Mapping) or not isinstance(state_scope, Mapping):
                return False
            for field in ("coverage", "can_judge_clinical_absence", "status", "publication"):
                if scope.get(field) != state_scope.get(field):
                    return False
            pub_val = scope.get("publication")
            if (
                scope.get("coverage") != "complete"
                or scope.get("can_judge_clinical_absence") is not True
                or not isinstance(pub_val, str)
                or pub_val not in _VERIFIED_CDM_PUBLICATION_STATES
            ):
                return False
            meta_status = scope.get("publication_metadata_status")
            if meta_status is not None and (
                not isinstance(meta_status, str)
                or meta_status not in _VERIFIED_CDM_METADATA_STATES
            ):
                return False
            table_rows = tables.get(key)
            if not isinstance(table_rows, (list, tuple)):
                return False
            expected_status = "available" if table_rows else "empty"
            if scope.get("status") != expected_status:
                return False
            # 核对来源级与全局行级发布证据无失败/未知/矛盾条目。
            scope_ev = scope.get("publication_evidence")
            if scope_ev is not None:
                if (
                    isinstance(scope_ev, (str, bytes))
                    or not isinstance(scope_ev, (list, tuple))
                    or (table_rows and len(scope_ev) != len(table_rows))
                    or not all(_cdm_publication_entry_verified(entry) for entry in scope_ev)
                ):
                    return False
            global_entries = global_pub_rows.get(key)
            if global_entries is not None:
                if (
                    isinstance(global_entries, (str, bytes))
                    or not isinstance(global_entries, (list, tuple))
                    or not all(_cdm_publication_entry_verified(entry) for entry in global_entries)
                ):
                    return False
    elif not submitted_sample_has_sources(*keys):
        return False

    seen = False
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


def predischarge_approval_candidates_read(materials) -> tuple[bool, str]:
    """LX0609-08-02-02（068）专用：核验出院前日常病程与上级查房来源是否具备可证明的完整覆盖。

    仅在以下两类来源覆盖成立且无去重排除/截断/无正文/无时间缺陷时返回 ``(True, "")``：
    1. 已登记客户提交副本（``pdf-material-v1``）中完整具备 ``daily_course_record`` 与
       ``senior_course_record``，且 ``validation_material.excluded_document_ids`` 对两表均为空
       （避免将去重/版本审核剔除文书误当作医生漏写）；
    2. CDM 自动取材模式（``cdm-auto-v1``）下同时满足严格正向发布证明：
       全局 ``publication.status == "metadata_available"``，且两表均具备
       ``coverage == "complete"``、``can_judge_clinical_absence is True``、
       ``publication`` 属正向核验集合且逐行发布回执无异常。

    任何来源未证完整、存在被排除病程、截断或缺失权威时间，均返回 ``(False, reason_code)``，
    绝不伪造覆盖完整标记。
    """
    from . import case_material_snapshot as material
    from .automatic_material_scope import bound_scope, source_scope_can_judge_absence_defect
    from .luxian_0609.evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable
    from .luxian_0609.extended_document.shared import (
        has_substantive_course_body_068,
        resolve_predischarge_course_business_time_068,
    )
    from .luxian_0609.positive_evidence_admission import usable_documents

    keys = ("daily_course_record", "senior_course_record")
    if materials is None or not material_review_active():
        return False, "positive_assertion_not_explicit"
    state = material.current()
    if not state:
        return False, "positive_assertion_not_explicit"

    is_automatic = "automatic_material" in state
    tables = state.get("tables") or {}
    if is_automatic:
        automatic = state.get("automatic_material")
        if not isinstance(automatic, Mapping):
            return False, "source_readiness_unproven"
        global_pub = automatic.get("publication")
        if not isinstance(global_pub, Mapping):
            return False, "source_readiness_unproven"
        global_status = global_pub.get("status")
        global_pub_rows = global_pub.get("rows")
        if (
            not isinstance(global_status, str)
            or global_status not in _VERIFIED_CDM_METADATA_STATES
            or not isinstance(global_pub_rows, Mapping)
        ):
            return False, "source_readiness_unproven"
        auto_sources = automatic.get("sources")
        if not isinstance(auto_sources, Mapping):
            return False, "source_readiness_unproven"
        for key in keys:
            scope = bound_scope(key, materials)
            state_scope = auto_sources.get(key)
            if not isinstance(scope, Mapping) or not isinstance(state_scope, Mapping):
                return False, "source_readiness_unproven"
            for field in ("coverage", "can_judge_clinical_absence", "status", "publication"):
                if scope.get(field) != state_scope.get(field):
                    return False, "source_readiness_unproven"
            pub_val = scope.get("publication")
            if (
                not source_scope_can_judge_absence_defect(scope)
                or scope.get("coverage") != "complete"
                or scope.get("can_judge_clinical_absence") is not True
                or not isinstance(pub_val, str)
                or pub_val not in _VERIFIED_CDM_PUBLICATION_STATES
            ):
                return False, "source_readiness_unproven"
            meta_status = scope.get("publication_metadata_status")
            if meta_status is not None and (
                not isinstance(meta_status, str)
                or meta_status not in _VERIFIED_CDM_METADATA_STATES
            ):
                return False, "source_readiness_unproven"
            table_rows = tables.get(key)
            if not isinstance(table_rows, (list, tuple)):
                return False, "source_readiness_unproven"
            expected_status = "available" if table_rows else "empty"
            if scope.get("status") != expected_status:
                return False, "source_readiness_unproven"
            scope_ev = scope.get("publication_evidence")
            if scope_ev is not None:
                if (
                    isinstance(scope_ev, (str, bytes))
                    or not isinstance(scope_ev, (list, tuple))
                    or (table_rows and len(scope_ev) != len(table_rows))
                    or not all(_cdm_publication_entry_verified(entry) for entry in scope_ev)
                ):
                    return False, "source_readiness_unproven"
            global_entries = global_pub_rows.get(key)
            if global_entries is not None:
                if (
                    isinstance(global_entries, (str, bytes))
                    or not isinstance(global_entries, (list, tuple))
                    or not all(_cdm_publication_entry_verified(entry) for entry in global_entries)
                ):
                    return False, "source_readiness_unproven"
    else:
        if not submitted_sample_has_sources(*keys):
            return False, "positive_assertion_not_explicit"
        # 若冻结/去重环节曾剔除任一日常或上级病程文书，不能推定缺失即医生漏写。
        val_mat = state.get("validation_material") or {}
        excluded = val_mat.get("excluded_document_ids") or {}
        if isinstance(excluded, Mapping) and any(excluded.get(key) for key in keys):
            return False, "source_readiness_unproven"

    seen = False
    for key in keys:
        if not materials.has_source(key) or not materials.permits_absence(key):
            return False, "source_readiness_unproven"
        try:
            rows = materials.rows(key)
        except EvidenceMaterialTruncated:
            return False, "source_truncated"
        except EvidenceMaterialUnavailable:
            return False, "source_readiness_unproven"
        table_rows = tables.get(key)
        if not isinstance(table_rows, (list, tuple)) or len(rows) != len(table_rows):
            return False, "source_readiness_unproven"
        if usable_documents(rows)[1]:
            return False, "source_readiness_unproven"
        for row in rows:
            body = str(row.get("record_content") or "").strip()
            moment = resolve_predischarge_course_business_time_068(key, row)
            if (
                row.get("validation_material_state") in {"held", "version_review"}
                or not body
                or not has_substantive_course_body_068(row)
                or not moment
            ):
                return False, "source_readiness_unproven"
            seen = True
    if not seen:
        return False, "source_empty"
    return True, ""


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

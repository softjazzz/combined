"""LX0609 规则族执行器注册表。

注册表只负责 ``executor_key`` 到执行器的解析和依赖声明，不读取数据库，
也不包含任何临床规则分支。
"""

from __future__ import annotations

from dataclasses import dataclass
import inspect
import math
import re
from typing import Any, Callable, Iterable, Protocol, TYPE_CHECKING

from .evidence_material import Luxian0609EvidenceMaterialStore
from .execution_time_budget import CONSULTATION_FAMILY_WATCHDOG_SECONDS
from .execution_contract import (
    FamilyExecutionEnvelope,
    build_family_usage_attribution,
)

if TYPE_CHECKING:
    from .engine import FamilyExecutionContext
    from .evidence_snapshot import Luxian0609EvidenceSnapshot


_EXECUTOR_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


class Luxian0609FamilyExecutor(Protocol):
    async def evaluate(
        self,
        context: FamilyExecutionContext,
    ) -> FamilyExecutionEnvelope:
        """执行一个规则族；临床结果契约由后续 exactly-once 层校验。"""


@dataclass(frozen=True)
class ExecutorRegistration:
    executor_key: str
    executor: Luxian0609FamilyExecutor
    depends_on: tuple[str, ...] = ()
    deadline_seconds: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.executor_key, str) or not _EXECUTOR_KEY_PATTERN.fullmatch(
            self.executor_key
        ):
            raise ValueError("invalid executor_key")
        if not callable(getattr(self.executor, "evaluate", None)):
            raise TypeError("executor must provide evaluate")
        if (
            not isinstance(self.depends_on, tuple)
            or len(self.depends_on) != len(set(self.depends_on))
            or any(
                not isinstance(item, str)
                or not _EXECUTOR_KEY_PATTERN.fullmatch(item)
                or item == self.executor_key
                for item in self.depends_on
            )
        ):
            raise ValueError("invalid executor dependency")
        if self.deadline_seconds is not None and (
            isinstance(self.deadline_seconds, bool)
            or not isinstance(self.deadline_seconds, (int, float))
            or not math.isfinite(self.deadline_seconds)
            or self.deadline_seconds <= 0
        ):
            raise ValueError("deadline_seconds must be positive")


class Luxian0609ExecutorRegistry:
    """进程内不可猜测的执行器注册表；重复和未知 key 均 fail-closed。"""

    def __init__(
        self,
        registrations: Iterable[ExecutorRegistration] = (),
    ) -> None:
        self._registrations: dict[str, ExecutorRegistration] = {}
        for registration in registrations:
            self.register(registration)

    def register(self, registration: ExecutorRegistration) -> None:
        if not isinstance(registration, ExecutorRegistration):
            raise TypeError("registration must be ExecutorRegistration")
        if registration.executor_key in self._registrations:
            raise ValueError("duplicate executor_key")
        self._registrations[registration.executor_key] = registration

    def resolve(self, executor_key: str) -> ExecutorRegistration:
        normalized = str(executor_key or "").strip()
        try:
            return self._registrations[normalized]
        except KeyError:
            raise KeyError("unregistered executor_key") from None

    @property
    def executor_keys(self) -> tuple[str, ...]:
        return tuple(self._registrations)


# 冻结现有正式链调用顺序。规则目录顺序与模型调用顺序不同，迁移期不可互换。
LEGACY_NATIVE_EXECUTION_ORDER = (
    "surgery_presence",
    "basic_timeliness",
    "exam_lab",
    "consultation_quality",
    "transfusion",
    "tumor_pathology",
    "course_quality",
    "surgery_gate",
    "surgery_document",
    "surgery_mdt",
    "extended_document",
)

# 第一批可由现有 bounded snapshot 投影完整承载的请求内材料来源。
LEGACY_EXECUTOR_MATERIAL_SOURCE_KEYS = {
    "surgery_presence": (
        "inpat_nondrug_order",
        "surgery_application",
    ),
    "consultation_quality": (
        "consultation_record",
        "daily_course_record",
        "senior_course_record",
        "inpat_drug_order",
        "exam_item_report",
        "labtest_item_report",
        "surgery_record",
    ),
    "course_quality": (
        "daily_course_record",
        "senior_course_record",
    ),
    "surgery_gate": ("surgery_record",),
    "surgery_mdt": (
        "presurg_discussion",
        "consultation_record",
    ),
    "transfusion": (
        "bloodtrans_record",
    ),
    "extended_document": (
        "inpat_registration",
        "death_record",
        "death_discussion",
        "discharge_record",
        "daily_course_record",
        "senior_course_record",
        "postsurg_firstcourse_record",
        "surgery_record",
        "anesthesia_record",
        "consultation_record",
        "handoff_record",
        "handover_record",
        "physician_change_event",
        "transfer_in_record",
        "transfer_out_record",
        "inpat_nondrug_order",
        "diagnosis",
        "diffcase_discussion_record",
        "crisis_value_record",
        "labtest_item_report",
        "labtest_master",
        "inpat_drug_order",
        "discharge_record_diagnosis",
        "bloodtrans_record",
    ),
}

LEGACY_RULE_MATERIAL_SOURCE_KEYS = {
    "LX0609-10-04-01": (
        "inpat_registration", "admission_record", "summary_record", "handoff_record", "handover_record",
        "transfer_in_record", "transfer_out_record",
    ),
    "LX0609-01-01-01": ("admission_record", "inpat_registration"),
    "LX0609-01-02-01": (
        "admission_record",
        "first_course_record",
        "inpat_registration",
    ),
    "LX0609-09-01-01": ("rescue_record",),
    "LX0609-09-01-02": ("rescue_record", "inpat_nondrug_order.rescue_order"),
    "LX0609-06-02-01": ("pathology_exam_master", "pathology_exam_report"),
    "LX0609-06-01-01": (
        "inpat_nondrug_order.exam_lab_order", "exam_master", "exam_item_report",
        "first_course_record", "daily_course_record", "senior_course_record", "rescue_record",
        "transfer_in_record",
    ),
    "LX0609-06-01-03": (
        "inpat_nondrug_order.exam_lab_order", "exam_master", "exam_item_report",
    ),
    "LX0609-06-03-02": (
        "inpat_nondrug_order.exam_lab_order", "labtest_master", "labtest_item_report",
    ),
    "LX0609-02-01-01": (
        "admission_record",
        "daily_course_record",
        "inpat_registration",
        "senior_course_record",
    ),
    "LX0609-02-01-02": (
        "admission_record",
        "daily_course_record",
        "inpat_registration",
        "senior_course_record",
    ),
    "LX0609-02-01-04": (
        "inpat_nondrug_order.severity_order",
        "daily_course_record",
        "senior_course_record",
    ),
    "LX0609-02-01-05": (
        "inpat_nondrug_order.severity_order",
        "daily_course_record",
        "senior_course_record",
        "exam_item_report",
        "labtest_master",
        "labtest_item_report",
    ),
    "LX0609-06-02-03": ("pathology_exam_master", "pathology_exam_report"),
    "LX0609-06-02-02": ("pathology_exam_master", "pathology_exam_report"),
    "LX0609-04-02-03": (
        "admission_record_diagnosis",
        "diagnosis",
        "discharge_record_diagnosis",
        "inpat_registration.discharge_horizon",
        "discharge_record",
        "pathology_exam_report",
    ),
    "LX0609-05-02-01": (
        "admission_record_diagnosis",
        "diagnosis",
        "discharge_record_diagnosis",
        "pathology_exam_report",
        "inpat_registration.discharge_horizon",
        "discharge_record",
        "inpat_drug_order",
        "daily_course_record",
    ),
    # 与 RuleDecision 来源契约保持一致：027 的裁剪上下文必须包含出院记录。
    "LX0609-08-01-04": (
        "diagnosis",
        "discharge_record_diagnosis",
        "pathology_exam_report",
        "inpat_registration.discharge_horizon",
        "discharge_record",
    ),
    "LX0609-01-02-02": ("first_course_record_diagnosis",),
    "LX0609-08-01-05": ("discharge_record", "surgery_record", "pathology_exam_report",
                        "bloodtrans_record", "rescue_record", "transfer_out_record", "transfer_in_record",
                        "crisis_value_record", "inpat_nondrug_order"),
    "LX0609-04-01-04": ("presurg_summary", "surgery_record", "senior_course_record"),
    "LX0609-04-01-05": ("presurg_discussion", "surgery_record"),
}


def resolve_legacy_executor_material_source_keys(
    executor_keys: Iterable[str],
    *,
    selected_rule_ids: Iterable[str] = (),
) -> tuple[str, ...]:
    """按执行器与规则级依赖去重，供一次性 read-session 预取。"""

    requested = tuple(executor_keys)
    selected = tuple(
        str(rule_id or "").strip().upper() for rule_id in selected_rule_ids
    )
    return tuple(
        sorted(
            {
                source_key
                for executor_key in requested
                for source_key in LEGACY_EXECUTOR_MATERIAL_SOURCE_KEYS.get(
                    executor_key, ()
                )
            }
            | {
                source_key
                for rule_id in selected
                for source_key in LEGACY_RULE_MATERIAL_SOURCE_KEYS.get(rule_id, ())
            }
        )
    )


@dataclass(frozen=True)
class LegacyFamilyExecutionResources:
    """迁移期请求级私有资源；不得序列化进客户结果或 trace。"""

    wrapper_rules: tuple[dict[str, Any], ...]
    evidence_payload: dict[str, Any] | None
    institute_id: str
    patient_id: str
    visit_id: str
    source_schema: str | None
    llm_client: Any
    evidence_snapshot: Luxian0609EvidenceSnapshot | None = None
    evidence_materials: Luxian0609EvidenceMaterialStore | None = None
    decision_rule_ids: tuple[str, ...] = ()
    malignancy_resolver: Any = None
    before_call: Callable[[], None] | None = None


@dataclass(frozen=True)
class LegacyNativeExecutorFunctions:
    surgery_presence: Callable[..., Any]
    basic_timeliness: Callable[..., Any]
    exam_lab: Callable[..., Any]
    consultation_quality: Callable[..., Any]
    transfusion: Callable[..., Any]
    tumor_pathology: Callable[..., Any]
    course_quality: Callable[..., Any]
    surgery_gate: Callable[..., Any]
    surgery_document: Callable[..., Any]
    surgery_mdt: Callable[..., Any]
    extended_document: Callable[..., Any]


@dataclass(frozen=True)
class NativeFamilyCalls:
    """同一请求只构造一次调用参数。旧入口不接收其原先没有的快照参数。"""

    resources: LegacyFamilyExecutionResources
    functions: LegacyNativeExecutorFunctions
    wrappers: list[dict[str, Any]]
    decision_ids: frozenset[str]

    def invoke(self, key: str, ids: tuple[str, ...], *, unified: bool) -> Any:
        r = self.resources
        kwargs: dict[str, Any] = {}
        if key != "surgery_mdt":
            kwargs["rule_ids"] = ids
        if key != "surgery_presence":
            kwargs["llm_client"] = r.llm_client
        if key not in ("exam_lab", "surgery_document", "extended_document"):
            kwargs.update(institute_id=r.institute_id, patient_id=r.patient_id,
                          visit_id=r.visit_id, source_schema=r.source_schema)
        if key not in ("surgery_presence", "surgery_mdt", "consultation_quality", "extended_document"):
            kwargs["evidence_payload"] = r.evidence_payload
            if key != "basic_timeliness":
                kwargs["wrapper_rules"] = self.wrappers
        if unified or key in ("consultation_quality", "extended_document"):
            kwargs.update(
                evidence_snapshot=r.evidence_snapshot,
                evidence_materials=r.evidence_materials,
                decision_rule_ids=(
                    r.decision_rule_ids if not unified and key == "consultation_quality"
                    else tuple(rid for rid in ids if rid in self.decision_ids)
                ),
            )
        if unified and key in ("tumor_pathology", "surgery_gate"):
            kwargs["malignancy_resolver"] = r.malignancy_resolver
        if r.before_call is not None:
            r.before_call()
        return getattr(self.functions, key)(**kwargs)


@dataclass(frozen=True)
class _RequestScopedExecutor:
    key: str
    calls: NativeFamilyCalls

    async def evaluate(self, context: FamilyExecutionContext) -> FamilyExecutionEnvelope:
        ids = context.selected_rule_ids
        raw = self.calls.invoke(self.key, ids, unified=True)
        return _to_envelope(
            await raw if inspect.isawaitable(raw) else raw,
            executor_key=self.key, selected_rule_ids=ids, single_result=self.key == "surgery_mdt",
        )


def _to_envelope(
    raw: Any,
    *,
    executor_key: str,
    selected_rule_ids: tuple[str, ...],
    single_result: bool = False,
) -> FamilyExecutionEnvelope:
    if single_result:
        single = getattr(raw, "result")
        results = () if single is None else (single,)
    else:
        results = tuple(getattr(raw, "results"))
    planned_rule_ids = (
        selected_rule_ids
        if single_result
        else tuple(getattr(raw, "planned_rule_ids"))
    )
    llm_call_count = getattr(raw, "llm_call_count", 0)
    prompt_tokens = getattr(raw, "prompt_tokens", 0)
    completion_tokens = getattr(raw, "completion_tokens", 0)
    total_tokens = getattr(raw, "total_tokens", 0)
    api_time = getattr(raw, "api_time", 0.0)
    model_execution_stats = getattr(raw, "model_execution_stats", None)
    llm_call_count = 0 if llm_call_count is None else llm_call_count
    prompt_tokens = 0 if prompt_tokens is None else prompt_tokens
    completion_tokens = 0 if completion_tokens is None else completion_tokens
    total_tokens = 0 if total_tokens is None else total_tokens
    api_time = 0.0 if api_time is None else api_time
    return FamilyExecutionEnvelope(
        results=results,
        planned_rule_ids=planned_rule_ids,
        decisions=getattr(raw, "decisions", ()),
        customer_display_facts=getattr(raw, "customer_display_facts", ()),
        diagnostic_semantic_snapshot=getattr(raw, "diagnostic_semantic_snapshot", None),
        llm_call_count=llm_call_count,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        api_time=api_time,
        usage_attribution=build_family_usage_attribution(
            executor_key=executor_key,
            covered_customer_rule_ids=planned_rule_ids,
            llm_call_count=llm_call_count,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            api_time=api_time,
            model_execution_stats=model_execution_stats,
        ),
        usage_observation_complete=getattr(raw, "usage_observation_complete", True),
    )


def build_luxian_0609_legacy_executor_registry(
    *,
    resources: LegacyFamilyExecutionResources,
    functions: LegacyNativeExecutorFunctions,
) -> Luxian0609ExecutorRegistry:
    """注册共享请求资源的规则族，保留每族独立的超时边界。"""
    calls = NativeFamilyCalls(
        resources, functions, list(resources.wrapper_rules), frozenset(resources.decision_rule_ids),
    )
    from .rule_contracts import load_luxian_0609_rule_contracts

    contract_keys = {item.executor_key for item in load_luxian_0609_rule_contracts()}
    if set(LEGACY_NATIVE_EXECUTION_ORDER) != contract_keys:
        raise ValueError("LX0609 executor registry does not match rule contracts")
    return Luxian0609ExecutorRegistry(
        ExecutorRegistration(
            executor_key=executor_key,
            executor=_RequestScopedExecutor(executor_key, calls),
            # 会诊两条规则各自计时，族级只保留取消/清理兜底，避免抹掉已完成的兄弟结果。
            deadline_seconds=(CONSULTATION_FAMILY_WATCHDOG_SECONDS if executor_key == 'consultation_quality' else None),
        )
        for executor_key in LEGACY_NATIVE_EXECUTION_ORDER
    )

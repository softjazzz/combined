"""由 LX0609 规则总表投影的正式执行范围。

这里不是第二份目录或发布阶段配置。规则编号、目录注册状态、发布阶段及
暂停原因均只由 :mod:`luxian_0609_rule_master` 声明；本模块只保留调用方
需要的稳定投影和选择分区接口。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, Mapping

from ..luxian_0609_rule_master import (
    LUXIAN_0609_RULE_DEFINITION_VERSION,
    Luxian0609RuleMasterEntry,
    load_luxian_0609_rule_master,
)
from ..luxian_0609_result_schema import (
    CUSTOMER_SCHEMA_VERSION,
    RULE_SET_VERSION,
)
from ..luxian_0609_rule_catalog import (
    LUXIAN_0609_RULE_SET_KEY,
    get_luxian_0609_rule,
)


def _clean(value: object) -> str:
    return str(value or "").strip()


PAUSED_CUSTOMER_RULE_REASONS_FILTER_KEY = "paused_customer_rule_reasons"
FROZEN_PENDING_REASON_MISSING_CODE = "frozen_pending_reason_missing"

_DEFAULT_PENDING_DEFINITION_MESSAGES = (
    "本质控点当前不参与正式结论，未生成合规或问题判定。",
    "待院方确认并发布业务口径后再启用本质控点。",
)
# 暂停原因的客户文案只在此处声明；总表只提供原因码，避免第二份暂停清单。
_PENDING_DEFINITION_CUSTOMER_MESSAGES: dict[str, tuple[str, str]] = {
    FROZEN_PENDING_REASON_MISSING_CODE: (
        "本质控点建单时处于暂停状态，当前不参与正式结论，未生成合规或问题判定。",
        "原暂停原因未冻结记录；如需按最新规则目录执行本质控点，请新建质控任务。",
    ),
    "antimicrobial_reason_quote_validation_pending": (
        "抗菌药物用药理由质控的引文校验稳定性待验收，本质控点暂未启用，未生成合规或问题判定。",
        "待引文定位、来源关联及严格引用完成验收后再启用；历史结果保持原结论，当前不要求据此补写用药理由。",
    ),
    "diagnosis_change_policy_pending_hospital_confirmation": (
        "修正或补充诊断质控暂未启用，未生成合规或问题判定。",
        "待与院方确认诊断变更来源及核查口径后再启用；历史结果保留原结论。",
    ),
    "difficult_discussion_source_validation_pending": (
        "独立疑难病例讨论记录尚未通过同步验收，本质控点暂未启用。",
        "待东华 Caché 疑难病例讨论记录完成同步验收后再启用。",
    ),
    "death_quality_control_paused_current_release": (
        "死亡相关质控点当前暂未启用，未生成合规或问题判定。",
        "后续恢复启用后可新建任务执行本质控点；历史结果保持原结论。",
    ),
    "event_quality_control_paused_current_release": (
        "本质控点按当前版本安排暂未启用，未生成合规或问题判定。",
        "后续版本启用后可新建任务执行本质控点；历史结果保持原结论。",
    ),
    "frontpage_comparison_policy_pending": (
        "本质控点原首页对照口径已暂停，当前未启用，未生成合规或问题判定。",
        "待确认基于原始临床文书的对照口径后再启用；无需为质控补充首页。",
    ),
    "anesthesia_visit_sources_unavailable_customer_scope": (
        "麻醉术前、术后访视记录数据源暂不可用，本质控点已暂停，未生成合规或问题判定。",
        "待访视记录数据源接入并验收后再启用本质控点；当前不要求据此补写记录。",
    ),
    "consultation_source_document_unavailable_customer_scope": (
        "系统内的会诊文书实际为请会诊执行记录，缺少可核查的会诊申请单或会诊记录单，"
        "本质控点已暂停，未生成合规或问题判定。",
        "待院方提供会诊申请单或会诊记录单来源并完成口径验收后再启用本质控点；"
        "LX0609-03-01-04 同样等待院方确认正式会诊意见来源及其与执行记录的关联合同。",
    ),
}


@dataclass(frozen=True)
class Luxian0609PhaseScopeEntry:
    """供执行计划读取的总表只读投影。"""

    rule_id: str
    phase_status: str
    catalog_registered: bool
    definition_version: str
    active_criteria: tuple[str, ...] = ()
    pending_criteria: tuple[str, ...] = ()
    pending_reason_code: str = ""

    def __post_init__(self) -> None:
        if self.phase_status not in {
            "phase_1_target",
            "phase_1_partial",
            "pending_definition",
        }:
            raise ValueError("invalid LX0609 phase status")
        if self.phase_status == "phase_1_target":
            if self.pending_criteria or self.pending_reason_code:
                raise ValueError("phase target cannot contain pending definition")
        elif self.phase_status == "phase_1_partial":
            if (
                not self.active_criteria
                or not self.pending_criteria
                or self.pending_reason_code
            ):
                raise ValueError("partial phase rule must split active and pending criteria")
        elif (
            self.active_criteria
            or self.pending_criteria
            or not self.pending_reason_code
        ):
            raise ValueError("pending phase rule must declare one reason")


def _project_master_entry(
    entry: Luxian0609RuleMasterEntry,
) -> Luxian0609PhaseScopeEntry:
    return Luxian0609PhaseScopeEntry(
        rule_id=entry.rule_id,
        phase_status=entry.phase_status,
        catalog_registered=entry.implementation_status == "active",
        definition_version=LUXIAN_0609_RULE_DEFINITION_VERSION,
        active_criteria=entry.active_criteria,
        pending_criteria=entry.pending_criteria,
        pending_reason_code=entry.pending_reason_code,
    )


@lru_cache(maxsize=1)
def load_luxian_0609_phase_scope() -> tuple[Luxian0609PhaseScopeEntry, ...]:
    """从唯一总表派生本版本的正式执行范围。"""

    return tuple(
        _project_master_entry(entry)
        for entry in load_luxian_0609_rule_master()
    )


def get_luxian_0609_phase_scope(rule_id: str) -> Luxian0609PhaseScopeEntry | None:
    normalized = _clean(rule_id).upper()
    return next(
        (entry for entry in load_luxian_0609_phase_scope() if entry.rule_id == normalized),
        None,
    )


def normalize_luxian_0609_paused_rule_reasons(raw: object) -> dict[str, str]:
    """规范化任务冻结的暂停原因码映射；缺失或非法条目忽略。"""

    if not isinstance(raw, Mapping):
        return {}
    normalized: dict[str, str] = {}
    for raw_rule_id, raw_reason in raw.items():
        if not isinstance(raw_rule_id, str) or not isinstance(raw_reason, str):
            continue
        rule_id = _clean(raw_rule_id).upper()
        reason = _clean(raw_reason)
        if rule_id and reason:
            normalized[rule_id] = reason
    return normalized


def freeze_luxian_0609_paused_rule_reasons(
    paused_rule_ids: Iterable[str],
    *,
    existing_reasons: Mapping[str, object] | None = None,
) -> dict[str, str]:
    """建单或重试时为暂停规则冻结原因码，避免目录升级后旧任务依赖当前目录。"""

    preserved = normalize_luxian_0609_paused_rule_reasons(existing_reasons)
    frozen: dict[str, str] = {}
    for raw_rule_id in paused_rule_ids:
        rule_id = _clean(raw_rule_id).upper()
        if not rule_id or rule_id in frozen:
            continue
        if rule_id in preserved:
            frozen[rule_id] = preserved[rule_id]
            continue
        entry = get_luxian_0609_phase_scope(rule_id)
        if (
            entry is not None
            and entry.catalog_registered
            and entry.phase_status == "pending_definition"
            and entry.pending_reason_code
        ):
            frozen[entry.rule_id] = entry.pending_reason_code
    return frozen


def build_luxian_0609_pending_definition_result(
    rule_id: str,
    *,
    pending_reason_code: str | None = None,
    allow_missing_frozen_reason: bool = False,
) -> dict[str, object]:
    """由总表投影或任务冻结暂停元数据生成暂停规则的正式结果。"""

    entry = get_luxian_0609_phase_scope(rule_id)
    if entry is None or not entry.catalog_registered:
        raise ValueError("rule is not an LX0609 pending definition")
    frozen_reason = _clean(pending_reason_code)
    if frozen_reason:
        resolved_reason_code = frozen_reason
    elif entry.phase_status == "pending_definition":
        resolved_reason_code = entry.pending_reason_code
    elif allow_missing_frozen_reason:
        resolved_reason_code = FROZEN_PENDING_REASON_MISSING_CODE
    else:
        raise ValueError("rule is not an LX0609 pending definition")
    wrapper = get_luxian_0609_rule(entry.rule_id)
    if wrapper is None:
        raise ValueError("pending rule is missing from the LX0609 catalog")
    findings, suggestion = _PENDING_DEFINITION_CUSTOMER_MESSAGES.get(
        resolved_reason_code,
        _DEFAULT_PENDING_DEFINITION_MESSAGES,
    )
    metadata: dict[str, object] = {
        "execution_source": "lx0609_phase_gate",
        "executor_type": "programmatic",
        "reason_code": "policy_definition_pending",
        "pending_reason_code": resolved_reason_code,
    }
    if resolved_reason_code == FROZEN_PENDING_REASON_MISSING_CODE:
        metadata["frozen_pending_reason_missing"] = True
    result = {
        "rule_id": entry.rule_id,
        "rule_code": entry.rule_id,
        "qc_point_id": entry.rule_id,
        "rule_name": _clean(wrapper.get("name")),
        "rule_version": _clean(wrapper.get("rule_version")),
        "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": RULE_SET_VERSION,
        "schema_version": CUSTOMER_SCHEMA_VERSION,
        "status": "not_executed",
        "reason_code": "policy_definition_pending",
        "result_status": "not_executed",
        "display_status": "not_executed",
        "is_compliant": None,
        "findings": findings,
        "facts": {},
        "evidence": [],
        "suggestion": suggestion,
        "confidence": 0.0,
        "metadata": metadata,
    }
    # 暂停文案由本函数的受控原因码模板生成，发布后不允许导出层重写。
    return result


def partition_luxian_0609_rule_scope(
    selected_rule_ids: Iterable[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """按总表目录顺序拆分正式可执行规则与其余失败关闭规则。"""

    requested = {
        _clean(rule_id).upper() for rule_id in selected_rule_ids if _clean(rule_id)
    }
    entries = load_luxian_0609_phase_scope()
    known_rule_ids = {
        entry.rule_id for entry in entries if entry.catalog_registered
    }
    if requested.difference(known_rule_ids):
        raise ValueError("invalid LX0609 customer rule id")
    executable = tuple(
        entry.rule_id
        for entry in entries
        if entry.rule_id in requested and entry.phase_status == "phase_1_target"
    )
    withheld = tuple(
        entry.rule_id
        for entry in entries
        if entry.rule_id in requested and entry.phase_status != "phase_1_target"
    )
    return executable, withheld


def get_luxian_0609_acceptance_only_rule_ids() -> frozenset[str]:
    """待验收选择范围仅由总表投影，不改变执行合同或历史身份。"""
    return frozenset(
        entry.rule_id for entry in load_luxian_0609_rule_master()
        if entry.release_scope == "acceptance_only"
    )


def frozen_luxian_0609_delivery_scope(filters: Mapping[str, object]) -> list[str]:
    """恢复已保存的交付范围；旧任务只读原计划，禁止用当前目录猜测。"""
    def ids(key: str) -> list[str]:
        value = filters.get(key)
        if value is None:
            return []
        if not isinstance(value, (list, tuple)) or any(
            not isinstance(item, str) or not item.strip().upper().startswith("LX0609-")
            for item in value
        ):
            raise ValueError("任务规则范围无法恢复，请新建质控任务")
        return list(dict.fromkeys(item.strip().upper() for item in value))

    scope = ids("scoped_customer_rule_ids")
    if scope:
        return scope
    execution = ids("rule_ids")
    paused = ids("paused_customer_rule_ids")
    gates = ids("gate_only_customer_rule_ids")
    if not execution and not paused and not gates:
        raise ValueError("任务缺少已保存的规则范围，请新建质控任务")
    return list(dict.fromkeys(execution + paused + gates))

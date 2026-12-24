"""LX0609 正向不适用证据（短住院窗口与死亡互斥）的统一确定性校验模块。

本模块仅执行确定性文书有效性、时间关系与转归一致性校验：
- 不放宽全局 coverage=unknown / can_judge_clinical_absence=False；
- 不以“查无记录”作为正向证据；
- 不使用脆弱的存活出院关键词枚举，对冲突与无效文书一律 fail-closed 保留待核。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
from typing import Any, Mapping, Sequence

from .. import case_material_snapshot
from ..automatic_material_scope import source_scope as automatic_source_scope
from ..validation_material_source import DOCUMENT_STATUS_TABLES
from .applicability_receipt import AFFIRMATIVE_SCOPE_STATES
from .basic_timeliness_facts import (
    parse_authoritative_date,
    parse_authoritative_datetime,
)
from .evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from .evidence_snapshot import Luxian0609EvidenceSnapshot, SourceCompleteness
from .positive_evidence_admission import document_content_integrity_issue, document_validity_issue
from .source_evidence_reader import EVALUATION_HORIZON_SOURCE_KEY
from .source_manifest import QueryStatus


_DEATH_OUTCOMES = frozenset({
    "死亡",
    "死亡出院",
    "已故",
    "去世",
    "病故",
    "临床死亡",
    "院内死亡",
    "抢救无效死亡",
    "death",
    "deceased",
})
_NEUTRAL_PATIENT_LIFECYCLE_STATUSES = frozenset({"已出院", "出院", "离院", "出院结算"})
_STANDARD_DISCHARGE_TITLES = frozenset({"出院记录", "出院小结"})
_STRUCTURED_OUTCOME_FIELDS = (
    "condition_transform",
    "discharge_condition",
    "discharge_status",
    "discharge_type",
    "discharge_outcome",
)
_REGISTRATION_OUTCOME_FIELDS = (
    "patient_status",
    "discharge_type",
    "discharge_status",
    "condition_transform",
    "discharge_condition",
    "discharge_outcome",
)
_DEATH_MENTION_MARKERS = ("死亡", "病故", "去世")
_EXPLICIT_DEATH_OUTCOME_SUBSTRING = re.compile(
    r"(?:死亡|病故|去世|已故|临床死亡|宣告死亡|确认死亡|抢救无效|心跳呼吸停止|呼吸心跳停止|尸体料理|\bdeath\b|\bdeceased\b)",
    re.IGNORECASE,
)
_HARD_DEATH_NARRATIVE_PATTERN = re.compile(
    r"(?:"
    r"宣告(?:临床)?死亡|宣布(?:临床)?死亡|确认(?:临床)?死亡|证实(?:临床)?死亡|临床死亡|"
    r"(?:经)?抢救无效[，,、\s]*(?:宣告|宣布|确认)?(?:临床)?死亡|抢救无效[，,、\s]*病故|"
    r"死亡出院|院内死亡|患者(?:已)?(?:死亡|病故|去世)|病人(?:已)?(?:死亡|病故|去世)|"
    r"尸体料理|"
    r"死亡时间\s*[:：]\s*(?:19|20)\d{2}\s*[-/年.]\s*\d{1,2}\s*[-/月.]\s*\d{1,2}"
    r")"
)
# 高误杀表述（家族史如“父亲已病故/去世”、既往心肺复苏史、空模板标签如“死亡时间：”）
# 绝不走零调用快路径，一律降级为 needs_semantics 送入 death_fallback_semantics 由 LLM 结合全文区分。
_SOFT_DEATH_NARRATIVE_PATTERN = re.compile(
    r"(?:"
    r"已(?:死亡|病故|去世)|"
    r"死亡时间\s*[:：]|死亡原因\s*[:：]|死亡诊断\s*[:：]|"
    r"心跳呼吸停止|呼吸心跳停止|心跳[、及与和]?呼吸(?:均)?(?:已)?停止|呼吸[、及与和]?心跳(?:均)?(?:已)?停止|"
    r"心电图(?:示|呈)?直线|自主呼吸(?:及心跳)?消失"
    r")"
)
_AMBIGUOUS_STRUCTURED_OUTCOME_PATTERN = re.compile(
    r"(?:"
    r"转院|医嘱转院|转上级医院|转外院|"
    r"自动出院|非医嘱离院|签字出院|签字离院|要求出院|放弃治疗|拒绝继续治疗|自动离院|"
    r"未愈|未见好转|无好转|病情加重|恶化|"
    r"危重|病危|濒死|"
    r"转归未知|转归不详|结局未知|结局不详|不详|未知|其他"
    r")"
)
_STRICT_STRUCTURED_OUTCOME_ENUM_FIELDS = (
    "condition_transform",
    "discharge_status",
    "discharge_type",
    "discharge_outcome",
)
_EXPLICIT_UNKNOWN_OUTCOME_ENUM = frozenset({"其他", "不详", "未知", "不明"})
_AMBIGUOUS_NARRATIVE_OUTCOME_PATTERN = re.compile(
    r"(?:"
    r"转院|医嘱转院|转上级医院|转外院|"
    r"自动出院|非医嘱离院|签字出院|签字离院|放弃治疗|拒绝继续治疗|自动离院|"
    r"未愈|濒死|转归未知|转归不详|转归不明|出院情况不详|出院情况不明|结局未知|结局不详|结局不明|"
    r"(?:出院方式|离院方式|病情转归|转归|出院情况|出院状态)\s*[:：]\s*(?:其他|不详|未知|不明|危重)"
    r")"
)
_AMBIGUOUS_CONDITION_NARRATIVE_PATTERN = re.compile(
    r"(?:"
    r"转院|医嘱转院|转上级医院|转外院|"
    r"自动出院|非医嘱离院|签字出院|签字离院|放弃治疗|拒绝继续治疗|自动离院|"
    r"未愈|未见好转|无好转|病情加重|恶化|危重|病危|濒死|"
    r"转归未知|转归不详|转归不明|出院情况不详|出院情况不明|结局未知|结局不详|结局不明|"
    r"(?:出院方式|离院方式|病情转归|转归|出院情况|出院状态)\s*[:：]\s*(?:其他|不详|未知|不明|危重)"
    r")"
)
# 权威结构化存活转归精确词表：仅用于结构化转归列零调用快路径，绝不作用于自由文本叙述。
_AUTHORITATIVE_STRUCTURED_ALIVE_OUTCOMES = frozenset({"治愈", "好转", "临床治愈", "痊愈"})
_AUTHORITATIVE_STRUCTURED_ALIVE_FIELDS = (
    "condition_transform",
    "discharge_condition",
    "discharge_status",
    "discharge_outcome",
)
_EMPTY_DISCHARGE_ORDER_TEMPLATE_PATTERN = re.compile(
    r"(?:随访方式|随访周期|随访日期|出院医嘱|出院带药|注意事项)\s*[:：]?"
)
_DISCHARGE_NARRATIVE_FIELDS = (
    "record_content",
    "treatment_course",
    "discharge_condition",
    "discharge_sympton_condition",
    "admission_condition",
    "positive_assist_exam",
    "condition_transform",
)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def is_empty_template_discharge_order(value: Any) -> bool:
    cleaned = _clean(value)
    if not cleaned:
        return True
    stripped = _EMPTY_DISCHARGE_ORDER_TEMPLATE_PATTERN.sub("", cleaned)
    stripped = re.sub(r"[\s:：。，,;；、\-_/]+", "", stripped)
    return not stripped


def _is_explicit_death_outcome(text: str) -> bool:
    """仅核对明确转归值。自由文本、风险提示和否定句均不能消除转归冲突。"""
    return text.casefold() in _DEATH_OUTCOMES


def affirmative_row_validity_issue(
    row: Mapping[str, Any],
    *,
    source_key: str,
) -> str:
    """校验单行冻结来源是否可作为正向不适用证据；任一无效信号均返回非空原因。"""
    if not isinstance(row, Mapping):
        return "invalid_row"
    if row.get("validation_material_state") in {"held", "version_review"}:
        return "version_conflict"
    if document_content_integrity_issue(row, texts=(row.get("content"), row.get("treatment_course"))):
        return "truncated"
    if source_key == "inpat_registration":
        # 就诊生命周期另有专用状态字段，不把它套到其他文书上。
        if re.search(r"作废|撤销|撤回|取消|已删除|void|cancel|deleted", _clean(row.get("patient_status")), re.I):
            return "invalid_registration_status"
    if source_key in DOCUMENT_STATUS_TABLES or source_key == "inpat_registration":
        return document_validity_issue(row)
    return ""


def has_conflicting_duplicate_identity(rows: Sequence[Mapping[str, Any]]) -> bool:
    """检查同批文书是否存在相同业务主键但内容冲突的重复版本。"""
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        doc_id = _clean(row.get("document_id") or row.get("id"))
        if not doc_id:
            continue
        normalized = dict(row)
        previous = seen.get(doc_id)
        if previous is not None and previous != normalized:
            return True
        seen[doc_id] = normalized
    return False


def _parse_iso_date(value: Any) -> date | None:
    text = _clean(value)
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _exact_admission_datetimes(rows: Sequence[Mapping[str, Any]]) -> set[datetime]:
    return {
        parsed
        for row in rows
        for field in ("admission_datetime", "admission_time")
        if (parsed := parse_authoritative_datetime(row.get(field))) is not None
    }


def _row_has_discharge_timestamp(row: Mapping[str, Any]) -> bool:
    for field in ("discharge_datetime", "discharge_time", "discharge_date"):
        raw = row.get(field)
        if not _clean(raw):
            continue
        if (
            parse_authoritative_datetime(raw) is not None
            or parse_authoritative_date(raw) is not None
        ):
            return True
    return False


def resolve_affirmative_short_stay_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore | None,
    anchor_source: str,
    anchor_time: datetime | None,
    threshold: timedelta,
    inclusive: bool,
    selected_anchor_refs: Sequence[str] | None = None,
) -> tuple[str, ...] | None:
    """统一校验短住院正向不适用证据（入院锚点文书 + 冻结评价终点），返回窄 fact_refs 或 None。

    覆盖短住院规则（06-03-05、06-03-06、02-01-01 至 02-01-03）：
    1. 核验锚点来源与 horizon 的观测完整态及 scope 准入态；
    2. 核验锚点来源行无作废/撤销/草稿标题或状态、无 held/version_review、无截断、无重号冲突；
    3. 核验 inpat_registration 与 admission_record 之间不存在入院时间冲突；
    4. 核验 discharge_date 终点若依赖 discharge_record，则对应出院文书有效且未截断；
    5. 严格区分 inclusive（<=48h）与严格小于（<72h）及纯日期跨边界保护。
    """
    if (
        materials is None
        or anchor_time is None
        or anchor_source not in {"inpat_registration", "admission_record"}
    ):
        return None

    observations = {obs.source_key: obs for obs in snapshot.observations}
    anchor_obs = observations.get(anchor_source)
    horizon_obs = observations.get(EVALUATION_HORIZON_SOURCE_KEY)
    if (
        anchor_obs is None
        or horizon_obs is None
        or anchor_obs.query_state is not QueryStatus.AVAILABLE
        or anchor_obs.completeness is not SourceCompleteness.COMPLETE
        or horizon_obs.query_state is not QueryStatus.AVAILABLE
        or horizon_obs.completeness is not SourceCompleteness.COMPLETE
    ):
        return None

    anchor_scope = materials.scope(anchor_source) or automatic_source_scope(anchor_source)
    horizon_scope = materials.scope(EVALUATION_HORIZON_SOURCE_KEY) or automatic_source_scope(
        EVALUATION_HORIZON_SOURCE_KEY
    )
    registration_scope = materials.scope("inpat_registration") or automatic_source_scope(
        "inpat_registration"
    )
    if (
        (anchor_scope is not None and anchor_scope.get("status") not in AFFIRMATIVE_SCOPE_STATES)
        or (horizon_scope is not None and horizon_scope.get("status") not in AFFIRMATIVE_SCOPE_STATES)
    ):
        return None
    if anchor_source != "inpat_registration":
        registration_obs = observations.get("inpat_registration")
        if (
            registration_obs is not None
            and (
                registration_obs.completeness is SourceCompleteness.TRUNCATED
                or registration_obs.query_state.value not in {"available", "empty"}
            )
        ):
            return None
        if registration_scope is not None and registration_scope.get("status") in {
            "table_missing",
            "columns_missing",
        }:
            return None

    try:
        anchor_doc_rows = materials.document_rows(anchor_source, snapshot=snapshot)
        horizon_rows = tuple(materials.rows(EVALUATION_HORIZON_SOURCE_KEY))
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError, TypeError, ValueError):
        return None

    if not anchor_doc_rows or len(horizon_rows) != 1:
        return None

    raw_anchor_rows = tuple(row for _, row in anchor_doc_rows)
    if has_conflicting_duplicate_identity(raw_anchor_rows):
        return None
    if any(
        affirmative_row_validity_issue(row, source_key=anchor_source)
        for row in raw_anchor_rows
    ):
        return None

    # 校验另一入院锚点源不与当前锚点矛盾（仅读取快照内可读表，不引入新来源依赖）。
    other_anchor_source = (
        "admission_record" if anchor_source == "inpat_registration" else "inpat_registration"
    )
    other_obs = observations.get(other_anchor_source)
    if other_obs is not None:
        if other_obs.completeness is SourceCompleteness.TRUNCATED:
            return None
        if other_obs.query_state is QueryStatus.AVAILABLE:
            try:
                other_rows = tuple(materials.rows(other_anchor_source))
            except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError, TypeError, ValueError):
                return None
            valid_other_rows = tuple(
                row
                for row in other_rows
                if not affirmative_row_validity_issue(row, source_key=other_anchor_source)
            )
            other_times = _exact_admission_datetimes(valid_other_rows)
            if other_times and any(candidate != anchor_time for candidate in other_times):
                return None

    horizon_row = horizon_rows[0]
    if not isinstance(horizon_row, Mapping):
        return None
    if horizon_row.get("validation_material_state") in {"held", "version_review"}:
        return None
    basis = horizon_row.get("basis")
    if basis not in {"discharge_date", "evaluation_as_of"}:
        return None

    # 若终点为 discharge_date，核验来源出院文书本身未被作废/截断/重号冲突。
    if basis == "discharge_date":
        discharge_obs = observations.get("discharge_record")
        discharge_rows: tuple[Mapping[str, Any], ...] = ()
        if discharge_obs is not None:
            if discharge_obs.completeness is SourceCompleteness.TRUNCATED:
                return None
            if discharge_obs.query_state is QueryStatus.AVAILABLE:
                try:
                    discharge_rows = tuple(materials.rows("discharge_record"))
                except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError, TypeError, ValueError):
                    return None
        else:
            active_material = case_material_snapshot.current()
            if isinstance(active_material, Mapping):
                tables = active_material.get("tables")
                if isinstance(tables, Mapping):
                    raw_dis = tables.get("discharge_record")
                    if isinstance(raw_dis, Sequence) and not isinstance(raw_dis, (str, bytes)):
                        discharge_rows = tuple(r for r in raw_dis if isinstance(r, Mapping))
        if discharge_rows:
            invalid_discharge = has_conflicting_duplicate_identity(discharge_rows) or any(
                affirmative_row_validity_issue(row, source_key="discharge_record")
                for row in discharge_rows
            )
            if invalid_discharge:
                reg_rows: tuple[Mapping[str, Any], ...] = ()
                reg_obs = observations.get("inpat_registration")
                if reg_obs is not None and reg_obs.query_state is QueryStatus.AVAILABLE:
                    try:
                        reg_rows = tuple(materials.rows("inpat_registration"))
                    except Exception:
                        reg_rows = ()
                elif reg_obs is None:
                    active_material = case_material_snapshot.current()
                    if isinstance(active_material, Mapping):
                        tables = active_material.get("tables")
                        if isinstance(tables, Mapping):
                            raw_reg = tables.get("inpat_registration")
                            if isinstance(raw_reg, Sequence) and not isinstance(raw_reg, (str, bytes)):
                                reg_rows = tuple(r for r in raw_reg if isinstance(r, Mapping))
                reg_has_valid_discharge = any(
                    not affirmative_row_validity_issue(row, source_key="inpat_registration")
                    and _row_has_discharge_timestamp(row)
                    for row in reg_rows
                )
                if not reg_has_valid_discharge:
                    return None

    raw_horizon_time = horizon_row.get("horizon_datetime")
    horizon_time = parse_authoritative_datetime(raw_horizon_time)
    if _clean(raw_horizon_time) and horizon_time is None:
        return None
    horizon_date = _parse_iso_date(horizon_row.get("horizon_date"))
    if _clean(horizon_row.get("horizon_date")) and horizon_date is None:
        return None
    if horizon_time is not None:
        if horizon_date is not None and horizon_time.date() != horizon_date:
            return None
        if horizon_time < anchor_time:
            return None
        elapsed = horizon_time - anchor_time
        within_short_stay = elapsed <= threshold if inclusive else elapsed < threshold
    elif horizon_date is not None:
        if horizon_date < anchor_time.date():
            return None
        day_start = datetime.combine(horizon_date, datetime.min.time())
        day_end = day_start + timedelta(days=1) - timedelta(microseconds=1)
        if day_end < anchor_time:
            return None
        elapsed_upper = day_end - anchor_time
        within_short_stay = (
            elapsed_upper <= threshold if inclusive else elapsed_upper < threshold
        )
    else:
        return None

    if not within_short_stay:
        return None

    valid_doc_refs = {ref for ref, _ in anchor_doc_rows if ref in snapshot.document_refs}
    if selected_anchor_refs is not None:
        anchor_refs = tuple(
            dict.fromkeys(ref for ref in selected_anchor_refs if ref in valid_doc_refs)
        )
    else:
        anchor_refs = tuple(
            dict.fromkeys(ref for ref, _ in anchor_doc_rows if ref in valid_doc_refs)
        )
    horizon_refs = tuple(
        dict.fromkeys(
            tuple(
                fact.fact_id
                for fact in snapshot.facts
                if fact.source_key == EVALUATION_HORIZON_SOURCE_KEY
            )
            or (horizon_obs.snapshot_ref.removeprefix("sha256:"),)
        )
    )
    if not anchor_refs or not horizon_refs or len(anchor_refs) + len(horizon_refs) > 128:
        return None
    return tuple(dict.fromkeys((*anchor_refs, *horizon_refs)))


@dataclass(frozen=True)
class AffirmativeDeathExclusionCheck:
    proof_refs: tuple[str, ...]
    time_conflict: bool
    outcome_conflict: bool
    discharge_record_conflict: bool
    invalid_identity: bool = False
    registration_conflict: bool = False
    candidate_proof_refs: tuple[str, ...] = ()


def _collect_admission_bounds(
    *,
    registration_rows: Sequence[Mapping[str, Any]],
    death_rows: Sequence[Mapping[str, Any]],
    discharge_rows: Sequence[Mapping[str, Any]],
    materials: Luxian0609EvidenceMaterialStore,
    snapshot: Luxian0609EvidenceSnapshot,
) -> tuple[set[datetime], set[date]]:
    admission_times: set[datetime] = set()
    admission_dates: set[date] = set()
    all_rows: list[tuple[str, Mapping[str, Any]]] = [
        ("inpat_registration", row) for row in registration_rows
    ]
    all_rows.extend(("death_record", row) for row in death_rows)
    all_rows.extend(("discharge_record", row) for row in discharge_rows)
    if any(obs.source_key == "admission_record" for obs in snapshot.observations):
        try:
            all_rows.extend(
                ("admission_record", row) for row in materials.rows("admission_record")
            )
        except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, KeyError, TypeError, ValueError):
            pass

    for source_key, row in all_rows:
        if affirmative_row_validity_issue(row, source_key=source_key):
            continue
        for field in ("admission_datetime", "admission_time"):
            raw = row.get(field)
            if not _clean(raw):
                continue
            if (moment := parse_authoritative_datetime(raw)) is not None:
                admission_times.add(moment)
                admission_dates.add(moment.date())
            elif (day := parse_authoritative_date(raw)) is not None:
                admission_dates.add(day)
        raw_date = row.get("admission_date")
        if _clean(raw_date):
            if (moment := parse_authoritative_datetime(raw_date)) is not None:
                admission_times.add(moment)
                admission_dates.add(moment.date())
            elif (day := parse_authoritative_date(raw_date)) is not None:
                admission_dates.add(day)
    return admission_times, admission_dates


def _discharge_row_conflicts_with_death(row: Mapping[str, Any]) -> bool:
    """fail-closed 转归一致性：普通出院记录与死亡互斥，除非该行明确声明死亡或完全为空壳。"""
    condition = _clean(row.get("discharge_condition"))
    if condition:
        return not _is_explicit_death_outcome(condition)
    if any(_clean(row.get(field)) for field in _DISCHARGE_NARRATIVE_FIELDS):
        return True
    return not is_empty_template_discharge_order(row.get("discharge_order"))


def _registration_row_conflicts_with_death(row: Mapping[str, Any]) -> bool:
    """fail-closed 登记转归一致性：非空出院转归/方式若未明确表示死亡，一律视为冲突。"""
    for field in ("discharge_status", "discharge_type"):
        value = _clean(row.get(field))
        if value and not _is_explicit_death_outcome(value):
            return True
    patient_status = _clean(row.get("patient_status"))
    if (
        patient_status
        and not _is_explicit_death_outcome(patient_status)
        and patient_status not in _NEUTRAL_PATIENT_LIFECYCLE_STATUSES
    ):
        return True
    return False


@dataclass(frozen=True)
class OrdinaryDischargeRefCheck:
    refs: tuple[str, ...]
    needs_alive_semantics: bool = False
    discharge_row: Mapping[str, Any] | None = None


def _safe_source_scope(
    materials: Luxian0609EvidenceMaterialStore,
    source_key: str,
) -> Mapping[str, Any] | None:
    """安全读取来源 scope（优先材料仓绑定值，回退 automatic_source_scope，异常时返回 None）。"""
    if hasattr(materials, "scope"):
        scoped = materials.scope(source_key)
        if scoped is not None:
            return scoped
    try:
        return automatic_source_scope(source_key)
    except (KeyError, TypeError, AttributeError):
        return None


def _resolve_discharge_condition_and_order(
    doc: Mapping[str, Any],
) -> tuple[str, str, bool]:
    """解析出院情况与出院医嘱：结构化列为空时，只回退至正文唯一显式栏目。

    返回 (resolved_condition, resolved_order, has_duplicate_condition_section)。
    """
    from .cache_document_source_adapter import explicit_sections

    structured_condition = _clean(
        doc.get("discharge_condition") or doc.get("discharge_sympton_condition")
    )
    structured_order = _clean(doc.get("discharge_order"))
    sections: tuple[tuple[str, str], ...] | None = None
    if not structured_condition or not structured_order:
        sections = explicit_sections(doc.get("record_content"))

    resolved_condition = structured_condition
    has_duplicate_condition_section = False
    if not resolved_condition and sections is not None:
        condition_sections = [
            _clean(text) for label, text in sections if label == "出院情况" and _clean(text)
        ]
        if len(condition_sections) > 1:
            has_duplicate_condition_section = True
        elif len(condition_sections) == 1:
            resolved_condition = condition_sections[0]

    resolved_order = structured_order
    if not resolved_order and sections is not None:
        order_sections = [
            _clean(text) for label, text in sections if label == "出院医嘱" and _clean(text)
        ]
        med_sections = [
            _clean(text)
            for label, text in sections
            if label in {"出院带药", "出院用药"} and _clean(text)
        ]
        # 同类栏目重复出现时存在歧义，不猜选、不拼接，fail-closed 返回空。
        if len(order_sections) <= 1 and len(med_sections) <= 1:
            parts = [
                text
                for text in (*order_sections, *med_sections)
                if not is_empty_template_discharge_order(text)
            ]
            resolved_order = "\n".join(parts)

    return resolved_condition, resolved_order, has_duplicate_condition_section


def _has_visit_identity_mismatch(
    snapshot: Luxian0609EvidenceSnapshot,
    rows: Sequence[Mapping[str, Any]],
) -> bool:
    """校验快照与参与正向证明的文书行之间不存在跨院区/跨患者/跨就诊混入。"""
    for key in ("institute_id", "patient_id", "visit_id"):
        values: set[str] = set()
        snap_val = _clean(getattr(snapshot, key, None))
        if snap_val:
            values.add(snap_val)
        for row in rows:
            row_val = _clean(row.get(key))
            if row_val:
                values.add(row_val)
        if len(values) > 1:
            return True
    return False


def _death_sources_have_blocker(
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
) -> bool:
    """核验死亡记录与死亡讨论来源不存在查询异常、截断或实质死亡/讨论记录。"""
    observations = getattr(snapshot, "observations", None)
    obs_by_key = {obs.source_key: obs for obs in observations} if observations is not None else {}
    for key in ("death_record", "death_discussion"):
        obs = obs_by_key.get(key)
        if obs is not None and (
            obs.query_state in {QueryStatus.ERROR, QueryStatus.UNAVAILABLE}
            or obs.completeness is SourceCompleteness.TRUNCATED
        ):
            return True
    if hasattr(materials, "has_source"):
        if materials.has_source("death_record"):
            from .extended_document.family_runtime import is_ghost_death_row

            try:
                death_rows = tuple(materials.rows("death_record"))
            except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
                return True
            if any(not is_ghost_death_row(row) for row in death_rows):
                return True
        if materials.has_source("death_discussion"):
            try:
                discussion_rows = tuple(materials.rows("death_discussion"))
            except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
                return True
            if discussion_rows:
                return True
    else:
        for key in ("death_record", "death_discussion"):
            obs = obs_by_key.get(key)
            if (
                obs is not None
                and obs.query_state is QueryStatus.AVAILABLE
                and (getattr(obs, "record_count", 0) or 0) > 0
            ):
                return True
    return False


def _cdm_auto_ordinary_discharge_sources_ready(
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    *,
    require_registration: bool,
) -> bool:
    """校验 cdm-auto-v1 下的真实可读范围：入院/出院记录均须完整可用，空登记表不得截断或报错。"""
    observations = getattr(snapshot, "observations", None)
    if observations is None:
        return False
    obs_by_key = {obs.source_key: obs for obs in observations}
    required_available = (
        ("inpat_registration", "admission_record", "discharge_record")
        if require_registration
        else ("admission_record", "discharge_record")
    )
    for key in required_available:
        obs = obs_by_key.get(key)
        if (
            obs is None
            or obs.query_state is not QueryStatus.AVAILABLE
            or obs.completeness is not SourceCompleteness.COMPLETE
        ):
            return False
        scope = _safe_source_scope(materials, key)
        if scope is None or scope.get("status") not in AFFIRMATIVE_SCOPE_STATES:
            return False
    if not require_registration:
        reg_obs = obs_by_key.get("inpat_registration")
        if reg_obs is not None and (
            reg_obs.query_state is not QueryStatus.EMPTY
            or reg_obs.completeness is SourceCompleteness.TRUNCATED
        ):
            return False
        reg_scope = _safe_source_scope(materials, "inpat_registration")
        if reg_scope is not None and reg_scope.get("status") in {
            "table_missing",
            "columns_missing",
            "unavailable",
            "error",
        }:
            return False
    return True


def _is_valid_ordinary_discharge_title(title: str) -> bool:
    """认可常见普通出院文书标题（含空标题），严禁接受死亡/讨论/查房/草稿/作废类标题。"""
    compact = re.sub(r"\s+", "", title)
    if not compact:
        return True
    if any(bad in compact for bad in ("死亡", "讨论", "查房", "作废", "撤销", "草稿")):
        return False
    if compact in _STANDARD_DISCHARGE_TITLES:
        return True
    return "出院" in compact


def _select_ordinary_discharge_row(
    discharges: Sequence[tuple[str, Mapping[str, Any]]],
) -> tuple[str, Mapping[str, Any]] | None:
    """多份出院记录时去重空壳与完全重复版本，存在无冲突多版本时选最新权威版；存在冲突返回 None。"""
    if not discharges:
        return None
    substantive = [
        (ref, row)
        for ref, row in discharges
        if any(
            _clean(row.get(k))
            for k in ("record_content", "treatment_course", "discharge_condition", "discharge_sympton_condition")
        )
    ]
    if not substantive:
        return None
    if len(substantive) == 1:
        return substantive[0]
    # 存在任意死亡记录/死亡标题或无效文书状态时一律 fail-closed。
    for _, row in substantive:
        if "死亡" in _clean(row.get("document_title")):
            return None
        if affirmative_row_validity_issue(row, source_key="discharge_record"):
            return None
    # 同 document_id 若内容不同属于版本冲突，直接 fail-closed；完全相同则去重。
    deduped: list[tuple[str, Mapping[str, Any]]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for ref, row in substantive:
        doc_id = _clean(row.get("document_id") or row.get("id"))
        normalized = dict(row)
        if doc_id:
            prev = by_id.get(doc_id)
            if prev is not None:
                if prev != normalized:
                    return None
                continue
            by_id[doc_id] = normalized
        elif any(dict(existing) == normalized for _, existing in deduped):
            continue
        deduped.append((ref, row))
    if len(deduped) == 1:
        return deduped[0]
    # 多份不同版本若出院日期跨天冲突则 fail-closed；否则按权威文书时间取最新一份。
    dis_dates = {
        dt.date()
        for _, row in deduped
        if (dt := parse_authoritative_datetime(row.get("discharge_time") or row.get("discharge_datetime"))) is not None
    }
    if len(dis_dates) > 1:
        return None
    from .source_evidence_reader import authoritative_document_time_value

    timed: list[tuple[datetime, str, str, Mapping[str, Any]]] = []
    for ref, row in deduped:
        clock = parse_authoritative_datetime(
            authoritative_document_time_value(row)
            or row.get("discharge_datetime")
            or row.get("discharge_time")
        )
        if clock is None:
            return None
        timed.append((clock, _clean(row.get("document_id") or row.get("id")), ref, row))
    _, _, best_ref, best_row = max(timed, key=lambda item: (item[0], item[1], item[2]))
    return best_ref, best_row


def _evaluate_ordinary_discharge_outcome_safety(
    doc: Mapping[str, Any],
    reg: Mapping[str, Any],
    *,
    resolved_condition: str,
    resolved_order: str,
) -> str:
    """分诊普通出院转归，返回 'fast_pass' | 'needs_semantics' | 'reject'。

    安全规则：
    1. 任何显式死亡转归、死亡时间戳或院内临床死亡叙述一律 fail-closed（reject）；
    2. 不在 LLM 前对“自动出院/转院/未愈/放弃治疗/病情恶化/好转+转院”或非死亡语境词硬拒，
       统一路由至共享转归 LLM（needs_semantics）结合全文识别真实存活离院 vs 死亡/冲突；
    3. 仅当结构化转归列精确命中权威存活词表（治愈/好转/临床治愈/痊愈）且全篇零死亡/零歧义/
       零非标准离院信号时，才允许零调用 fast_pass；
    4. 严禁仅凭“出院”二字、病案首页或单条诊断 discharge_condition 推定存活。
    """
    if any(_clean(src.get(key)) for src in (reg, doc) for key in ("death_datetime", "death_time")):
        return "reject"

    reg_outcome_values = [_clean(reg.get(key)) for key in _REGISTRATION_OUTCOME_FIELDS]
    doc_outcome_values = [_clean(doc.get(key)) for key in _STRUCTURED_OUTCOME_FIELDS]
    record_content = _clean(doc.get("record_content"))
    treatment_course = _clean(doc.get("treatment_course"))

    # 1. 硬拦截：仅对显式死亡字段或明确院内临床死亡叙述 fail-closed。
    for val in (*reg_outcome_values, *doc_outcome_values):
        if val and (_is_explicit_death_outcome(val) or _EXPLICIT_DEATH_OUTCOME_SUBSTRING.search(val)):
            return "reject"
    if _is_explicit_death_outcome(resolved_condition):
        return "reject"
    for text in (resolved_condition, resolved_order, record_content, treatment_course):
        if text and _HARD_DEATH_NARRATIVE_PATTERN.search(text):
            return "reject"

    # 2. 其余非标准转归（自动出院/签字出院/转院/未愈/放弃治疗/病情恶化/不明枚举）、
    #    结构化与正文离院方式差异、或正文提及死亡风险/既往史/他人死亡，一律交给共享 LLM 语义核验。
    needs_semantics = False
    for val in reg_outcome_values:
        if not val or val in _NEUTRAL_PATIENT_LIFECYCLE_STATUSES:
            continue
        if _AMBIGUOUS_STRUCTURED_OUTCOME_PATTERN.search(val) or val in _EXPLICIT_UNKNOWN_OUTCOME_ENUM:
            needs_semantics = True

    strict_doc_enum_values = [_clean(doc.get(key)) for key in _STRICT_STRUCTURED_OUTCOME_ENUM_FIELDS]
    for val in strict_doc_enum_values:
        if val and (_AMBIGUOUS_STRUCTURED_OUTCOME_PATTERN.search(val) or val in _EXPLICIT_UNKNOWN_OUTCOME_ENUM):
            needs_semantics = True

    for cond_val in (
        _clean(doc.get("discharge_condition")),
        _clean(doc.get("discharge_sympton_condition")),
        resolved_condition,
    ):
        if not cond_val:
            continue
        if cond_val in _EXPLICIT_UNKNOWN_OUTCOME_ENUM or _AMBIGUOUS_CONDITION_NARRATIVE_PATTERN.search(cond_val):
            needs_semantics = True

    if resolved_order and (
        resolved_order in _EXPLICIT_UNKNOWN_OUTCOME_ENUM
        or _AMBIGUOUS_NARRATIVE_OUTCOME_PATTERN.search(resolved_order)
    ):
        needs_semantics = True

    has_authoritative_structured_alive = any(
        _clean(src.get(field)) in _AUTHORITATIVE_STRUCTURED_ALIVE_OUTCOMES
        for src in (reg, doc)
        for field in _AUTHORITATIVE_STRUCTURED_ALIVE_FIELDS
    )

    all_doc_texts = (
        *doc_outcome_values,
        resolved_condition,
        resolved_order,
        record_content,
        treatment_course,
    )
    if any(marker in text for text in all_doc_texts if text for marker in _DEATH_MENTION_MARKERS):
        needs_semantics = True
    if any(
        text and (
            _SOFT_DEATH_NARRATIVE_PATTERN.search(text)
            or _AMBIGUOUS_NARRATIVE_OUTCOME_PATTERN.search(text)
            or _AMBIGUOUS_CONDITION_NARRATIVE_PATTERN.search(text)
        )
        for text in (resolved_condition, resolved_order, record_content, treatment_course)
    ):
        needs_semantics = True

    # 3. 仅权威结构化存活转归（且未触发任何语义复核需求）允许零调用快路径；
    #    其余一律路由至四规则共享的受控 LLM 语义核验。
    if has_authoritative_structured_alive and not needs_semantics:
        return "fast_pass"
    return "needs_semantics"


def inspect_ordinary_discharge_refs(
    snapshot: Luxian0609EvidenceSnapshot, materials: Luxian0609EvidenceMaterialStore,
) -> OrdinaryDischargeRefCheck:
    """校验同次住院、时间一致且具备明确存活出院证据的普通出院终末文书。

    安全边界：
    - 存在出院记录、存在出院时间、死亡表为空均不得单独推定存活；
    - 结构化 discharge_condition / discharge_order 为空时，仅允许读取正文唯一显式「出院情况」「出院医嘱/出院带药」栏目；
    - 仅在客户提交副本或 cdm-auto-v1 真实可读范围内，且无任何死亡/歧义/跨就诊/时间冲突时返回窄证据引用。
    """
    from .extended_document.discharge_documentation import discharge_narrative_issue
    from ..material_review import submitted_sample_has_sources

    empty = OrdinaryDischargeRefCheck(())
    if _death_sources_have_blocker(snapshot, materials):
        return empty
    try:
        registrations = materials.document_rows("inpat_registration", snapshot=snapshot)
        discharges = materials.document_rows("discharge_record", snapshot=snapshot)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return empty
    if len(registrations) > 1:
        return empty
    selected_discharge = _select_ordinary_discharge_row(discharges)
    if selected_discharge is None:
        return empty

    submitted_ok = submitted_sample_has_sources(
        "admission_record", "discharge_record", "inpat_registration"
    )
    observations = getattr(snapshot, "observations", None)
    obs_by_key = {obs.source_key: obs for obs in observations} if observations is not None else {}

    if len(registrations) == 1:
        reg_ref: str | None = registrations[0][0]
        reg: Mapping[str, Any] = registrations[0][1]
        reg_obs = obs_by_key.get("inpat_registration")
        if reg_obs is not None and (
            reg_obs.query_state is not QueryStatus.AVAILABLE
            or reg_obs.completeness is not SourceCompleteness.COMPLETE
        ):
            return empty
        reg_scope = _safe_source_scope(materials, "inpat_registration")
        if reg_scope is not None and reg_scope.get("status") not in AFFIRMATIVE_SCOPE_STATES:
            return empty
    else:
        reg_obs = obs_by_key.get("inpat_registration")
        if reg_obs is not None:
            if (
                reg_obs.query_state is not QueryStatus.EMPTY
                or reg_obs.completeness is SourceCompleteness.TRUNCATED
            ):
                return empty
            if submitted_ok and reg_obs.completeness is not SourceCompleteness.COMPLETE:
                return empty
        reg_scope = _safe_source_scope(materials, "inpat_registration")
        if reg_scope is not None and reg_scope.get("status") in {
            "table_missing",
            "columns_missing",
            "unavailable",
            "error",
        }:
            return empty
        reg_ref = None
        reg = {}

    dis_obs = obs_by_key.get("discharge_record")
    if dis_obs is not None and (
        dis_obs.query_state is not QueryStatus.AVAILABLE
        or dis_obs.completeness is not SourceCompleteness.COMPLETE
    ):
        return empty
    dis_scope = _safe_source_scope(materials, "discharge_record")
    if dis_scope is not None and dis_scope.get("status") not in AFFIRMATIVE_SCOPE_STATES:
        return empty

    doc_ref, doc = selected_discharge
    resolved_condition, resolved_order, has_dup_condition = _resolve_discharge_condition_and_order(doc)
    has_substantive_discharge_text = any(
        _clean(doc.get(k))
        for k in ("record_content", "treatment_course", "discharge_condition", "discharge_sympton_condition")
    )
    if (
        (reg_ref is not None and affirmative_row_validity_issue(reg, source_key="inpat_registration"))
        or affirmative_row_validity_issue(doc, source_key="discharge_record")
        or discharge_narrative_issue((doc,))
        or not _is_valid_ordinary_discharge_title(_clean(doc.get("document_title")))
        or not has_substantive_discharge_text
        or has_dup_condition
    ):
        return empty

    # 缺少显式“出院情况”或出院医嘱为空/模板时：绝不允许走零调用快路径，
    # 但允许路由至受控 LLM 全文核验（由模型结合合法全文判断是否真实记载存活出院，且严禁仅凭出院医嘱判存活）。
    incomplete_for_fast_pass = (
        (not resolved_condition)
        or is_empty_template_discharge_order(resolved_order)
    )

    outcome_safety = _evaluate_ordinary_discharge_outcome_safety(
        doc,
        reg,
        resolved_condition=resolved_condition,
        resolved_order=resolved_order,
    )
    if outcome_safety == "reject":
        return empty
    if incomplete_for_fast_pass and outcome_safety == "fast_pass":
        outcome_safety = "needs_semantics"

    admission = parse_authoritative_datetime(reg.get("admission_datetime") or reg.get("admission_time"))
    end = parse_authoritative_datetime(reg.get("discharge_datetime") or reg.get("discharge_time"))
    documented = parse_authoritative_datetime(doc.get("discharge_time") or doc.get("discharge_datetime"))
    frozen = parse_authoritative_datetime(snapshot.created_at)

    # 校验同一行内的成对时间列（datetime / time）不得互相冲突或含不可解析脏值。
    if any(
        _clean(source.get(key)) and parse_authoritative_datetime(source[key]) != expected
        for source, keys, expected in (
            (reg, ("admission_datetime", "admission_time"), admission),
            (reg, ("discharge_datetime", "discharge_time"), end),
            (doc, ("discharge_datetime", "discharge_time"), documented),
        )
        if expected is not None
        for key in keys
    ):
        return empty
    for raw_key in ("admission_datetime", "admission_time", "discharge_datetime", "discharge_time"):
        if _clean(reg.get(raw_key)) and parse_authoritative_datetime(reg[raw_key]) is None:
            return empty

    # 若 discharge_record 仅有明确 discharge_date 而无具体时分（discharge_time/discharge_datetime 为空或纯日期），
    # 允许在身份可靠、死亡表健康为空且正文完整无死亡冲突时进入受控 LLM 存活核验（绝不走快路径）。
    documented_date: date | None = None
    if documented is None:
        parsed_doc_dates: set[date] = set()
        for key in ("discharge_time", "discharge_datetime", "discharge_date"):
            raw_val = _clean(doc.get(key))
            if not raw_val:
                continue
            parsed_d = parse_authoritative_date(raw_val)
            if parsed_d is None:
                return empty
            parsed_doc_dates.add(parsed_d)
        if len(parsed_doc_dates) > 1:
            return empty
        if len(parsed_doc_dates) == 1:
            if not _clean(doc.get("document_id")):
                return empty
            documented_date = next(iter(parsed_doc_dates))
            if outcome_safety == "fast_pass":
                outcome_safety = "needs_semantics"

    participating_rows: list[Mapping[str, Any]] = [doc]
    if reg_ref is not None:
        participating_rows.append(reg)

    # 登记表缺行或仅登记基本信息（无时间）时，改用同次住院有效入院记录与出院记录构成正向证据；
    # 保留登记中的任何冲突或不可解析时间，不以正文关键词推算时间。
    extra_refs: tuple[str, ...] = ()
    if (documented is not None or documented_date is not None) and not any(_clean(reg.get(k)) for k in (
        "admission_datetime", "admission_time", "discharge_datetime", "discharge_time",
    )):
        if not submitted_ok and not _cdm_auto_ordinary_discharge_sources_ready(
            snapshot, materials, require_registration=(reg_ref is not None)
        ):
            return empty
        if reg_ref is None and not _clean(doc.get("document_id")):
            return empty
        try:
            admissions = materials.document_rows("admission_record", snapshot=snapshot)
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return empty
        if len(admissions) != 1:
            return empty
        ref, row = admissions[0]
        if not _clean(row.get("document_id")) or affirmative_row_validity_issue(row, source_key="admission_record"):
            return empty
        admission = parse_authoritative_datetime(row.get("admission_datetime") or row.get("admission_time"))
        if not admission or not frozen or any(
            _clean(source.get(key)) and parse_authoritative_datetime(source[key]) != expected
            for source, keys, expected in (
                (row, ("admission_datetime", "admission_time"), admission),
                (doc, ("discharge_datetime", "discharge_time"), documented),
            )
            if expected is not None
            for key in keys
        ):
            return empty
        participating_rows.append(row)
        end = documented
        extra_refs = (ref,)
    elif reg_ref is not None and hasattr(materials, "has_source") and materials.has_source("admission_record"):
        # 登记表已提供起止时间时，若同快照亦存在入院记录，交叉校验无跨就诊或入院时间冲突。
        adm_obs = obs_by_key.get("admission_record")
        if adm_obs is not None and adm_obs.completeness is SourceCompleteness.TRUNCATED:
            return empty
        try:
            adm_rows = tuple(materials.rows("admission_record"))
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return empty
        valid_adm_rows = tuple(
            r for r in adm_rows if not affirmative_row_validity_issue(r, source_key="admission_record")
        )
        if _has_visit_identity_mismatch(snapshot, (*participating_rows, *valid_adm_rows)):
            return empty
        other_adm_times = _exact_admission_datetimes(valid_adm_rows)
        # 允许登记表与入院记录间因系统落库产生的同日/分钟级微小时间差（<=24h，与出院时间容差对称），超24h视为明确冲突。
        if (
            admission is not None
            and other_adm_times
            and any(abs((t - admission).total_seconds()) > 86400 for t in other_adm_times)
        ):
            return empty

    if _has_visit_identity_mismatch(snapshot, participating_rows):
        return empty
    if documented is not None:
        if not admission or not end or end < admission or documented < admission:
            return empty
        # 允许登记表与出院记录间因系统落库产生的同日/分钟级微小时间差（<=24h），超24h视为明确冲突。
        if abs((documented - end).total_seconds()) > 86400:
            return empty
        if frozen and (end > frozen or documented > frozen):
            return empty
        expected_discharge_date = documented.date()
    elif documented_date is not None:
        if not admission or documented_date < admission.date():
            return empty
        if end is not None:
            if end < admission or abs((documented_date - end.date()).days) > 1:
                return empty
            if frozen and end > frozen:
                return empty
        elif reg_ref is not None and any(
            _clean(reg.get(k)) for k in ("admission_datetime", "admission_time")
        ):
            # 登记表已录入入院时间但无出院时间（可能在院），不可仅凭纯日期出院记录认定已离院。
            return empty
        if frozen and documented_date > frozen.date():
            return empty
        expected_discharge_date = documented_date
    else:
        return empty
    if _clean(doc.get("admission_date")) and parse_authoritative_date(doc["admission_date"]) != admission.date():
        return empty
    if _clean(doc.get("discharge_date")) and parse_authoritative_date(doc["discharge_date"]) != expected_discharge_date:
        return empty

    refs = (reg_ref, doc_ref, *extra_refs) if reg_ref is not None else (doc_ref, *extra_refs)
    return OrdinaryDischargeRefCheck(
        refs=refs,
        needs_alive_semantics=(outcome_safety == "needs_semantics"),
        discharge_row=doc,
    )


def ordinary_discharge_refs(
    snapshot: Luxian0609EvidenceSnapshot, materials: Luxian0609EvidenceMaterialStore,
) -> tuple[str, ...]:
    """仅认可同次住院、时间一致的普通出院终末文书。空死亡表或登记状态本身不能替代文书。"""
    check = inspect_ordinary_discharge_refs(snapshot, materials)
    return check.refs if check.refs and not check.needs_alive_semantics else ()


def evaluate_affirmative_death_exclusion(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    registration_rows: Sequence[Mapping[str, Any]],
    discharge_rows: Sequence[Mapping[str, Any]],
    death_times_from_body: Any,
    is_ghost_death_row: Any,
) -> AffirmativeDeathExclusionCheck:
    """统一核验死亡正向排除证据：文书有效性、死亡时间与入院时间关系及出院转归冲突。"""
    try:
        records = materials.document_rows("death_record", snapshot=snapshot)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return AffirmativeDeathExclusionCheck((), False, False, False)

    non_ghost_records = tuple(
        (ref, row) for ref, row in records if not is_ghost_death_row(row)
    )
    if not non_ghost_records:
        return AffirmativeDeathExclusionCheck((), False, False, False)

    death_rows = tuple(row for _, row in non_ghost_records)
    if has_conflicting_duplicate_identity(death_rows):
        return AffirmativeDeathExclusionCheck((), True, False, False)

    dates: set[date] = set()
    times: set[datetime] = set()
    proof: list[str] = []
    unparseable = False
    invalid_identity = False

    for ref, row in (*non_ghost_records, *(("", row) for row in registration_rows)):
        if ref:
            if affirmative_row_validity_issue(row, source_key="death_record"):
                invalid_identity = True
                continue
        row_times: list[datetime] = []
        row_dates: list[date] = []
        for field in ("death_datetime", "death_time"):
            value = row.get(field)
            if not _clean(value):
                continue
            if (moment := parse_authoritative_datetime(value)) is not None:
                row_times.append(moment)
            elif (day := parse_authoritative_date(value)) is not None:
                row_dates.append(day)
            else:
                unparseable = True
        if ref:
            row_times.extend(
                moment
                for value in death_times_from_body(row)
                if (moment := parse_authoritative_datetime(value)) is not None
            )
        times.update(row_times)
        dates.update((*row_dates, *(moment.date() for moment in row_times)))
        if ref and (row_times or row_dates) and ref in snapshot.document_refs:
            proof.append(ref)

    time_conflict = len(dates) > 1 or len(times) > 1
    if not time_conflict and (times or dates):
        admission_times, admission_dates = _collect_admission_bounds(
            registration_rows=registration_rows,
            death_rows=death_rows,
            discharge_rows=discharge_rows,
            materials=materials,
            snapshot=snapshot,
        )
        if any(
            death_dt < admission_dt
            for death_dt in times
            for admission_dt in admission_times
        ) or any(
            death_day < admission_day
            for death_day in dates
            for admission_day in admission_dates
        ):
            time_conflict = True

    if time_conflict or unparseable or invalid_identity or not proof or len(proof) > 128:
        return AffirmativeDeathExclusionCheck(
            (),
            time_conflict,
            False,
            False,
            invalid_identity=invalid_identity,
        )

    reg_conflict = any(
        _registration_row_conflicts_with_death(row) for row in registration_rows
    )
    discharge_conflict = any(
        _discharge_row_conflicts_with_death(row) for row in discharge_rows
    )
    outcome_conflict = reg_conflict or discharge_conflict
    unique_proof = tuple(dict.fromkeys(proof))
    return AffirmativeDeathExclusionCheck(
        proof_refs=() if outcome_conflict else unique_proof,
        time_conflict=False,
        outcome_conflict=outcome_conflict,
        discharge_record_conflict=discharge_conflict,
        registration_conflict=reg_conflict,
        candidate_proof_refs=unique_proof,
    )

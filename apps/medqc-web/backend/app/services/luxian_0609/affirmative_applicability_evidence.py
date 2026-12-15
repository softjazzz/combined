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


_DEATH_OUTCOMES = frozenset({"死亡", "死亡出院", "已故", "去世", "病故", "death", "deceased"})
_NEUTRAL_PATIENT_LIFECYCLE_STATUSES = frozenset({"已出院", "出院", "离院", "出院结算"})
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


def inspect_ordinary_discharge_refs(
    snapshot: Luxian0609EvidenceSnapshot, materials: Luxian0609EvidenceMaterialStore,
) -> OrdinaryDischargeRefCheck:
    """校验同次住院、时间一致的普通出院终末文书，并区分快路径与需语义核验的死亡字样。

    空死亡表或登记状态本身不能替代文书；仅在客户提交副本的登记表为完整空表且无读取错误时，
    允许以同次住院有效入院记录与出院记录构成正向普通出院证据。
    """
    from .extended_document.discharge_documentation import discharge_narrative_issue

    empty = OrdinaryDischargeRefCheck(())
    try:
        registrations = materials.document_rows("inpat_registration", snapshot=snapshot)
        discharges = materials.document_rows("discharge_record", snapshot=snapshot)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return empty
    if len(registrations) > 1 or len(discharges) != 1:
        return empty

    if len(registrations) == 1:
        reg_ref: str | None = registrations[0][0]
        reg: Mapping[str, Any] = registrations[0][1]
    else:
        observations = getattr(snapshot, "observations", None)
        if observations is not None:
            reg_obs = next(
                (obs for obs in observations if obs.source_key == "inpat_registration"),
                None,
            )
            if reg_obs is not None and (
                reg_obs.query_state is not QueryStatus.EMPTY
                or reg_obs.completeness is not SourceCompleteness.COMPLETE
            ):
                return empty
        reg_scope = (
            materials.scope("inpat_registration")
            if hasattr(materials, "scope")
            else None
        )
        if reg_scope is not None and reg_scope.get("status") in {
            "table_missing",
            "columns_missing",
        }:
            return empty
        reg_ref = None
        reg = {}

    doc_ref, doc = discharges[0]
    if (
        (reg_ref is not None and affirmative_row_validity_issue(reg, source_key="inpat_registration"))
        or affirmative_row_validity_issue(doc, source_key="discharge_record")
        or discharge_narrative_issue((doc,))
        or _clean(doc.get("document_title")) not in {"出院记录", "出院小结"}
        or not _clean(doc.get("discharge_condition"))
        or is_empty_template_discharge_order(doc.get("discharge_order"))
        or _is_explicit_death_outcome(_clean(doc.get("discharge_condition")))
        or _is_explicit_death_outcome(_clean(doc.get("condition_transform")))
        or any(_clean(reg.get(key)) for key in ("death_datetime", "death_time"))
        or any(_is_explicit_death_outcome(_clean(reg.get(key))) for key in ("patient_status", "discharge_type", "discharge_status"))
    ):
        return empty

    admission = parse_authoritative_datetime(reg.get("admission_datetime") or reg.get("admission_time"))
    end = parse_authoritative_datetime(reg.get("discharge_datetime") or reg.get("discharge_time"))
    documented = parse_authoritative_datetime(doc.get("discharge_time") or doc.get("discharge_datetime"))
    frozen = parse_authoritative_datetime(snapshot.created_at)
    # 客户验证副本可能仅登记性别年龄，或缺少登记表行。改用同次住院的原始入院/出院文书，
    # 保留登记中的任何冲突或不可解析时间，不以正文关键词推算时间。
    extra_refs: tuple[str, ...] = ()
    if documented and not any(_clean(reg.get(k)) for k in (
        "admission_datetime", "admission_time", "discharge_datetime", "discharge_time",
    )):
        from ..material_review import submitted_sample_has_sources
        if not submitted_sample_has_sources("admission_record", "discharge_record", "inpat_registration"):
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
            ) for key in keys
        ):
            return empty
        end = documented
        extra_refs = (ref,)
    if not admission or not end or end < admission or documented != end or (frozen and end > frozen):
        return empty
    for key, expected in (("admission_date", admission), ("discharge_date", end)):
        if _clean(doc.get(key)) and parse_authoritative_date(doc[key]) != expected.date():
            return empty

    refs = (reg_ref, doc_ref, *extra_refs) if reg_ref is not None else (doc_ref, *extra_refs)
    has_death_mention = any(
        marker in _clean(doc.get(key))
        for key in ("discharge_condition", "discharge_order", "record_content")
        for marker in ("死亡", "病故", "去世")
    )
    return OrdinaryDischargeRefCheck(
        refs=refs,
        needs_alive_semantics=has_death_mention,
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

"""请求级恶性肿瘤事实解析：确定性门控后最多一次受控语义分类。"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field, replace
import json
import logging
import math
import re
from typing import Any, Mapping, Protocol, Sequence

from .llm_prompt_privacy import luxian_0609_llm_call_failure_reason
from .llm_prompt_privacy import describe_luxian_0609_llm_parse_failure
from .structured_output import (
    structured_output_kwargs,
    supports_strict_json_schema,
    unwrap_complete_json_fence,
)
from .cache_document_source_adapter import explicit_sections, is_homepage_diagnosis
from .positive_evidence_admission import (
    document_content_integrity_issue,
    document_validity_issue,
)

logger = logging.getLogger(__name__)


SCHEMA_VERSION = "lx0609_malignancy_v1"
# 32条诊断的逐条受控结果在真实 qwen3.7-flash 响应中超过1024 Token；
# 2048仍是固定上限，且禁止长度重试，避免一次病例被二次调用。
MAX_COMPLETION_TOKENS = 2048
_ALLOWED_ITEM_STATES = frozenset(
    {"explicit_malignant", "explicit_nonmalignant", "uncertain"}
)
_MALIGNANT_CODE = re.compile(r"^C\d{2}(?:[.A-Z0-9-]*)$")
_UNCERTAIN_NEOPLASM_CODE = re.compile(r"^D(?:0[0-9]|3[7-9]|4[0-8])")
# 用户口径（2026-10-19）：“肿瘤性/肿瘤相关”只修饰贫血、发热等表现，且未写明具体恶性肿瘤时
# 不算明确恶性（如“肿瘤性贫血”而骨髓活检证据不充分）。
_TUMOR_MODIFIER_ONLY = re.compile(r"肿瘤(?:性|相关性?)")
_EXPLICIT_MALIGNANT_TERM = re.compile(r"癌|恶性|肉瘤|淋巴瘤|白血病|骨髓瘤|母细胞瘤|黑色素瘤|间皮瘤|转移")
_EARLY_STAGE_DIAGNOSIS_TYPES = frozenset({"入院诊断", "初步诊断", "门诊诊断", "急诊诊断", "术前诊断"})


def _prefer_final_discharge_diagnosis_rows(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    """已出院病例存在可读「出院诊断」时，优先采用终末出院诊断，排除已被覆盖的早期入院/初步诊断行。"""
    has_readable_discharge_diag = any(
        "出院" in _clean(row.get("diagnosis_type"))
        and bool(
            _clean(row.get("diagnosis_name") or row.get("diagnosis"))
            or _clean(row.get("diagnosis_code") or row.get("icd_code"))
        )
        for row in rows
    )
    if not has_readable_discharge_diag:
        return tuple(rows)
    filtered = tuple(
        row
        for row in rows
        if _clean(row.get("diagnosis_type")) not in _EARLY_STAGE_DIAGNOSIS_TYPES
    )
    return filtered or tuple(rows)


def _tumor_modifier_only(name: str) -> bool:
    return bool(_TUMOR_MODIFIER_ONLY.search(name)) and not _EXPLICIT_MALIGNANT_TERM.search(name)


class MalignancyLLMClient(Protocol):
    async def generate(
        self,
        prompt: str,
        *,
        max_completion_tokens: int | None = None,
        allow_length_retry: bool = True,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class MalignancySource:
    source_key: str
    state: str
    rows: tuple[Mapping[str, Any], ...] = ()
    required_for_absence: bool = True


@dataclass(frozen=True)
class MalignancyResolution:
    state: str
    reason_code: str
    uncertain_rows: tuple[tuple[str, Mapping[str, Any]], ...] = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class MalignancyUsage:
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0


@dataclass
class _ResolutionSlot:
    sources: tuple[MalignancySource, ...]
    task: asyncio.Task[tuple[MalignancyResolution, MalignancyUsage]] | None = None
    resolution: MalignancyResolution | None = None
    usage: MalignancyUsage = field(default_factory=MalignancyUsage)
    claimed: bool = False
    waiters: int = 0


@dataclass(frozen=True)
class _DiagnosisItem:
    ref: str
    source_kind: str
    name: str
    code: str
    source_key: str = ""
    source_row: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def build_malignancy_sources(
    *,
    diagnosis_state: str,
    diagnosis_rows: Sequence[Mapping[str, Any]],
    pathology_state: str,
    pathology_rows: Sequence[Mapping[str, Any]],
    diagnosis_source_key: str = "diagnosis",
) -> tuple[MalignancySource, ...]:
    """诊断是完整阴性结论的必需来源；病理仅作为可选阳性证据。"""

    retained_rows = tuple(row for row in diagnosis_rows if not is_homepage_diagnosis(row))
    if diagnosis_rows and not retained_rows and diagnosis_state in {"present", "available"}:
        diagnosis_state = "unavailable"
    sources = [
        MalignancySource(diagnosis_source_key, diagnosis_state, retained_rows, True)
    ]
    meaningful_pathology_rows = tuple(
        row
        for row in pathology_rows
        if not document_validity_issue(row)
        and _clean(row.get("diagnosis") or row.get("pathology_diagnosis"))
        not in {"", "病理诊断资料", "病理诊断资料。"}
    )
    if pathology_state in {"available", "present"} and meaningful_pathology_rows:
        sources.append(
            MalignancySource(
                "pathology_exam_report",
                pathology_state,
                meaningful_pathology_rows,
                False,
            )
        )
    return tuple(sources)


def resolve_malignancy_visit_stage(
    *,
    horizon_state: str,
    horizon_rows: Sequence[Mapping[str, Any]],
    discharge_record_state: str,
) -> str:
    """仅按权威出院时点和正式出院记录确定本次住院阶段。"""

    if horizon_state == "error" or discharge_record_state == "error":
        return "technical_error"
    if horizon_state in {"unavailable", "truncated", "missing"}:
        return "unknown"
    if any(
        _clean(row.get("discharge_datetime") or row.get("discharge_time"))
        for row in horizon_rows
    ) or discharge_record_state in {"present", "available"}:
        return "discharged"
    return "inpatient"


_DISCHARGE_DIAGNOSIS_NUMBERED_RE = re.compile(
    r"(?:^|[\n\r；;，,。]|\s|(?<=[\u4e00-\u9fff）)]))\s*(?P<number>[1-9]\d{0,2})\s*[、.．)](?!\d)\s*"
)


def _split_formal_discharge_diagnosis_items(text: str) -> tuple[tuple[str | None, str], ...]:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ()
    positions = list(_DISCHARGE_DIAGNOSIS_NUMBERED_RE.finditer(cleaned))
    if positions and not cleaned[: positions[0].start()].strip(" ：:"):
        items: list[tuple[str | None, str]] = []
        for idx, match in enumerate(positions):
            seg = cleaned[
                match.end() : positions[idx + 1].start() if idx + 1 < len(positions) else None
            ].strip(" \t\r\n；;。，,")
            if seg:
                items.append((match.group("number"), seg))
        if items:
            return tuple(items)
    parts = [
        part.strip(" \t\r\n；;。，,")
        for part in re.split(r"[\r\n；;]+", cleaned)
        if part.strip(" \t\r\n；;。，,")
    ]
    return tuple((None, part) for part in parts)


def _discharge_rows_from_active_snapshot() -> tuple[Mapping[str, Any], ...]:
    from .. import case_material_snapshot

    active = case_material_snapshot.current()
    if not isinstance(active, Mapping):
        return ()
    auto_mat = active.get("automatic_material")
    if isinstance(auto_mat, Mapping):
        sources = auto_mat.get("sources")
        if isinstance(sources, Mapping):
            dis_scope = sources.get("discharge_record")
            if isinstance(dis_scope, Mapping):
                status = _clean(dis_scope.get("status")).lower()
                if status in {
                    "error",
                    "query_error",
                    "timeout",
                    "permission_denied",
                    "unavailable",
                    "truncated",
                    "table_missing",
                    "columns_missing",
                } or dis_scope.get("truncated") is True:
                    return ()
    tables = active.get("tables")
    if not isinstance(tables, Mapping):
        return ()
    raw_dis = tables.get("discharge_record")
    if not isinstance(raw_dis, Sequence) or isinstance(raw_dis, (str, bytes)):
        return ()
    return tuple(row for row in raw_dis if isinstance(row, Mapping))


def _extract_formal_discharge_diagnoses_from_body(
    discharge_rows: Sequence[Mapping[str, Any]],
) -> tuple[tuple[Mapping[str, Any], ...], bool]:
    """仅从有效、未截断的出院记录正文正式「出院诊断」栏目受控回退提取诊断。

    返回 (extracted_rows, has_conflict)：
    - 严禁以「入院诊断」「初步诊断」「门诊诊断」「死亡诊断」替代正式「出院诊断」；
    - 存在截断、held/version_review、重号内容冲突时拒绝回退；
    - 同一出院记录出现多处内容不一致的「出院诊断」或跨出院记录出院诊断冲突时返回 has_conflict=True，
      由上游保留 malignancy_semantics_uncertain（S05 需人工复核）。
    """
    if not discharge_rows:
        return (), False
    seen_by_doc_id: dict[str, dict[str, Any]] = {}
    valid_rows: list[Mapping[str, Any]] = []
    for row in discharge_rows:
        if not isinstance(row, Mapping):
            return (), False
        if row.get("validation_material_state") in {"held", "version_review"}:
            return (), False
        if document_content_integrity_issue(row, texts=(row.get("record_content"),)):
            return (), False
        if document_validity_issue(row):
            continue
        doc_id = _clean(row.get("document_id") or row.get("id"))
        normalized = dict(row)
        if doc_id:
            prev = seen_by_doc_id.get(doc_id)
            if prev is not None:
                if prev != normalized:
                    return (), False
                continue
            seen_by_doc_id[doc_id] = normalized
        valid_rows.append(row)

    if not valid_rows:
        return (), False

    per_doc_items: list[tuple[tuple[str | None, str], ...]] = []
    extracted: list[dict[str, Any]] = []
    for row in valid_rows:
        body = row.get("record_content")
        if not isinstance(body, str) or not body.strip():
            continue
        formal_sections = [
            _clean(text)
            for label, text in explicit_sections(body)
            if label == "出院诊断" and _clean(text)
        ]
        if not formal_sections:
            continue
        distinct_sections = tuple(dict.fromkeys(formal_sections))
        if len(distinct_sections) > 1:
            return (), True
        items = _split_formal_discharge_diagnosis_items(distinct_sections[0])
        if not items:
            continue
        per_doc_items.append(items)
        doc_id = _clean(row.get("document_id") or row.get("id"))
        for number, name in items:
            extracted.append(
                {
                    **({"document_id": doc_id} if doc_id else {}),
                    "diagnosis_type": "出院诊断",
                    "diagnosis_name": name,
                    **({"diagnosis_no": number} if number is not None else {}),
                    "source_table": "discharge_record",
                    "source_field": "record_content",
                    "source_section": "出院诊断",
                }
            )

    if len(per_doc_items) > 1:
        normalized_sets = {
            frozenset(_clean(name) for _, name in items if _clean(name))
            for items in per_doc_items
        }
        if len(normalized_sets) > 1:
            return (), True

    return tuple(extracted), False


def build_stage_malignancy_sources(
    *,
    visit_stage: str,
    admission_state: str,
    admission_rows: Sequence[Mapping[str, Any]],
    diagnosis_state: str,
    diagnosis_rows: Sequence[Mapping[str, Any]],
    discharge_diagnosis_state: str,
    discharge_diagnosis_rows: Sequence[Mapping[str, Any]],
    pathology_state: str,
    pathology_rows: Sequence[Mapping[str, Any]],
    discharge_record_state: str = "",
    discharge_record_rows: Sequence[Mapping[str, Any]] = (),
) -> tuple[MalignancySource, ...]:
    """按病历阶段选择唯一阴性诊断链；病理只提供明确阳性证据。"""

    if visit_stage == "inpatient":
        return build_malignancy_sources(
            diagnosis_source_key="admission_record_diagnosis",
            diagnosis_state=admission_state,
            diagnosis_rows=admission_rows,
            pathology_state=pathology_state,
            pathology_rows=pathology_rows,
        )
    if visit_stage != "discharged":
        raise ValueError("malignancy diagnosis source requires known visit stage")

    def original_candidate(source, state, rows):
        retained = tuple(row for row in rows if not is_homepage_diagnosis(row))
        retained = _prefer_final_discharge_diagnosis_rows(retained)
        return (source, "unavailable" if rows and not retained and state in {"present", "available"} else state, retained)

    diagnosis_candidates = (
        original_candidate("diagnosis", diagnosis_state, diagnosis_rows),
        original_candidate("discharge_record_diagnosis", discharge_diagnosis_state, discharge_diagnosis_rows),
    )
    selected_structured = next(
        (
            (source, state, rows)
            for source, state, rows in diagnosis_candidates
            if state in {"present", "available"} and rows
        ),
        None,
    )
    if selected_structured is not None:
        selected_source, selected_state, selected_rows = selected_structured
        return build_malignancy_sources(
            diagnosis_source_key=selected_source,
            diagnosis_state=selected_state,
            diagnosis_rows=selected_rows,
            pathology_state=pathology_state,
            pathology_rows=pathology_rows,
        )

    # 结构化诊断表存在真实查询错误或截断时不得回退正文掩盖故障。
    has_blocking_structured_issue = any(
        state in {"error", "truncated"} for _, state, _ in diagnosis_candidates
    )
    if not has_blocking_structured_issue:
        candidate_discharge_rows: tuple[Mapping[str, Any], ...] = ()
        if discharge_record_rows and discharge_record_state not in {
            "error",
            "truncated",
            "unavailable",
            "missing",
        }:
            candidate_discharge_rows = tuple(discharge_record_rows)
        elif not discharge_record_state:
            candidate_discharge_rows = _discharge_rows_from_active_snapshot()

        if candidate_discharge_rows:
            fallback_rows, has_conflict = _extract_formal_discharge_diagnoses_from_body(
                candidate_discharge_rows
            )
            if has_conflict:
                return build_malignancy_sources(
                    diagnosis_source_key="discharge_record",
                    diagnosis_state="available",
                    diagnosis_rows=(
                        {
                            "_discharge_diagnosis_conflict": True,
                            "diagnosis_type": "出院诊断",
                            "diagnosis_name": "出院诊断存在冲突",
                        },
                    ),
                    pathology_state=pathology_state,
                    pathology_rows=pathology_rows,
                )
            if fallback_rows:
                return build_malignancy_sources(
                    diagnosis_source_key="discharge_record",
                    diagnosis_state="available",
                    diagnosis_rows=fallback_rows,
                    pathology_state=pathology_state,
                    pathology_rows=pathology_rows,
                )

    selected_source, selected_state, selected_rows = next(
        (
            (source, state, rows)
            for source, state, rows in diagnosis_candidates
            if state == "error"
        ),
        next(
            (
                (source, state, rows)
                for source, state, rows in diagnosis_candidates
                if state in {"unavailable", "truncated", "missing"}
            ),
            diagnosis_candidates[0],
        ),
    )
    return build_malignancy_sources(
        diagnosis_source_key=selected_source,
        diagnosis_state=selected_state,
        diagnosis_rows=selected_rows,
        pathology_state=pathology_state,
        pathology_rows=pathology_rows,
    )


def _diagnosis_item(
    row: Mapping[str, Any], *, source_kind: str, index: int, source_key: str = ""
) -> _DiagnosisItem | None:
    name = _clean(
        row.get("diagnosis_name")
        or row.get("diagnosis")
        or row.get("pathology_diagnosis")
    )
    code = _clean(row.get("diagnosis_code") or row.get("icd_code")).upper()
    if not name and not code:
        return None
    prefix = "P" if source_kind == "pathology" else "D"
    return _DiagnosisItem(
        ref=f"{prefix}{index:02d}",
        source_kind=source_kind,
        name=name[:240],
        code=code[:32],
        source_key=source_key,
        source_row=row,
    )


def _strict_usage(response: Mapping[str, Any]) -> MalignancyUsage:
    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        raise ValueError("malignancy usage missing")
    values: list[int] = []
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("malignancy usage invalid")
        values.append(value)
    prompt_tokens, completion_tokens, total_tokens = values
    if total_tokens != prompt_tokens + completion_tokens:
        raise ValueError("malignancy token total mismatch")
    if completion_tokens > MAX_COMPLETION_TOKENS:
        raise ValueError("malignancy completion token limit exceeded")
    api_time = response.get("_api_time", 0.0)
    if (
        isinstance(api_time, bool)
        or not isinstance(api_time, (int, float))
        or not math.isfinite(float(api_time))
        or float(api_time) < 0
    ):
        raise ValueError("malignancy api time invalid")
    return MalignancyUsage(
        llm_call_count=1,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        api_time=float(api_time),
    )


def _response_payload(response: Mapping[str, Any]) -> Mapping[str, Any]:
    try:
        content = response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ValueError("malignancy response missing") from None
    if not isinstance(content, str):
        raise ValueError("malignancy response invalid")
    try:
        payload = json.loads(unwrap_complete_json_fence(content))
    except json.JSONDecodeError:
        raise ValueError("malignancy response invalid") from None
    if not isinstance(payload, Mapping):
        raise ValueError("malignancy response invalid")
    return payload


def _distinct_items(items: Sequence[_DiagnosisItem]) -> tuple[_DiagnosisItem, ...]:
    """同类来源中名称与编码完全相同的诊断只送一次。

    入院/出院诊断常整段重复；逐条重复送入时模型会合并相同诊断，返回条数与输入不符。
    合并只按受控字段精确相等，结果再按同一分组映射回每一行，不改变判定口径。
    """

    seen: dict[tuple[str, str, str], _DiagnosisItem] = {}
    for item in items:
        seen.setdefault((item.source_kind, item.name, item.code), item)
    return tuple(seen.values())


def _expand_resolution(
    resolution: MalignancyResolution, *, items: Sequence[_DiagnosisItem],
) -> MalignancyResolution:
    """把按代表项得到的不确定行展开到所有重复行，保持逐行引用完整。"""

    if not resolution.uncertain_rows:
        return resolution
    uncertain_keys = {
        (item.source_kind, item.name, item.code)
        for item in items
        if any(item.source_row is row for _, row in resolution.uncertain_rows)
    }
    rows = tuple(
        (item.source_key, item.source_row)
        for item in items
        if (item.source_kind, item.name, item.code) in uncertain_keys
    )
    return replace(resolution, uncertain_rows=rows)


def _parse_resolution(
    response: Mapping[str, Any], *, items: Sequence[_DiagnosisItem]
) -> MalignancyResolution:
    payload = _response_payload(response)
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("malignancy schema invalid")
    raw_results = payload.get("results")
    if not isinstance(raw_results, list) or len(raw_results) != len(items):
        raise ValueError("malignancy result count invalid")
    expected_refs = {item.ref for item in items}
    states_by_ref: dict[str, str] = {}
    for raw in raw_results:
        if not isinstance(raw, Mapping) or set(raw) != {"ref", "state"}:
            raise ValueError("malignancy result item invalid")
        ref = raw.get("ref")
        state = raw.get("state")
        if (
            not isinstance(ref, str)
            or ref not in expected_refs
            or ref in states_by_ref
            or state not in _ALLOWED_ITEM_STATES
        ):
            raise ValueError("malignancy result reference invalid")
        states_by_ref[ref] = state
    for item in items:
        if states_by_ref.get(item.ref) == "explicit_malignant" and _tumor_modifier_only(item.name):
            states_by_ref[item.ref] = "uncertain"
    if set(states_by_ref) != expected_refs:
        raise ValueError("malignancy result references incomplete")
    states = set(states_by_ref.values())
    if "explicit_malignant" in states:
        return MalignancyResolution("confirmed", "malignancy_confirmed")
    if "uncertain" in states:
        return MalignancyResolution(
            "unknown", "malignancy_semantics_uncertain",
            tuple((item.source_key, item.source_row) for item in items if states_by_ref[item.ref] == "uncertain"),
        )
    return MalignancyResolution("absent", "malignancy_absent_complete")


def _prompt(items: Sequence[_DiagnosisItem]) -> str:
    safe_items = [
        {
            "ref": item.ref,
            "source_kind": item.source_kind,
            "diagnosis_name": item.name,
            "diagnosis_code": item.code,
        }
        for item in items
    ]
    return (
        "你只负责逐条判断诊断是否明确恶性，不输出质控结论。"
        "不得依据患者身份、坐标或文书编号推断。\n"
        f"schema_version固定为{SCHEMA_VERSION}。每个输入ref必须恰好返回一次，"
        "state只允许explicit_malignant、explicit_nonmalignant、uncertain。"
        "仅当诊断涉及疑似/待排的恶性肿瘤、占位性病变、肿物或恶性性质待定时返回uncertain；"
        "普通症状（如咯血、咳嗽、腹痛）、明确良性病变或良性肿瘤（如息肉、囊肿、结石、增生、骨瘤、脂肪瘤、良性肿瘤、肺结节病）及非肿瘤疾病的待排（如骨折？、感染？）明确不属于恶性肿瘤，必须返回explicit_nonmalignant；"
        "“肿瘤性”“肿瘤相关”只修饰贫血、发热等表现而未写明具体恶性肿瘤时也返回uncertain。\n"
        "只能输出一个JSON对象，禁止输出顶层数组、Markdown、解释或额外字段。"
        "输出结构示例："
        f'{{"schema_version":"{SCHEMA_VERSION}","results":['
        '{"ref":"D01","state":"explicit_nonmalignant"}]}.\n'
        "输入：" + json.dumps(safe_items, ensure_ascii=False, separators=(",", ":"))
    )


def _response_format(items: Sequence[_DiagnosisItem]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "lx0609_malignancy_facts",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["schema_version", "results"],
                "properties": {
                    "schema_version": {"type": "string", "enum": [SCHEMA_VERSION]},
                    "results": {
                        "type": "array",
                        "minItems": len(items),
                        "maxItems": len(items),
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["ref", "state"],
                            "properties": {
                                "ref": {"type": "string", "enum": [item.ref for item in items]},
                                "state": {"type": "string", "enum": sorted(_ALLOWED_ITEM_STATES)},
                            },
                        },
                    },
                },
            },
        },
    }


class MalignancyFactResolver:
    """同一质控请求内仅共享来源范围完全相同的恶性事实。"""

    def __init__(self, llm_client: MalignancyLLMClient | None) -> None:
        self._llm_client = llm_client
        self._slots: list[_ResolutionSlot] = []

    @staticmethod
    def _source_snapshot(
        sources: Sequence[MalignancySource],
    ) -> tuple[MalignancySource, ...]:
        return tuple(
            MalignancySource(
                source.source_key,
                "available" if source.state in {"available", "present"} else source.state,
                tuple(deepcopy(dict(row)) for row in source.rows),
                source.required_for_absence,
            )
            for source in sources
        )

    async def resolve(
        self, sources: Sequence[MalignancySource]
    ) -> MalignancyResolution:
        frozen_sources = self._source_snapshot(sources)
        slot = next((item for item in self._slots if item.sources == frozen_sources), None)
        if slot is None:
            slot = _ResolutionSlot(frozen_sources)
            self._slots.append(slot)
            # 判定证据可带原始行，不能让下游修改证据时改变槽位的来源身份。
            slot.task = asyncio.create_task(self._evaluate(self._source_snapshot(frozen_sources)))
        if slot.resolution is not None:
            return slot.resolution
        assert slot.task is not None
        slot.waiters += 1
        try:
            resolution, usage = await asyncio.shield(slot.task)
            slot.resolution = resolution
            slot.usage = usage
            return resolution
        except asyncio.CancelledError:
            if slot.task.done() and not slot.task.cancelled():
                # 已返回的提供方用量属于本次请求，即使最后一个等待者取消也要保留。
                try:
                    slot.resolution, slot.usage = slot.task.result()
                except Exception:
                    pass
            elif slot.waiters == 1:
                self._slots.remove(slot)
                slot.task.cancel()
                await asyncio.gather(slot.task, return_exceptions=True)
            raise
        finally:
            slot.waiters -= 1

    async def _evaluate(
        self, sources: tuple[MalignancySource, ...]
    ) -> tuple[MalignancyResolution, MalignancyUsage]:
        empty_usage = MalignancyUsage()
        if not sources or any(source.state == "error" for source in sources):
            return MalignancyResolution("technical_error", "malignancy_source_query_error"), empty_usage
        required_source_incomplete = any(
            source.required_for_absence
            and source.state in {"unavailable", "truncated", "missing"}
            for source in sources
        )

        items: list[_DiagnosisItem] = []
        unreadable_row = False
        conflict_rows: list[tuple[str, Mapping[str, Any]]] = []
        diagnosis_index = pathology_index = 0
        for source in sources:
            source_kind = (
                "pathology" if source.source_key == "pathology_exam_report" else "diagnosis"
            )
            for row in source.rows:
                if row.get("_discharge_diagnosis_conflict") is True:
                    conflict_rows.append((source.source_key, row))
                    continue
                if source_kind == "pathology":
                    pathology_index += 1
                    index = pathology_index
                else:
                    diagnosis_index += 1
                    index = diagnosis_index
                item = _diagnosis_item(row, source_kind=source_kind, index=index, source_key=source.source_key)
                if item is None:
                    unreadable_row = True
                else:
                    items.append(item)
        if conflict_rows:
            return MalignancyResolution(
                "unknown", "malignancy_semantics_uncertain", tuple(conflict_rows)
            ), empty_usage
        if not items and required_source_incomplete:
            return MalignancyResolution("unknown", "malignancy_source_unavailable"), empty_usage
        if unreadable_row or not items:
            return MalignancyResolution("unknown", "malignancy_diagnosis_content_missing"), empty_usage
        if any(_MALIGNANT_CODE.fullmatch(item.code) for item in items):
            return MalignancyResolution("confirmed", "malignancy_confirmed_by_code"), empty_usage
        if all(
            item.code
            and not _UNCERTAIN_NEOPLASM_CODE.match(item.code)
            and not item.name
            for item in items
        ):
            resolution = (
                MalignancyResolution("unknown", "malignancy_source_unavailable")
                if required_source_incomplete
                else MalignancyResolution(
                    "absent", "malignancy_absent_by_complete_codes"
                )
            )
            return resolution, empty_usage
        if self._llm_client is None:
            return MalignancyResolution("technical_error", "malignancy_llm_unavailable"), empty_usage
        distinct_items = _distinct_items(items)
        usage = empty_usage
        try:
            # 严格 JSON 协议须关闭 thinking（与其他受控抽取一致）；支持 strict schema 时锁定结构。
            options = structured_output_kwargs(self._llm_client)
            if supports_strict_json_schema(self._llm_client):
                options["response_format"] = _response_format(distinct_items)
            response = await self._llm_client.generate(
                _prompt(distinct_items),
                max_completion_tokens=MAX_COMPLETION_TOKENS,
                allow_length_retry=False,
                **options,
            )
        except Exception as error:
            logger.warning("LX0609 恶性诊断判定调用失败: error_kind=%s", type(error).__name__)
            # 传输失败与输出无效分开报告，避免下游归为执行器异常。
            return MalignancyResolution(
                "technical_error", luxian_0609_llm_call_failure_reason(error, "malignancy_llm_transport_error")
            ), usage
        try:
            usage = _strict_usage(response)
            parsed = _expand_resolution(
                _parse_resolution(response, items=distinct_items), items=items,
            )
            resolution = (
                MalignancyResolution("unknown", "malignancy_source_unavailable")
                if parsed.state == "absent" and required_source_incomplete
                else parsed
            )
        except Exception as error:
            logger.warning(
                "LX0609 恶性诊断判定输出无效: item_count=%s %s",
                len(distinct_items),
                describe_luxian_0609_llm_parse_failure(error, response),
            )
            resolution = MalignancyResolution("technical_error", "malignancy_llm_invalid")
        return resolution, usage

    def claim_usage(
        self, resolution: MalignancyResolution | None = None
    ) -> MalignancyUsage:
        if resolution is None:
            if len(self._slots) != 1 or self._slots[0].resolution is None:
                raise ValueError("malignancy usage requires a resolved source")
            slot = self._slots[0]
        else:
            slot = next(
                (item for item in self._slots if item.resolution is resolution), None
            )
            if slot is None:
                raise ValueError("malignancy resolution does not belong to this request")
        if slot.claimed:
            return MalignancyUsage()
        slot.claimed = True
        return slot.usage

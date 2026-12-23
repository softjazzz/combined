"""单章/划词 AI 局部修改、手工区保护与跨章节用药变更保护。

核心安全边界（PRD V1.1 & Codex V1.1 复核硬约束）：
1. 仅允许 AI 改写 4 个正文键：entry、course、condition、advice；严禁改写 admission_dx、discharge_dx、medication。
2. AC-03 无核心文书保护：本次住院有效核心文书（入院/病程）为空时，仅凭写作指令绝不生成虚构正文。
3. 显式调用千问模型时，医生新输入的 instruction 与 confirmed_supplements 同样通过 privacy.py 三道门禁脱敏与拦截。
4. 计算行内/句级 diff_ops 并检测是否触碰 manual_ranges。
5. 跨章节用药变更保护（affects_medication_confirmation）：修改 advice/medication 恒为 True；
   修改 course/condition/entry 若涉及停药、换药、调量、拒药、带药、药名或频次/途径变动返回 True。
6. 改写后必跑 draft.check_with_timeline 与 verify_supplements_against_output。
"""
from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import inspect
import json
import re
from time import monotonic
from typing import Any, Mapping, Sequence

from fastapi import HTTPException

from ..luxian_0609.llm_prompt_privacy import (
    PatientPrivacyViolation,
    PrivacyIdentityContextError,
    assert_no_known_identity,
)
from ..luxian_0609.privacy_request_scope import luxian_0609_case_identity_scope
from ..luxian_0609.structured_output import unwrap_complete_json_fence
from .draft import TITLES
from .facts import stamp
from .privacy import (
    assert_safe_model_output,
    assert_safe_model_request,
    collect_discharge_identities,
    redact_for_flash_c,
)
from .qwen import QwenModel, _client
from .selector import _SLOT
from .supplements import (
    SupplementCategory,
    classify_and_validate_supplements,
    verify_supplements_against_output,
)

REVISABLE_FIELDS: frozenset[str] = frozenset({"entry", "course", "condition", "advice"})
NON_REVISABLE_FIELDS: frozenset[str] = frozenset({"admission_dx", "discharge_dx", "medication"})

CORE_CLINICAL_DOC_TYPES: frozenset[str] = frozenset({
    "admission_record",
    "first_course_record",
    "daily_course_record",
    "senior_course_record",
    "postsurg_firstcourse_record",
    "summary_record",
})

_PUNCT_SPACE_RE = re.compile(r"[\s，,。；;：:、（）()【】\[\]《》\"'“”‘’\-—·!！?？]+")

# 跨章节用药变更关键词（停药、换药、调量、拒药、带药、处方药名、给药频次/途径）
_MED_CHANGE_KEYWORD_RE = re.compile(
    r"停药|停用|停服|暂停用药|暂缓用药|换药|改用|换用|调量|调整剂量|调整用药|减量|加量|增量|"
    r"加用|加服|联用|续用|续服|继续服药|继续口服|规律服药|自行停药|"
    r"拒药|拒领|拒绝带药|拒绝领药|拒绝服药|拒绝用药|"
    r"出院带药|带药|院外用药|处方|领药|取药|配药|发药|"
    r"(?:\d+(?:\.\d+)?)\s*(?:mg|ml|mL|g|μg|ug|毫克|毫升|克|微克|片|粒|袋|支|单位|IU|U)(?![A-Za-z])|"
    r"(?:每日|每天|一天|一日)[一二两三四1234]次|\b(?:qd|bid|tid|qid|qn|qod|prn|q\d+h)\b|"
    r"口服|外用|静脉滴注|静滴|肌肉注射|肌注|皮下注射|滴眼|舌下含服|雾化吸入|"
    r"阿司匹林|氯吡格雷|替格瑞洛|华法林|利伐沙班|达比加群|美托洛尔|比索洛尔|氨氯地平|硝苯地平|"
    r"缬沙坦|厄贝沙坦|氯沙坦|培哚普利|依那普利|阿托伐他汀|瑞舒伐他汀|二甲双胍|胰岛素|"
    r"奥美拉唑|泮托拉唑|雷贝拉唑|头孢[\u4e00-\u9fff]{1,4}|左氧氟沙星|莫西沙星|美罗培南|阿奇霉素|万古霉素|"
    r"呋塞米|螺内酯|胺碘酮|地高辛|泼尼松|甲泼尼龙|地塞米松|合成药|"
    r"[\u4e00-\u9fff]{2,6}(?:缓释片|控释片|肠溶片|分散片|胶囊|颗粒|注射液|口服液|混悬液|滴眼液|软膏|单抗|替尼|沙坦|普利|地平|洛尔|他汀|拉唑|西林|培南|霉素|沙星|片)",
    re.I,
)

_REVISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {"revised_text": {"type": "string"}},
    "required": ["revised_text"],
}
_REVISION_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "discharge_section_revision",
        "strict": True,
        "schema": _REVISION_SCHEMA,
    },
}


def has_core_clinical_documents(material: Any, draft: Any) -> bool:
    """判断本次住院是否存在至少一份有效在窗的核心临床文书（入院记录/首程/病程/查房/小结）。"""
    verification = (draft.meta or {}).get("verification") if hasattr(draft, "meta") else {}
    doc_index = (verification or {}).get("document_index") or []
    for item in doc_index:
        if not isinstance(item, Mapping):
            continue
        doc_type = str(item.get("document_type") or "").strip()
        excerpt = str(item.get("excerpt") or "").strip()
        if doc_type in CORE_CLINICAL_DOC_TYPES and excerpt:
            return True
    # 兜底检查已通过窗口与有效性筛选的 facts
    for fact in getattr(draft, "facts", ()) or ():
        if isinstance(fact, Mapping):
            doc_type = str(fact.get("document_type") or "").strip()
            quote = str(fact.get("quote") or "").strip()
            if doc_type in CORE_CLINICAL_DOC_TYPES and quote:
                return True
    return False


def compute_diff_ops(old_text: str, new_text: str) -> list[dict[str, Any]]:
    """计算字符级 diff_ops（仅含 equal / delete / insert，带精确区间坐标）。"""
    old_str = str(old_text or "")
    new_str = str(new_text or "")
    matcher = SequenceMatcher(None, old_str, new_str, autojunk=False)
    ops: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            if i2 > i1:
                ops.append({
                    "op": "equal",
                    "old_start": i1,
                    "old_end": i2,
                    "new_start": j1,
                    "new_end": j2,
                    "text": old_str[i1:i2],
                })
        elif tag == "delete":
            ops.append({
                "op": "delete",
                "old_start": i1,
                "old_end": i2,
                "new_start": j1,
                "new_end": j1,
                "text": old_str[i1:i2],
            })
        elif tag == "insert":
            ops.append({
                "op": "insert",
                "old_start": i1,
                "old_end": i1,
                "new_start": j1,
                "new_end": j2,
                "text": new_str[j1:j2],
            })
        elif tag == "replace":
            if i2 > i1:
                ops.append({
                    "op": "delete",
                    "old_start": i1,
                    "old_end": i2,
                    "new_start": j1,
                    "new_end": j1,
                    "text": old_str[i1:i2],
                })
            if j2 > j1:
                ops.append({
                    "op": "insert",
                    "old_start": i2,
                    "old_end": i2,
                    "new_start": j1,
                    "new_end": j2,
                    "text": new_str[j1:j2],
                })
    return ops


def detect_touched_manual_ranges(
    diff_ops: Sequence[Mapping[str, Any]],
    manual_ranges: Sequence[Mapping[str, Any]],
    *,
    field_key: str | None = None,
) -> list[dict[str, Any]]:
    """检测拟修改 diff_ops 是否与医生手工修改区间重叠。"""
    touched: list[dict[str, Any]] = []
    for idx, raw_range in enumerate(manual_ranges or ()):
        rng = raw_range.model_dump() if hasattr(raw_range, "model_dump") else dict(raw_range)
        rng_field = rng.get("field_key")
        if field_key and rng_field and rng_field != field_key:
            continue
        r_start = int(rng.get("start", 0))
        r_end = int(rng.get("end", 0))
        if r_end <= r_start:
            continue
        overlapping_ops: list[dict[str, Any]] = []
        for op in diff_ops:
            kind = op.get("op")
            if kind == "equal":
                continue
            o_start = int(op.get("old_start", 0))
            o_end = int(op.get("old_end", 0))
            if kind == "delete":
                overlaps = o_start < r_end and o_end > r_start
            else:  # insert
                overlaps = r_start < o_start < r_end
            if overlaps:
                overlapping_ops.append({
                    "op": kind,
                    "old_start": o_start,
                    "old_end": o_end,
                    "text": str(op.get("text") or ""),
                })
        if overlapping_ops:
            touched.append({
                "index": idx,
                "start": r_start,
                "end": r_end,
                "field_key": rng_field or field_key,
                "label": str(rng.get("label") or f"手工修改区 #{idx + 1}"),
                "overlap_ops": overlapping_ops,
            })
    return touched


def affects_medication_confirmation(
    field_key: str,
    old_text: str,
    new_text: str,
    *,
    prescription_changed: bool = False,
    supplements_changed: bool = False,
    prescription_drugs: Sequence[str] = (),
) -> bool:
    """跨章节用药变更保护（Codex 硬要求）：
    - 修改 advice 或 medication 始终返回 True；
    - prescription_changed 或 supplements_changed 为 True 时返回 True；
    - 修改 course/condition/entry 时，若改动文本（含紧邻上下文）涉及停药、换药、调量、拒药、带药、
      处方药名或给药频次/途径变动，必须返回 True；纯标点/排版/非用药文字精简返回 False。
    """
    if prescription_changed or supplements_changed:
        return True
    if field_key in {"advice", "medication"}:
        return True

    old_s = str(old_text or "")
    new_s = str(new_text or "")
    if old_s == new_s:
        return False
    # 纯标点、空白、排版差异不触发用药再确认
    if _PUNCT_SPACE_RE.sub("", old_s) == _PUNCT_SPACE_RE.sub("", new_s):
        return False

    matcher = SequenceMatcher(None, old_s, new_s, autojunk=False)
    changed_contexts: list[str] = []
    ctx = 12
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_span = old_s[max(0, i1 - ctx): min(len(old_s), i2 + ctx)]
        new_span = new_s[max(0, j1 - ctx): min(len(new_s), j2 + ctx)]
        changed_contexts.append(old_span)
        changed_contexts.append(new_span)

    combined = "\n".join(changed_contexts)
    if _MED_CHANGE_KEYWORD_RE.search(combined):
        return True
    for drug in prescription_drugs or ():
        clean_drug = str(drug or "").strip()
        if len(clean_drug) >= 2 and clean_drug in combined:
            return True
    return False


def _deterministic_local_rewrite(
    segment: str,
    *,
    field_key: str,
    instruction: str,
    validated_supplements: Sequence[Mapping[str, Any]],
) -> str:
    """确定性本地安全改写器：仅做排版/精简/排序与纳入医生明确确认事实，绝不杜撰新临床事实。"""
    text = str(segment or "").strip()
    inst = str(instruction or "").strip()

    # 1. 去重与精简
    if re.search(r"精简|简明|简洁|缩短|去重|压缩", inst) and text:
        raw_sents = [s.strip() for s in re.split(r"(?<=[。！？；\n])", text) if s.strip()]
        deduped: list[str] = []
        seen: set[str] = set()
        for s in raw_sents:
            norm = _PUNCT_SPACE_RE.sub("", s)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            deduped.append(s)
        text = "".join(deduped).strip()

    # 2. 突出/前置某关键词（仅重排已有句子，绝不新增未见事实）
    focus_match = re.search(r"(?:突出|强调|前置|重点写)([^，,。；;\s]{2,16})", inst)
    if focus_match and text:
        kw = focus_match.group(1)
        sents = [s.strip() for s in re.split(r"(?<=[。！？；])", text) if s.strip()]
        if len(sents) > 1:
            hit = [s for s in sents if kw in s]
            rest = [s for s in sents if kw not in s]
            if hit:
                text = "".join([*hit, *rest])

    # 3. 分条编号
    if re.search(r"分条|分点|编号|条目|列表", inst) and text:
        sents = [
            re.sub(r"^\d+[、.)）]\s*", "", s).strip()
            for s in re.split(r"[\r\n]+|(?<=[。！？；])", text)
            if s.strip()
        ]
        if sents:
            text = "\n".join(f"{idx}. {s}" for idx, s in enumerate(sents, 1))

    # 4. 纳入明确确认的 doctor_confirmed_fact（严格不扩写、不把 pending_intent 改写为已执行）
    confirmed_additions: list[str] = []
    norm_existing = _PUNCT_SPACE_RE.sub("", text)
    for sup in validated_supplements:
        if sup.get("category") != SupplementCategory.DOCTOR_CONFIRMED_FACT.value:
            continue
        if sup.get("contains_system_record_claim"):
            continue
        sup_field = sup.get("field_key")
        if sup_field and sup_field != field_key:
            continue
        sup_text = str(sup.get("text") or "").strip()
        if not sup_text:
            continue
        if _PUNCT_SPACE_RE.sub("", sup_text) not in norm_existing:
            confirmed_additions.append(sup_text)

    if confirmed_additions:
        suffix = "\n".join(confirmed_additions)
        text = f"{text}\n{suffix}".strip() if text else suffix

    return text


async def _run_privacy_checked_llm_revision(
    material: Any,
    draft: Any,
    *,
    field_key: str,
    target_segment: str,
    instruction: str,
    validated_supplements: Sequence[Mapping[str, Any]],
    model: QwenModel,
    rewriter: Any = None,
) -> str:
    """脱敏 LLM 局部改写：原始段落、医生新输入 instruction 与 confirmed_supplements 均过 privacy.py 三道门禁。"""
    ids = material.identity
    coords = (ids["institute_id"], ids["patient_id"], ids["visit_id"])
    patient_names, identities, staff_names = collect_discharge_identities(material)
    if not patient_names:
        raise HTTPException(409, "患者身份上下文不完整，未调用模型")

    begin = stamp((draft.meta or {}).get("admission"))

    def _redact(s: str) -> str:
        return redact_for_flash_c(
            s,
            admission=begin,
            identities=identities,
            patient_names=patient_names,
            staff_names=staff_names,
        )

    safe_segment = _redact(target_segment)
    safe_instruction = _redact(instruction)
    safe_supplements = [
        {
            "category": sup["category"],
            "text": _redact(sup["text"]),
        }
        for sup in validated_supplements
        if sup.get("category") != SupplementCategory.WRITING_INSTRUCTION.value
    ]

    payload_obj = {
        "目标栏目": TITLES.get(field_key, field_key),
        "原文片段": safe_segment,
        "修改指令": safe_instruction,
        "补充信息": safe_supplements,
    }
    prompt = (
        "你是临床出院记录局部修改助手。请仅围绕给定的脱敏原文片段与修改指令执行忠实改写，"
        "严格禁止杜撰未提供的临床事实、药名、剂量、检查、科室或绝对日期；"
        "对于 pending_intent（待确认意向，如“考虑停药”）绝不可改写为已停药/已执行；"
        "严禁输出患者或医师姓名、证件号、电话、具名医疗机构或脱敏占位符。"
        "仅返回严格 JSON：{\"revised_text\": \"...\"}。\n"
        + json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))
    )
    request_snapshot = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": _REVISION_RESPONSE_FORMAT,
    }

    if not _SLOT.acquire(blocking=False):
        raise HTTPException(429, "起草模型忙，请稍后重试")

    try:
        with luxian_0609_case_identity_scope(case_coordinates=coords, identity_provider=lambda: identities):
            assert_no_known_identity(prompt, identities)
            assert_safe_model_request(request_snapshot, identities, staff_names=staff_names)
            if rewriter is not None:
                raw_out = rewriter(prompt, request_snapshot)
                if inspect.isawaitable(raw_out):
                    raw_out = await raw_out
                revised = str(raw_out or "").strip()
            else:
                client = await asyncio.to_thread(_client, model)
                response = await asyncio.wait_for(
                    client.generate(
                        prompt,
                        enable_thinking=False,
                        temperature=0.0,
                        max_completion_tokens=2048,
                        response_format=_REVISION_RESPONSE_FORMAT,
                        allow_length_retry=False,
                    ),
                    timeout=60,
                )
                if response.get("_mock") or response.get("model") != model:
                    raise ValueError("revision_model_mismatch")
                choice = response["choices"][0]
                if choice.get("finish_reason") != "stop":
                    raise ValueError("revision_incomplete_finish")
                parsed = json.loads(unwrap_complete_json_fence(choice["message"]["content"]))
                if not isinstance(parsed, dict) or not isinstance(parsed.get("revised_text"), str):
                    raise ValueError("revision_invalid_json")
                revised = parsed["revised_text"].strip()
        assert_safe_model_output({field_key: revised}, identities=identities, staff_names=staff_names)
        return revised
    except (PatientPrivacyViolation, PrivacyIdentityContextError):
        raise HTTPException(409, "隐私校验未通过，已阻止局部改写") from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "局部改写模型调用或返回校验失败，请重试") from None
    finally:
        _SLOT.release()


async def revise_section(
    material: Any,
    draft: Any,
    *,
    field_key: str,
    values: Mapping[str, str],
    instruction: str,
    selection_start: int | None = None,
    selection_end: int | None = None,
    confirmed_supplements: Sequence[Mapping[str, Any]] = (),
    manual_ranges: Sequence[Mapping[str, Any]] = (),
    model: QwenModel | None = None,
    actor_id: str = "",
    draft_revision: int = 0,
    rewriter: Any = None,
) -> dict[str, Any]:
    """执行单章或划词局部改写，返回 Diff、手工区保护、用药再确认判定与完整 L1/补充校验结果。"""
    if field_key in NON_REVISABLE_FIELDS or field_key not in REVISABLE_FIELDS:
        raise HTTPException(
            409,
            f"禁止 AI 自动改写结构化栏目「{TITLES.get(field_key, field_key)}」，仅支持改写正文四栏",
        )

    clean_instruction = str(instruction or "").strip()
    if not clean_instruction:
        raise HTTPException(422, "修改指令不能为空")

    tri_key = material.identity
    validated_supplements = classify_and_validate_supplements(
        confirmed_supplements,
        actor_id=actor_id,
        tri_key=tri_key,
        draft_revision=draft_revision,
    )
    # 同时将本次自然语言修改指令按 writing_instruction 纳入核验边界（防写作指令悄悄引入新临床事实）
    verification_supplements = [
        *validated_supplements,
        *classify_and_validate_supplements(
            [{"category": SupplementCategory.WRITING_INSTRUCTION.value, "text": clean_instruction, "field_key": field_key}],
            actor_id=actor_id,
            tri_key=tri_key,
            draft_revision=draft_revision,
        ),
    ]

    original_text = str(values.get(field_key) or "")
    has_selection = selection_start is not None or selection_end is not None
    if has_selection:
        s_start = 0 if selection_start is None else int(selection_start)
        s_end = len(original_text) if selection_end is None else int(selection_end)
        if s_start < 0 or s_end < s_start or s_end > len(original_text):
            raise HTTPException(422, "划词区间超出当前正文长度范围")
        target_segment = original_text[s_start:s_end]
    else:
        s_start, s_end = 0, len(original_text)
        target_segment = original_text

    has_confirmed_fact = any(
        sup["category"] == SupplementCategory.DOCTOR_CONFIRMED_FACT.value
        for sup in validated_supplements
    )

    # AC-03 无核心文书保护：有效核心文书为空且无现有正文/医生确认事实时，绝不凭一句写作指令虚构病历
    if not has_core_clinical_documents(material, draft) and not original_text.strip() and not has_confirmed_fact:
        l1_issues, event_timeline = draft.check_with_timeline(dict(values))
        return {
            "field_key": field_key,
            "original_text": original_text,
            "candidate_text": original_text,
            "diff_ops": [],
            "touched_manual_ranges": [],
            "requires_manual_overwrite_confirm": False,
            "affects_medication_confirmation": False,
            "l1_issues": l1_issues,
            "event_timeline": event_timeline,
            "rejected_unconfirmed_expansions": [],
            "matched_supplement_ids": [],
            "validated_supplements": validated_supplements,
            "blocked": True,
            "blocked_reason": "本次住院缺少有效入院或病程核心文书，禁止仅凭写作指令生成虚构正文；请核实来源或手工录入要点后暂存草稿",
            "method": "blocked_no_core_documents",
            "draft_revision": draft_revision,
        }

    start_ts = monotonic()
    if model is not None:
        candidate_segment = await _run_privacy_checked_llm_revision(
            material,
            draft,
            field_key=field_key,
            target_segment=target_segment,
            instruction=clean_instruction,
            validated_supplements=validated_supplements,
            model=model,
            rewriter=rewriter,
        )
        method = f"{model} · 脱敏局部改写"
    elif rewriter is not None:
        raw_out = rewriter(
            field_key=field_key,
            segment=target_segment,
            instruction=clean_instruction,
            supplements=validated_supplements,
        )
        if inspect.isawaitable(raw_out):
            raw_out = await raw_out
        candidate_segment = str(raw_out or "").strip()
        method = "local_custom_rewriter"
    else:
        candidate_segment = _deterministic_local_rewrite(
            target_segment,
            field_key=field_key,
            instruction=clean_instruction,
            validated_supplements=validated_supplements,
        )
        method = "local_safe_rewriter"

    if has_selection:
        candidate_text = original_text[:s_start] + candidate_segment + original_text[s_end:]
    else:
        candidate_text = candidate_segment

    diff_ops = compute_diff_ops(original_text, candidate_text)
    touched_manual_ranges = detect_touched_manual_ranges(
        diff_ops, manual_ranges, field_key=field_key,
    )

    rx_drugs: list[str] = []
    for line in str((draft.direct.get("medication") or ("", ""))[0] or "").splitlines():
        head = line.split("，")[0].strip()
        if head:
            rx_drugs.append(head)

    affects_med = affects_medication_confirmation(
        field_key,
        original_text,
        candidate_text,
        supplements_changed=bool(validated_supplements),
        prescription_drugs=rx_drugs,
    )

    next_values = {**values, field_key: candidate_text}
    l1_issues, event_timeline = draft.check_with_timeline(next_values)

    advice_candidates = (
        ((draft.meta or {}).get("verification") or {}).get("advice_admission") or {}
    ).get("candidates", ())
    sup_check = verify_supplements_against_output(
        candidate_text,
        verification_supplements,
        original_text=original_text,
        advice_candidates=advice_candidates if field_key == "advice" else (),
    )

    elapsed_ms = round(1000 * (monotonic() - start_ts))
    return {
        "field_key": field_key,
        "original_text": original_text,
        "candidate_text": candidate_text,
        "diff_ops": diff_ops,
        "touched_manual_ranges": touched_manual_ranges,
        "requires_manual_overwrite_confirm": bool(touched_manual_ranges),
        "affects_medication_confirmation": affects_med,
        "l1_issues": l1_issues,
        "event_timeline": event_timeline,
        "rejected_unconfirmed_expansions": sup_check["rejected_unconfirmed_expansions"],
        "matched_supplement_ids": sup_check["matched_supplement_ids"],
        "validated_supplements": validated_supplements,
        "blocked": False,
        "blocked_reason": "",
        "method": method,
        "elapsed_ms": elapsed_ms,
        "draft_revision": draft_revision,
    }

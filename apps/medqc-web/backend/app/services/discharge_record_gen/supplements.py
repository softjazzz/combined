"""出院工作台四类输入分级、追溯元数据与防模型越权扩写核验。

核心原则（PRD V1.1 & Codex V1.1 复核硬约束）：
1. 取消对医生补充内容的统一免核验，严格区分四类输入：
   - writing_instruction：写作指令（绝不可引入任何新临床事实）
   - pending_intent：待确认意向（如“考虑停药”，绝不可改写为“已停药”）
   - doctor_confirmed_fact：医生明确确认的具体事实（仅免除该具体内容本身在旧病历有原句的要求，标“医生补充”）
   - emr_derived：原文依据
2. 模型自行扩展的新增内容（新增药名、剂量调整、新检查/科室、新时点、意向升级为已执行）绝不继承医生确认。
3. 医生补充永远不能生成“已执行/已开方/已签署”系统记录，与有效处方/诊断/时间线冲突时继续走原 verification.py 门禁。
4. 严禁向普通日志记录原文，仅记录 supplement_id、category、text_hash 与 draft_revision。
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import logging
import re
from typing import Any, Mapping, Sequence
import unicodedata

from .facts import PLACEHOLDER

logger = logging.getLogger(__name__)


class SupplementCategory(str, Enum):
    WRITING_INSTRUCTION = "writing_instruction"
    PENDING_INTENT = "pending_intent"
    DOCTOR_CONFIRMED_FACT = "doctor_confirmed_fact"
    EMR_DERIVED = "emr_derived"


VALID_SUPPLEMENT_CATEGORIES: frozenset[str] = frozenset(c.value for c in SupplementCategory)

SOURCE_LABELS: dict[str, str] = {
    SupplementCategory.WRITING_INSTRUCTION.value: "写作指令",
    SupplementCategory.PENDING_INTENT.value: "待确认意向",
    SupplementCategory.DOCTOR_CONFIRMED_FACT.value: "医生补充",
    SupplementCategory.EMR_DERIVED.value: "原文依据",
}


class SupplementValidationError(ValueError):
    """补充输入分级或合法性校验失败。"""

    def __init__(self, errors: Sequence[str]):
        self.errors = [str(e) for e in errors if str(e).strip()]
        super().__init__("；".join(self.errors) or "补充输入校验失败")


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b-\x1f]")
_SPACE_PUNCT_RE = re.compile(r"[\s，,。；;：:、（）()【】\[\]《》\"'“”‘’\-—·!！?？]+")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:(?:\d{1,2}|[一二三四五六七八九十])[、.)）]\s*|[•·\-]\s*)")

# 医生补充永远不能伪造或生成的系统已执行/已开方/已签署记录
_SYSTEM_RECORD_CLAIM_RE = re.compile(
    r"已开方|已开具(?:出院)?(?:带药)?处方|已审核处方|处方已审核|已发药|已配药|"
    r"已电子签名|电子签名已完成|已签署电子签名|已正式签署|已签章|"
    r"系统已执行|医嘱已执行|已执行医嘱|已执行处方"
)

# 待确认意向标识词（如“考虑停药”“拟减量”“待评估是否换药”）
_PENDING_INTENT_CUE_RE = re.compile(
    r"考虑|拟(?:停|减|加|换|调|行|于|予|定)?|打算|可能|待评估|待定|视情况|评估是否|建议考虑|暂拟|初步考虑"
)

# 纯写作/排版/侧重指令特征（用于缺省分类兜底）
_WRITING_DIRECTIVE_CUE_RE = re.compile(
    r"^(?:请)?(?:突出|强调|精简|简写|压缩|分条|分点|编号|按时间|按问题|语言简洁|重点写|重点突出|略写|合并|整理|润色|改写)"
)

# 肯定/已执行态的用药变更表述（用于拦截将“考虑停药”升级为“已停药”等）
_DEFINITE_STOP_RE = re.compile(
    r"(?<!考虑)(?<!拟)(?<!可能)(?<!待)(?<!是否)(?<!切勿)(?<!勿)(?<!禁止)(?<!不可)(?<!不要)(?<!避免)(?<!如)(?<!若)"
    r"(?:已停药|已停用|已停服|立即停药|立即停用|予停药|予停用|停药|停用|停服)"
)
_DEFINITE_CHANGE_RE = re.compile(
    r"(?<!考虑)(?<!拟)(?<!可能)(?<!待)(?<!是否)(?<!切勿)(?<!勿)(?<!禁止)(?<!如)(?<!若)"
    r"(?:已减量|已加量|已调量|已换药|已改用|已更换|立即减量|立即加量|改为|改用|换用|调量为|减量至|加量至)"
)
_TENTATIVE_GUARD_PREFIX_RE = re.compile(
    r"(?:考虑|拟|可能|待评估|待定|视情况|评估是否|如出现|若出现|必要时|切勿|禁止|不可|不要|避免)[^，,。；;\n]{0,10}$"
)

# 临床关键实体提取（用于识别模型自行扩写的药名、剂量、频次途径、新检查、新科室、新时点、新用药动作）
_DRUG_ENTITY_RE = re.compile(
    r"(?:阿司匹林|氯吡格雷|替格瑞洛|华法林|利伐沙班|达比加群|美托洛尔|比索洛尔|氨氯地平|硝苯地平|"
    r"缬沙坦|厄贝沙坦|氯沙坦|培哚普利|依那普利|阿托伐他汀|瑞舒伐他汀|辛伐他汀|二甲双胍|格列美脲|"
    r"达格列净|恩格列净|西格列汀|胰岛素|奥美拉唑|泮托拉唑|雷贝拉唑|艾司奥美拉唑|头孢[\u4e00-\u9fff]{1,4}|"
    r"左氧氟沙星|莫西沙星|美罗培南|亚胺培南|哌拉西林[\u4e00-\u9fff]{0,4}|阿奇霉素|万古霉素|利奈唑胺|"
    r"呋塞米|托拉塞米|螺内酯|氢氯噻嗪|胺碘酮|地高辛|泼尼松|甲泼尼龙|地塞米松|布地奈德|氨溴索|"
    r"乙酰半胱氨酸|布洛芬|对乙酰氨基酚|紫杉醇|顺铂|卡铂|奥沙利铂|吉西他滨|卡培他滨|替吉奥|合成药|"
    r"[\u4e00-\u9fff]{2,6}(?:缓释片|控释片|肠溶片|分散片|咀嚼片|胶囊|颗粒|注射液|口服液|混悬液|滴眼液|软膏|气雾剂|吸入剂|单抗|替尼|沙坦|普利|地平|洛尔|他汀|拉唑|西林|培南|霉素|沙星|片))"
)
_NON_DRUG_STOPWORDS = frozenset({
    "冰冻切片", "石蜡切片", "切片", "照片", "胸片", "平片", "胶片", "拍片",
    "一片", "半片", "两片", "三片", "每片", "多片",
})
_DOSE_ENTITY_RE = re.compile(
    r"(?<!\d)(\d+(?:\.\d+)?)\s*(mg|ml|mL|g|μg|ug|毫克|毫升|克|微克|片|粒|袋|支|单位|IU|U)(?![A-Za-z])"
)
_FREQ_ROUTE_RE = re.compile(
    r"(?:每日|每天|一天|一日)[一二两三四1234]次|\b(?:qd|bid|tid|qid|qn|qod|prn|q\d+h)\b|"
    r"口服|外用|静脉滴注|静滴|肌肉注射|肌注|皮下注射|滴眼|舌下含服|雾化吸入",
    re.I,
)
_EXAM_ENTITY_RE = re.compile(
    r"(?:胸部|腹部|头颅|颅脑|盆腔|冠脉|颈部|增强|上腹部|全腹部)?(?:CT|MRI|磁共振|彩超|B超|超声|心电图|动态心电图|"
    r"胃镜|肠镜|支气管镜|纤维支气管镜|骨髓穿刺|穿刺活检|活检|血常规|肝功能|肾功能|肝肾功能|电解质|"
    r"凝血功能|凝血象|肿瘤标志物|心肌酶|肌钙蛋白|NT-proBNP|BNP|CRP|PCT|降钙素原|糖化血红蛋白|"
    r"尿常规|粪常规|痰培养|血培养|D-二聚体|肺功能|血气分析|甲功|甲状腺功能|血脂|空腹血糖)",
    re.I,
)
_DEPT_ENTITY_RE = re.compile(
    r"(?:心血管内科|心内科|呼吸内科|呼吸与危重症医学科|呼吸科|消化内科|消化科|神经内科|神经外科|神经科|"
    r"肿瘤内科|肿瘤放疗科|肿瘤科|血液内科|血液科|肾脏内科|肾内科|内分泌科|普通外科|普外科|胃肠外科|"
    r"肝胆外科|胸外科|骨科|泌尿外科|泌尿科|妇科|产科|妇产科|儿科|眼科|耳鼻喉科|皮肤科|急诊科|"
    r"重症医学科|ICU|康复医学科|康复科|感染科|风湿免疫科|风湿科|中医科|全科医学科|介入科|放疗科|疼痛科)"
)
_TIMEPOINT_ENTITY_RE = re.compile(
    r"(?<!每)(?<!每日)(?<!每天)(?<!一日)"
    r"(?:半(?:个)?月|半年|(?:\d+(?:\.\d+)?|[一二两三四五六七八九十]{1,3})\s*(?:天|日|周|星期|个?月|年))"
)
_MED_ACTION_RE = re.compile(
    r"已停药|已停用|已停服|停药|停用|停服|换药|改用|换用|减量|加量|增量|调量|加用|加服|联用|带药"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def normalize_tri_key(tri_key: Any) -> str:
    if isinstance(tri_key, Mapping):
        parts = [str(tri_key.get(k) or "").strip() for k in ("institute_id", "patient_id", "visit_id")]
        return "|".join(parts)
    if isinstance(tri_key, (tuple, list)):
        return "|".join(str(x or "").strip() for x in tri_key)
    return str(tri_key or "").strip()


def _normalize_text(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", str(text or ""))
    nfkc = _LIST_PREFIX_RE.sub("", nfkc)
    return _SPACE_PUNCT_RE.sub("", nfkc).lower()


def _text_hash(text: str) -> str:
    return hashlib.sha256(unicodedata.normalize("NFKC", str(text or "")).strip().encode("utf-8")).hexdigest()


def _infer_category(text: str, explicit_category: Any = None) -> str:
    if explicit_category is not None and str(explicit_category).strip():
        raw_cat = str(explicit_category).strip()
        if raw_cat not in VALID_SUPPLEMENT_CATEGORIES:
            raise SupplementValidationError([f"不支持的补充输入类别：{raw_cat}"])
        return raw_cat
    if _PENDING_INTENT_CUE_RE.search(text):
        return SupplementCategory.PENDING_INTENT.value
    if _WRITING_DIRECTIVE_CUE_RE.search(text):
        return SupplementCategory.WRITING_INSTRUCTION.value
    return SupplementCategory.DOCTOR_CONFIRMED_FACT.value


def _extract_clinical_entities(text: str) -> dict[str, set[str]]:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    drugs = {
        m.group(0)
        for m in _DRUG_ENTITY_RE.finditer(raw)
        if m.group(0) not in _NON_DRUG_STOPWORDS and not m.group(0).endswith(("切片", "照片", "胸片", "平片", "胶片"))
    }
    doses = set()
    for m in _DOSE_ENTITY_RE.finditer(raw):
        num, unit = m.groups()
        norm_unit = {"毫克": "mg", "微克": "μg", "ug": "μg", "克": "g", "毫升": "ml", "mL": "ml"}.get(
            unit, unit.lower()
        )
        doses.add(f"{num}{norm_unit}")
    freqs = {m.group(0).lower() for m in _FREQ_ROUTE_RE.finditer(raw)}
    exams = {m.group(0).lower() for m in _EXAM_ENTITY_RE.finditer(raw)}
    depts = {m.group(0) for m in _DEPT_ENTITY_RE.finditer(raw)}
    times = {_SPACE_PUNCT_RE.sub("", m.group(0)) for m in _TIMEPOINT_ENTITY_RE.finditer(raw)}
    actions = {m.group(0) for m in _MED_ACTION_RE.finditer(raw)}
    return {
        "drugs": drugs,
        "doses": doses,
        "freqs": freqs,
        "exams": exams,
        "depts": depts,
        "times": times,
        "actions": actions,
    }


def _split_clauses(text: str) -> list[str]:
    result: list[str] = []
    for line in re.split(r"[\r\n]+", str(text or "")):
        for sent in re.split(r"[。！？；;]+", line):
            cleaned = _LIST_PREFIX_RE.sub("", sent).strip()
            if cleaned:
                result.append(cleaned)
    return result


def classify_and_validate_supplements(
    items: Sequence[Mapping[str, Any]],
    *,
    actor_id: str,
    tri_key: Any,
    draft_revision: int,
) -> list[dict[str, Any]]:
    """校验并规范化四类补充输入，生成完整追溯元数据；严禁向普通日志记录原文。"""
    actor = str(actor_id or "").strip()
    norm_tri = normalize_tri_key(tri_key)
    rev = int(draft_revision or 0)
    if rev < 0:
        raise SupplementValidationError(["draft_revision 不能为负数"])

    errors: list[str] = []
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, raw_item in enumerate(items or ()):
        if hasattr(raw_item, "model_dump"):
            item = raw_item.model_dump()
        elif isinstance(raw_item, Mapping):
            item = dict(raw_item)
        else:
            errors.append(f"第 {idx + 1} 条补充项格式无效")
            continue

        text = str(item.get("text") if "text" in item else item.get("content") or "").strip()
        if not text:
            errors.append(f"第 {idx + 1} 条补充内容不能为空")
            continue
        if len(text) > 2000:
            errors.append(f"第 {idx + 1} 条补充内容超出长度限制")
            continue
        if PLACEHOLDER.search(text) or _CONTROL_CHAR_RE.search(text):
            errors.append(f"第 {idx + 1} 条补充内容包含占位符或非法控制字符")
            continue

        try:
            category = _infer_category(text, item.get("category"))
        except SupplementValidationError as exc:
            errors.extend(exc.errors)
            continue

        t_hash = _text_hash(text)
        raw_id = str(item.get("supplement_id") or "").strip()
        if not raw_id:
            seed = f"{norm_tri}|{actor}|{category}|{t_hash}|{idx}"
            sup_id = f"sup_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"
        else:
            sup_id = raw_id
        if sup_id in seen_ids:
            sup_id = f"{sup_id}_{idx}"
        seen_ids.add(sup_id)

        confirmed_at = str(item.get("confirmed_at") or "").strip() or _now_iso()
        field_key = str(item.get("field_key") or "").strip() or None
        has_system_claim = bool(_SYSTEM_RECORD_CLAIM_RE.search(text))
        is_tentative = bool(_PENDING_INTENT_CUE_RE.search(text))

        record = {
            "supplement_id": sup_id,
            "category": category,
            "source_label": SOURCE_LABELS[category],
            "text": text,
            "text_hash": t_hash,
            "actor_id": actor,
            "confirmed_at": confirmed_at,
            "tri_key": norm_tri,
            "draft_revision": rev,
            "field_key": field_key,
            "contains_system_record_claim": has_system_claim,
            "contains_pending_intent": is_tentative,
        }
        validated.append(record)
        # 严格禁止在普通日志记录补充原文，仅记录脱敏追溯标识
        logger.info(
            "discharge_supplement_validated supplement_id=%s category=%s text_hash=%s draft_revision=%d",
            sup_id,
            category,
            t_hash[:12],
            rev,
        )

    if errors:
        raise SupplementValidationError(errors)
    return validated


def supplements_fingerprint(supplements: Sequence[Mapping[str, Any]]) -> str:
    """对补充项元数据计算稳定 SHA-256 指纹，供 check_id 绑定使用。"""
    canonical: list[dict[str, Any]] = []
    for item in supplements or ():
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if not isinstance(item, Mapping):
            continue
        text = str(item.get("text") or item.get("content") or "").strip()
        t_hash = str(item.get("text_hash") or (_text_hash(text) if text else ""))
        canonical.append({
            "supplement_id": str(item.get("supplement_id") or ""),
            "category": str(item.get("category") or SupplementCategory.DOCTOR_CONFIRMED_FACT.value),
            "text_hash": t_hash,
            "actor_id": str(item.get("actor_id") or ""),
            "tri_key": normalize_tri_key(item.get("tri_key") or ""),
            "draft_revision": int(item.get("draft_revision") or 0),
            "field_key": str(item.get("field_key") or ""),
        })
    canonical.sort(key=lambda x: (x["category"], x["text_hash"], x["supplement_id"], x["field_key"]))
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _has_unhedged_match(pattern: re.Pattern[str], text: str) -> str | None:
    for m in pattern.finditer(text):
        prefix = text[max(0, m.start() - 12): m.start()]
        if _TENTATIVE_GUARD_PREFIX_RE.search(prefix):
            continue
        return m.group(0)
    return None


def _entity_diff(
    candidate_entities: Mapping[str, set[str]],
    allowed_entities: Mapping[str, set[str]],
) -> dict[str, list[str]]:
    diff: dict[str, list[str]] = {}
    for bucket, vals in candidate_entities.items():
        extra = sorted(v for v in vals if v not in allowed_entities.get(bucket, set()))
        if extra:
            diff[bucket] = extra
    return diff


def is_clause_confirmed_by_supplement(
    clause_text: str,
    confirmed_supplements: Sequence[Mapping[str, Any]],
) -> bool:
    """判断单条医嘱/分句是否严格且仅被某条 doctor_confirmed_fact 覆盖（绝不放行模型扩写或系统记录伪造）。"""
    clause = str(clause_text or "").strip()
    if not clause:
        return False
    if _SYSTEM_RECORD_CLAIM_RE.search(clause):
        return False

    norm_clause = _normalize_text(clause)
    if not norm_clause:
        return False
    clause_entities = _extract_clinical_entities(clause)

    for raw in confirmed_supplements or ():
        item = raw.model_dump() if hasattr(raw, "model_dump") else raw
        if not isinstance(item, Mapping):
            continue
        if str(item.get("category") or "") != SupplementCategory.DOCTOR_CONFIRMED_FACT.value:
            continue
        sup_text = str(item.get("text") or item.get("content") or "").strip()
        if not sup_text or _SYSTEM_RECORD_CLAIM_RE.search(sup_text):
            continue
        # 若补充文本本身带有待确认意向（如“考虑停药”），绝不能免除把其改写成已执行停药的核验
        if _PENDING_INTENT_CUE_RE.search(sup_text) and (
            _has_unhedged_match(_DEFINITE_STOP_RE, clause)
            or _has_unhedged_match(_DEFINITE_CHANGE_RE, clause)
        ):
            continue

        sup_entities = _extract_clinical_entities(sup_text)
        if _entity_diff(clause_entities, sup_entities):
            continue

        sup_clauses = _split_clauses(sup_text) or [sup_text]
        norm_sup_full = _normalize_text(sup_text)
        norm_sup_clauses = {_normalize_text(c) for c in sup_clauses if _normalize_text(c)}
        if norm_clause == norm_sup_full or norm_clause in norm_sup_clauses:
            return True
        if len(norm_clause) >= 4 and norm_clause in norm_sup_full:
            return True
    return False


def verify_supplements_against_output(
    candidate_text: str,
    confirmed_supplements: Sequence[Mapping[str, Any]],
    *,
    original_text: str = "",
    advice_candidates: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """核验候选输出是否忠实于四类输入约束，拦截模型自行扩写、意向升级与系统记录伪造。"""
    candidate = str(candidate_text or "").strip()
    original = str(original_text or "").strip()

    normalized_items: list[dict[str, Any]] = []
    for raw in confirmed_supplements or ():
        item = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw)
        if not isinstance(item, Mapping):
            continue
        text = str(item.get("text") or item.get("content") or "").strip()
        if not text:
            continue
        cat = str(item.get("category") or _infer_category(text))
        normalized_items.append({
            "supplement_id": str(item.get("supplement_id") or ""),
            "category": cat,
            "text": text,
        })

    confirmed_facts = [
        x for x in normalized_items if x["category"] == SupplementCategory.DOCTOR_CONFIRMED_FACT.value
    ]
    pending_intents = [
        x for x in normalized_items
        if x["category"] == SupplementCategory.PENDING_INTENT.value
        or _PENDING_INTENT_CUE_RE.search(x["text"])
    ]
    writing_instructions = [
        x for x in normalized_items if x["category"] == SupplementCategory.WRITING_INSTRUCTION.value
    ]
    emr_derived = [
        x for x in normalized_items if x["category"] == SupplementCategory.EMR_DERIVED.value
    ]

    candidate_quotes = [
        str(c.get("quote") or c.get("text") or "")
        for c in (advice_candidates or ())
        if isinstance(c, Mapping)
    ]
    base_corpus = "\n".join([original, *candidate_quotes, *(x["text"] for x in emr_derived)])
    allowed_corpus = "\n".join([base_corpus, *(x["text"] for x in confirmed_facts)])

    base_entities = _extract_clinical_entities(base_corpus)
    allowed_entities = _extract_clinical_entities(allowed_corpus)
    base_norm = _normalize_text(base_corpus)

    rejected: list[dict[str, Any]] = []
    warnings: list[str] = []
    matched_ids: list[str] = []
    exempted_clauses: list[str] = []

    def _add_rejection(code: str, clause: str, reason: str, details: Mapping[str, Any] | None = None) -> None:
        entry: dict[str, Any] = {
            "code": code,
            "clause": clause,
            "reason": reason,
        }
        if details:
            entry["details"] = dict(details)
        if not any(r["code"] == code and r["clause"] == clause for r in rejected):
            rejected.append(entry)

    clauses = _split_clauses(candidate)
    for clause in clauses:
        norm_clause = _normalize_text(clause)
        if not norm_clause:
            continue
        in_base = bool(base_norm and norm_clause in base_norm)

        # 1. 严禁通过补充或改写生成“已执行/已开方/已签署”系统记录
        sys_match = _SYSTEM_RECORD_CLAIM_RE.search(clause)
        if sys_match and not (in_base and _SYSTEM_RECORD_CLAIM_RE.search(original)):
            _add_rejection(
                "system_record_claim",
                clause,
                f"医生补充与 AI 改写不能生成“{sys_match.group(0)}”等系统已执行/已开方/已签署记录，请通过正式医嘱或处方系统完成",
            )

        # 2. 待确认意向（如“考虑停药”）绝不可改写为“已停药/已换药/已减量”
        if pending_intents:
            definite_stop = _has_unhedged_match(_DEFINITE_STOP_RE, clause)
            definite_change = _has_unhedged_match(_DEFINITE_CHANGE_RE, clause)
            for intent in pending_intents:
                intent_text = intent["text"]
                intent_has_stop = bool(re.search(r"停药|停用|停服", intent_text))
                intent_has_change = bool(re.search(r"减量|加量|调量|换药|改用|换用", intent_text))
                if definite_stop and intent_has_stop and not (
                    _has_unhedged_match(_DEFINITE_STOP_RE, original)
                ):
                    _add_rejection(
                        "pending_intent_promoted",
                        clause,
                        f"待确认意向不可升级改写为肯定态“{definite_stop}”，须保留待确认口径或由主管医生正式确认",
                        {"supplement_id": intent["supplement_id"]},
                    )
                if definite_change and intent_has_change and not (
                    _has_unhedged_match(_DEFINITE_CHANGE_RE, original)
                ):
                    _add_rejection(
                        "pending_intent_promoted",
                        clause,
                        f"待确认意向不可升级改写为肯定态“{definite_change}”，须保留待确认口径或由主管医生正式确认",
                        {"supplement_id": intent["supplement_id"]},
                    )

        if in_base:
            continue

        # 3. 核验新增实体是否越出原文 + 医生明确确认事实边界
        clause_entities = _extract_clinical_entities(clause)
        extra_beyond_allowed = _entity_diff(clause_entities, allowed_entities)
        extra_beyond_base = _entity_diff(clause_entities, base_entities)

        if extra_beyond_allowed:
            code = (
                "writing_instruction_new_fact"
                if (writing_instructions and not confirmed_facts)
                else "unconfirmed_model_expansion"
            )
            labels = {
                "drugs": "新增药物",
                "doses": "新增或变更剂量",
                "freqs": "新增或变更频次/途径",
                "exams": "新增检查/检验项目",
                "depts": "新增科室",
                "times": "新增或变更时点",
                "actions": "新增用药处置动作",
            }
            desc = "、".join(
                f"{labels.get(k, k)}（{'、'.join(v)}）" for k, v in extra_beyond_allowed.items()
            )
            reason = (
                f"写作指令禁止引入新临床事实：{desc}"
                if code == "writing_instruction_new_fact"
                else f"模型自行扩展了未经医生确认的新增内容：{desc}，不继承医生确认，已拦截送核对"
            )
            _add_rejection(code, clause, reason, {"extra_entities": extra_beyond_allowed})
            continue

        # 4. 若仅有写作指令且无医生确认事实，但改写引入了原文未见的新临床判断句（即使未命中词典）
        if writing_instructions and not confirmed_facts and extra_beyond_base:
            _add_rejection(
                "writing_instruction_new_fact",
                clause,
                "写作指令仅可调整表达方式，禁止新增未见于原始病历的临床事实",
                {"extra_entities": extra_beyond_base},
            )
            continue

        # 5. 检查是否严格对应某条 doctor_confirmed_fact，记录免旧病历原句核对范围
        if is_clause_confirmed_by_supplement(clause, confirmed_facts):
            exempted_clauses.append(clause)
            for fact in confirmed_facts:
                if is_clause_confirmed_by_supplement(clause, [fact]) and fact["supplement_id"]:
                    if fact["supplement_id"] not in matched_ids:
                        matched_ids.append(fact["supplement_id"])

    if rejected:
        logger.warning(
            "discharge_supplement_expansions_rejected count=%d codes=%s",
            len(rejected),
            ",".join(sorted({r["code"] for r in rejected})),
        )
        warnings.append(f"检测到 {len(rejected)} 处未确认扩写或违规升级表述，已拦截并需医生核对")

    return {
        "passed": not rejected,
        "matched_supplement_ids": matched_ids,
        "exempted_advice_clauses": list(dict.fromkeys(exempted_clauses)),
        "rejected_unconfirmed_expansions": rejected,
        "warnings": warnings,
    }

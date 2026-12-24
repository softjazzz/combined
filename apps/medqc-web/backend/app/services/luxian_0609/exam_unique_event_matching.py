"""H04（LX0609-06-01-03）：CT/MRI 缺少正式关联编号时的双向严格唯一事件匹配。

独立模块化实现，仅在正式 ``order_id``/``application_id``/``exam_id`` 及合单报告无法关联时兜底。
同时满足全部 8 项硬边界时才建立匹配：
  1. 同患者同住院（无院区/患者/就诊号坐标冲突）；
  2. 模态严格一致（CT vs MRI）；
  3. 部位/侧别/范围医学语义一致（区分具体器官与大范围解剖区域：不同器官硬阻断、大范围医嘱与局部器官报告硬阻断、
     局部器官医嘱与包含大范围报告仅交受控 LLM 语义核验，绝不直接等价）；
  4. 平扫/增强及 MRI 具体检查序列严格相符（保留 DWI/PWI/MRS/DTI/SWI/FLAIR/ASL/DCE/DKI 及未知序列差异，
     严禁归并为统一 special；复合序列仅在证据确证包含目标序列且对比/血管模式一致时放行）；
  5. 时间顺序合理（正式报告时间 >= 开单时间，若有检查时间则 检查时间 >= 开单时间 且 报告时间 >= 检查时间；
     严禁使用 carried_datetime 作为实际检查完成时间）；
  6. 报告为正式有效报告且含实质结果/意见；
  7. 候选中双向严格 1 对 1 唯一（deg(order)==1 且 deg(report)==1）；
  8. 复用 #253 正式状态分类器（classify_exam_order_status / classify_exam_report_status），
     严格区分已撤销与未撤销、已作废与未作废、未执行、草稿、未知与冲突状态。

严禁：按总数量凑数、按最近时间强配、把开单当已做、把 carried_datetime 当实际检查完成时间。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any, Callable, Mapping, Sequence
import unicodedata

from .exam_order_linkage import scope_coordinates_conflict
from .exam_report_identity import (
    REPORT_FIELDS,
    clean,
    conflicting_order_label,
    imaging_link_conflict,
    substantive_report_value,
)
from .exam_trigger_absence import (
    classify_exam_order_status,
    classify_exam_report_status,
    has_valid_cancel_datetime,
)
from .llm_prompt_privacy import redact_luxian_0609_patient_privacy
from .structured_output import structured_output_kwargs, supports_strict_json_schema


_CT_PATTERN = re.compile(r"(?<![A-Za-z])CTA?(?![A-Za-z])|计算机断层", re.I)
_MRI_PATTERN = re.compile(r"(?<![A-Za-z])MR[IAVP]?(?![A-Za-z])|磁共振|核磁", re.I)
_REPORT_NOT_DONE_BODY = re.compile(
    r"(?<!未)(?:未行(?:检查|扫描)?|未做(?:检查|扫描)?|已取消(?:检查)?|已撤销(?:检查)?|退检|拒绝检查|未完成检查)",
    re.I,
)
_REEXAM_MARKER = re.compile(r"复查|复扫|再次(?:行)?(?:CT|MR|磁共振|检查)", re.I)

_LEFT_PATTERN = re.compile(
    r"左侧|左(?=[肺胸上中下肢膝肩髋腕踝肘手足足踝足背眼眶耳肾肾上腺颞颌乳胸壁股骨胫骨腓骨肱骨尺骨桡骨锁骨肋骨])"
)
_RIGHT_PATTERN = re.compile(
    r"右侧|右(?=[肺胸上中下肢膝肩髋腕踝肘手足足踝足背眼眶耳肾肾上腺颞颌乳胸壁股骨胫骨腓骨肱骨尺骨桡骨锁骨肋骨])"
)
_BILATERAL_PATTERN = re.compile(r"双侧|双(?=[肺膝肩髋腕踝肘手足眼眶耳肾肾上腺乳下肢上肢])")

# ---- 检查方式 / MRI 具体序列识别（绝不合并为单一 special） ----
_ENHANCED_PATTERN = re.compile(r"增强|强化|造影剂|动态增强|多期增强|三期增强")
_PLAIN_PATTERN = re.compile(r"平扫|常规扫")
_PROTOCOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("mrcp", re.compile(r"(?<![A-Za-z])MRCP(?![A-Za-z])|胰胆管水成像|胆道水成像", re.I)),
    ("ctu", re.compile(r"(?<![A-Za-z])CTU(?![A-Za-z])|CT尿路(?:造影|成像)", re.I)),
    ("mru", re.compile(r"(?<![A-Za-z])MRU(?![A-Za-z])|MR尿路(?:造影|成像)", re.I)),
    ("cta", re.compile(r"(?<![A-Za-z])CTA(?![A-Za-z])", re.I)),
    ("ctv", re.compile(r"(?<![A-Za-z])CTV(?![A-Za-z])", re.I)),
    ("mra", re.compile(r"(?<![A-Za-z])MRA(?![A-Za-z])", re.I)),
    ("mrv", re.compile(r"(?<![A-Za-z])MRV(?![A-Za-z])", re.I)),
    ("angio_generic", re.compile(r"血管成像|血管造影|冠脉成像")),
    ("dti", re.compile(r"(?<![A-Za-z])DTI(?![A-Za-z])|弥散张量|扩散张量", re.I)),
    ("dki", re.compile(r"(?<![A-Za-z])DKI(?![A-Za-z])|扩散峰度|弥散峰度", re.I)),
    ("dwi", re.compile(r"(?<![A-Za-z])DWI(?![A-Za-z])|弥散加权|扩散加权|(?<![张峰])弥散(?!张量|峰度)|(?<![张峰])扩散(?!张量|峰度)", re.I)),
    ("pwi", re.compile(r"(?<![A-Za-z])PWI(?![A-Za-z])|灌注加权|灌注成像", re.I)),
    ("mrs", re.compile(r"(?<![A-Za-z])MRS(?![A-Za-z])|磁共振波谱|波谱成像|波谱", re.I)),
    ("swi", re.compile(r"(?<![A-Za-z])SWI(?![A-Za-z])|磁敏感加权|磁敏感", re.I)),
    ("asl", re.compile(r"(?<![A-Za-z])ASL(?![A-Za-z])|动脉自旋标记", re.I)),
    ("dce", re.compile(r"(?<![A-Za-z])DCE(?![A-Za-z])|动态对比增强", re.I)),
    ("flair", re.compile(r"(?<![A-Za-z])FLAIR(?![A-Za-z])|液体衰减反转恢复", re.I)),
    ("fmri", re.compile(r"(?<![A-Za-z])fMRI(?![A-Za-z])|功能磁共振", re.I)),
)
_KNOWN_SEQUENCE_ABBREVS = frozenset({
    "CT", "CTA", "CTV", "CTU", "MR", "MRI", "MRA", "MRV", "MRU", "MRCP",
    "DWI", "PWI", "MRS", "DTI", "SWI", "ASL", "DCE", "DKI", "FLAIR", "FMRI",
    "T1", "T2", "T1W", "T2W", "T1WI", "T2WI", "PD", "PDW", "PDWI",
    "2D", "3D", "HD", "HR", "HRCT", "LDCT", "PET", "DR", "CR", "US",
})
_UNKNOWN_MRI_SEQ_TOKEN = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2,6})(?![A-Za-z0-9])")

# 必须严格一致的对比/血管/水成像协议集合（绝不跨类匹配或用平扫混同增强/血管成像）
_STRICT_CONTRAST_VASCULAR_PROTOCOLS = frozenset({
    "enhanced", "cta", "ctv", "mra", "mrv", "angio_generic", "mrcp", "ctu", "mru", "dce",
})

# ---- 解剖部位分层模型：严格区分大范围解剖区域与具体器官 ----
# 1) 复合多器官简写展开（如“肝胆胰脾”拆解为具体器官集合）
_COMPOSITE_ORGAN_EXPANSIONS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"肝胆胰脾"), ("liver", "gallbladder", "pancreas", "spleen")),
    (re.compile(r"肝胆胰"), ("liver", "gallbladder", "pancreas")),
    (re.compile(r"肝胆脾"), ("liver", "gallbladder", "spleen")),
    (re.compile(r"肝胆(?!胰|脾)"), ("liver", "gallbladder")),
    (re.compile(r"肝脾"), ("liver", "spleen")),
    (re.compile(r"胆胰"), ("gallbladder", "pancreas")),
    (re.compile(r"胰脾"), ("pancreas", "spleen")),
)

# 2) 具体器官与细分子部位（不同器官彼此互斥，绝不合并为同一代码）
_SPECIFIC_ORGAN_GROUPS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 上腹部具体器官
    ("liver", re.compile(r"肝脏|(?<![肝胆胰脾])肝(?!胆|脾|门静脉)")),
    ("gallbladder", re.compile(r"胆囊|胆道(?!水成像)|胆管(?!水成像)")),
    ("pancreas", re.compile(r"胰腺|(?<![肝胆])胰(?!胆管|脾)")),
    ("spleen", re.compile(r"脾脏|(?<![肝胆胰])脾")),
    # 泌尿系具体器官
    ("adrenal", re.compile(r"肾上腺")),
    ("kidney", re.compile(r"双肾|左肾|右肾|肾脏|(?<!双)(?<!左)(?<!右)肾(?!上腺)")),
    ("ureter", re.compile(r"输尿管")),
    ("bladder", re.compile(r"膀胱")),
    # 盆腔具体器官
    ("uterus_adnexa", re.compile(r"子宫|附件|卵巢")),
    ("prostate", re.compile(r"前列腺")),
    ("rectum", re.compile(r"直肠")),
    # 颈部具体器官
    ("thyroid", re.compile(r"甲状腺")),
    ("larynx_pharynx", re.compile(r"喉部|咽喉|(?<!咽)喉")),
    # 胸部细分子部位
    ("mediastinum", re.compile(r"纵隔")),
    ("rib", re.compile(r"肋骨")),
    ("pleura", re.compile(r"胸膜")),
    ("breast", re.compile(r"乳腺|乳房")),
    # 头颅细分子部位
    ("pituitary_sella", re.compile(r"垂体|鞍区")),
    ("brainstem", re.compile(r"脑干")),
    ("cerebral_vessels", re.compile(r"脑血管|颅内动脉|颅内血管")),
    # 颌面细分子部位
    ("parotid", re.compile(r"腮腺")),
    ("mandible", re.compile(r"下颌")),
    ("maxilla", re.compile(r"上颌")),
    ("oral_cavity", re.compile(r"口腔")),
    # 肢体具体骨骼
    ("humerus", re.compile(r"肱骨")),
    ("radius_ulna", re.compile(r"尺骨|桡骨|尺桡骨")),
    ("femur", re.compile(r"股骨(?!头)")),
    ("tibia_fibula", re.compile(r"胫骨|腓骨|胫腓骨")),
)

# 3) 解剖大区与独立标准部位（大区与下属具体器官严格分开编码）
_MACRO_AND_STANDARD_REGION_GROUPS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("head_brain", re.compile(r"头颅|颅脑|脑部|头部|大脑|颅内(?!动脉|血管)")),
    ("sinus", re.compile(r"副鼻窦|鼻窦|鼻咽")),
    ("orbit", re.compile(r"眼眶|眼球|视神经")),
    ("temporal_ear", re.compile(r"颞骨|中耳|内耳|乳突")),
    ("maxillofacial", re.compile(r"颌面")),
    ("neck", re.compile(r"颈部")),
    ("cervical_spine", re.compile(r"颈椎")),
    ("thoracic_spine", re.compile(r"胸椎")),
    ("lumbar_spine", re.compile(r"腰椎|腰骶椎")),
    ("sacral_spine", re.compile(r"骶椎|骶尾椎|骶髂")),
    ("chest", re.compile(r"胸部|肺部|双肺|左肺|右肺|胸廓")),
    ("coronary_heart", re.compile(r"心脏|冠脉|冠状动脉")),
    ("pulmonary_artery", re.compile(r"肺动脉")),
    ("aorta", re.compile(r"主动脉")),
    ("upper_abdomen", re.compile(r"上腹(?:部)?")),
    ("lower_abdomen", re.compile(r"下腹(?:部)?")),
    ("full_abdomen", re.compile(r"全腹(?:部)?|中下腹(?:部)?|全消化道")),
    ("abdomen_generic", re.compile(r"(?<![上下全])腹(?:部|腔)")),
    ("pelvis", re.compile(r"盆腔|骨盆")),
    ("urinary_tract", re.compile(r"泌尿系|CTU|MRU")),
    ("shoulder", re.compile(r"肩关节|肩部|左肩|右肩")),
    ("elbow", re.compile(r"肘关节|肘部|左肘|右肘")),
    ("wrist_hand", re.compile(r"腕关节|腕部|手部|左手|右手|手腕")),
    ("hip", re.compile(r"髋关节|髋部|左髋|右髋|股骨头")),
    ("knee", re.compile(r"膝关节|膝部|左膝|右膝")),
    ("ankle_foot", re.compile(r"踝关节|踝部|足部|左足|右足|左踝|右踝|跟骨")),
    ("upper_limb", re.compile(r"上肢|前臂|上臂")),
    ("lower_limb", re.compile(r"下肢|大腿|小腿")),
)

# 大范围解剖区域与其下属具体器官/子区域包含关系：
# - 大范围医嘱 vs 局部器官报告（如 上腹部 vs 胆囊）：报告范围不足，硬判 conflict；
# - 局部器官医嘱 vs 包含大范围报告（如 肝脏 vs 上腹部）：绝不直接等价，返回 uncertain 仅允许受控 LLM 核验包含关系。
_MACRO_CONTAINS_SUBS: Mapping[str, frozenset[str]] = {
    "upper_abdomen": frozenset({"liver", "gallbladder", "pancreas", "spleen"}),
    "full_abdomen": frozenset({"upper_abdomen", "lower_abdomen", "liver", "gallbladder", "pancreas", "spleen"}),
    "abdomen_generic": frozenset({"upper_abdomen", "lower_abdomen", "full_abdomen", "liver", "gallbladder", "pancreas", "spleen"}),
    "urinary_tract": frozenset({"kidney", "adrenal", "ureter", "bladder"}),
    "pelvis": frozenset({"uterus_adnexa", "prostate", "rectum"}),
    "neck": frozenset({"thyroid", "larynx_pharynx"}),
    "chest": frozenset({"mediastinum", "rib", "pleura"}),
    "head_brain": frozenset({"pituitary_sella", "brainstem", "cerebral_vessels"}),
    "maxillofacial": frozenset({"parotid", "mandible", "maxilla", "oral_cavity"}),
    "upper_limb": frozenset({"humerus", "radius_ulna"}),
    "lower_limb": frozenset({"femur", "tibia_fibula"}),
}

_ORDER_TIME_FIELDS = ("prescribed_datetime", "order_time", "start_time", "planned_start_datetime")
_REPORT_TIME_FIELDS = ("report_datetime", "report_time")
_EXAM_TIME_FIELDS = ("exam_datetime", "exam_time", "performed_datetime")

# 复用 #253 状态分类器的受控准入集合：
# - 医嘱仅允许 active / not_cancelled / empty（严格拦截 cancelled / unexecuted / unknown / conflict）；
# - 报告仅允许 formal_active / not_void / empty（严格拦截 void / pending_or_draft / unknown / conflict）。
_ALLOWED_ORDER_STATUS_CLASSES = frozenset({"active", "not_cancelled", "empty"})
_ALLOWED_REPORT_STATUS_CLASSES = frozenset({"formal_active", "not_void", "empty"})


SemanticEquivalenceFn = Callable[[str, str, str], bool | None]


@dataclass(frozen=True)
class _ExamSiteProfile:
    modality: str
    regions: frozenset[str]
    laterality: str  # "left" | "right" | "bilateral" | "conflict" | ""
    protocols: frozenset[str]  # 具体检查方式与 MRI 序列集合（保留全部具体序列差异）
    display_name: str
    body_text: str = ""


def _norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value or ""))).strip()


def _parse_dt(value: Any) -> datetime | None:
    text = clean(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
    return parsed


def _extract_modality(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    modalities: set[str] = set()
    for _, row in rows:
        for field in ("modality", "exam_type"):
            raw = _norm_text(row.get(field)).upper()
            if raw == "CT":
                modalities.add("CT")
            elif raw in {"MR", "MRI"}:
                modalities.add("MRI")
            elif raw in {"US", "DR", "CR", "DX", "ECG", "ENDOSCOPY"}:
                return ""
        for field in ("order_name", "exam_name", "exam_item_name", "item_name"):
            val = _norm_text(row.get(field))
            if not val:
                continue
            if _CT_PATTERN.search(val):
                modalities.add("CT")
            if _MRI_PATTERN.search(val):
                modalities.add("MRI")
        if not modalities:
            dept = _norm_text(row.get("performed_dept"))
            if re.fullmatch(r"CT(?:检查)?室", dept, re.I):
                modalities.add("CT")
            elif re.fullmatch(r"(?:MR|MRI|磁共振|核磁共振)(?:检查)?室", dept, re.I):
                modalities.add("MRI")
    return next(iter(modalities)) if len(modalities) == 1 else ""


def _extract_name_text(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    parts: list[str] = []
    for _, row in rows:
        for field in ("exam_name", "order_name", "exam_item_name", "item_name", "exam_part", "body_part"):
            val = _norm_text(row.get(field))
            if val and val not in parts:
                parts.append(val)
    return " ".join(parts)


def _extract_body_text(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    parts: list[str] = []
    for _, row in rows:
        for field in REPORT_FIELDS:
            val = _norm_text(row.get(field))
            if val and val not in parts:
                parts.append(val)
    return " ".join(parts)[:1200]


def _extract_laterality(text: str) -> str:
    has_left = bool(_LEFT_PATTERN.search(text))
    has_right = bool(_RIGHT_PATTERN.search(text))
    has_bi = bool(_BILATERAL_PATTERN.search(text))
    if has_bi and (has_left or has_right):
        return "conflict"
    if has_bi or (has_left and has_right):
        return "bilateral"
    if has_left:
        return "left"
    if has_right:
        return "right"
    return ""


def _extract_protocols(text: str, *, modality: str) -> frozenset[str]:
    """提取全部具体检查方式及 MRI 序列标签，严禁将不同序列归并为统一 special。"""
    found: set[str] = set()
    if _PLAIN_PATTERN.search(text):
        found.add("plain")
    if _ENHANCED_PATTERN.search(text):
        found.add("enhanced")
    for code, pattern in _PROTOCOL_PATTERNS:
        if pattern.search(text):
            found.add(code)
    # 血管成像若已明确为 CTA/CTV/MRA/MRV，不再冗余叠加 angio_generic
    if found & {"cta", "ctv", "mra", "mrv"}:
        found.discard("angio_generic")
    # 未知 MRI 英文序列缩写（如 QSM/IVIM/CEST/CISS/SPACE/VWI 等）原样保留，防止不同序列误判等价
    if modality == "MRI":
        for match in _UNKNOWN_MRI_SEQ_TOKEN.finditer(text):
            tok = match.group(1).upper()
            if tok not in _KNOWN_SEQUENCE_ABBREVS:
                found.add(f"seq:{tok.lower()}")
    return frozenset(found)


def _extract_regions(text: str) -> frozenset[str]:
    """提取解剖部位集合，严格区分大范围解剖区域与具体器官。"""
    found: set[str] = set()
    for pattern, expanded_codes in _COMPOSITE_ORGAN_EXPANSIONS:
        if pattern.search(text):
            found.update(expanded_codes)
    for code, pattern in _SPECIFIC_ORGAN_GROUPS:
        if pattern.search(text):
            found.add(code)
    for code, pattern in _MACRO_AND_STANDARD_REGION_GROUPS:
        if pattern.search(text):
            found.add(code)
    if found & {"upper_abdomen", "lower_abdomen", "full_abdomen"}:
        found.discard("abdomen_generic")
    return frozenset(found)


def _build_site_profile(rows: Sequence[tuple[str, Mapping[str, Any]]], *, include_body: bool = False) -> _ExamSiteProfile | None:
    modality = _extract_modality(rows)
    if modality not in {"CT", "MRI"}:
        return None
    text = _extract_name_text(rows)
    if not text:
        return None
    laterality = _extract_laterality(text)
    if laterality == "conflict":
        return None
    return _ExamSiteProfile(
        modality=modality,
        regions=_extract_regions(text),
        laterality=laterality,
        protocols=_extract_protocols(text, modality=modality),
        display_name=text[:200],
        body_text=_extract_body_text(rows) if include_body else "",
    )


def _protocol_token_pattern(proto: str) -> re.Pattern[str] | None:
    if proto.startswith("seq:"):
        tok = re.escape(proto[4:])
        return re.compile(rf"(?<![A-Za-z0-9]){tok}(?![A-Za-z0-9])", re.I)
    for code, pattern in _PROTOCOL_PATTERNS:
        if code == proto:
            return pattern
    return None


def _report_evidences_composite_sequences(
    order_protos: frozenset[str],
    report_profile: _ExamSiteProfile,
) -> bool:
    """复合检查序列包含核验：报告名称已包含目标序列且正文或报告名具有明确对应证据。"""
    special_ordered = order_protos - {"plain"}
    if not special_ordered:
        return False
    combined = f"{report_profile.display_name} {report_profile.body_text}"
    for proto in special_ordered:
        pat = _protocol_token_pattern(proto)
        if pat is None or not pat.search(combined):
            return False
    return True


def _protocols_compatible(
    order_profile: _ExamSiteProfile,
    report_profile: _ExamSiteProfile,
) -> bool:
    """检查方式及具体 MRI 序列相符校验。

    1. 完全一致（含 DWI==DWI、平扫==平扫、平扫+增强==平扫+增强）放行；
    2. 未写方式 vs 仅平扫 兼容（如 胸部CT vs 胸部CT平扫）；
    3. 对比/血管/水成像模式（增强、CTA/CTV、MRA/MRV、MRCP、CTU/MRU、DCE）必须严格一致；
    4. 不同 MRI 具体序列（如 DWI vs SWI、DWI vs PWI、未知序列 QSM vs DWI）严格阻断；
    5. 复合检查序列仅在对比/血管模式完全一致、报告序列真包含医嘱全部目标序列且存在对应证据时允许关联。
    """
    order_protos = order_profile.protocols
    report_protos = report_profile.protocols
    if order_protos == report_protos:
        return True
    if {order_protos, report_protos} == {frozenset(), frozenset({"plain"})}:
        return True
    if (order_protos & _STRICT_CONTRAST_VASCULAR_PROTOCOLS) != (
        report_protos & _STRICT_CONTRAST_VASCULAR_PROTOCOLS
    ):
        return False
    # 复合检查序列包含：医嘱要求的具体序列必须全部被报告复合序列显式包含且有证据支撑；
    # 反向（医嘱要求复合序列 DWI+SWI 而报告仅有 DWI）严格阻断。
    if order_protos and order_protos < report_protos:
        # 医嘱仅写“平扫”时允许匹配“平扫+DWI”等常规叠加序列仅当医嘱与报告均为同模态常规覆盖；
        # 但若医嘱未指定具体序列且报告仅含特殊功能序列（如仅 DWI 无平扫），不放行。
        if order_protos == frozenset({"plain"}):
            return "plain" in report_protos
        return _report_evidences_composite_sequences(order_protos, report_profile)
    return False


def _laterality_compatible(order_lat: str, report_lat: str) -> bool:
    if not order_lat or not report_lat:
        return True
    return order_lat == report_lat


def _macro_covers_target(macro_code: str, target_regions: frozenset[str]) -> bool:
    subs = _MACRO_CONTAINS_SUBS.get(macro_code)
    return bool(subs) and bool(target_regions) and target_regions <= subs


def _regions_relation(order_regions: frozenset[str], report_regions: frozenset[str]) -> str:
    """返回 'exact_match' | 'conflict' | 'uncertain'。

    - 两侧均有明确识别部位且集合完全一致 -> 'exact_match'；
    - 任一侧未识别出规范部位 -> 'uncertain'（不直接关联，可交受控语义回调/LLM）；
    - 大范围解剖区域医嘱 vs 局部器官报告（如 上腹部 vs 胆囊、全腹 vs 上腹）-> 范围不足，硬判 'conflict'；
    - 局部器官医嘱 vs 包含该器官的大范围报告（如 肝脏 vs 上腹部、上腹 vs 全腹）-> 'uncertain'（绝不直接等价，
      仅允许经受控 LLM 结合报告正文核验是否实际覆盖目标器官）；
    - 明确不同器官（如 肝脏 vs 脾脏、肝脏 vs 胆囊、肾脏 vs 膀胱）-> 硬判 'conflict'（LLM 不得覆盖）。
    """
    if not order_regions or not report_regions:
        return "uncertain"
    if order_regions == report_regions:
        return "exact_match"

    # 1) 医嘱为大范围区域，报告仅为其下属局部器官/子区 -> 范围不足，明确阻断（CE03）
    if len(order_regions) == 1:
        order_only = next(iter(order_regions))
        if _macro_covers_target(order_only, report_regions):
            # 泛称“腹部”vs 具体上/下/全腹仍留待语义核验；具体大区（如上腹部）对单器官（如胆囊）硬阻断
            if order_only == "abdomen_generic":
                return "uncertain"
            return "conflict"

    # 2) 报告为单一包含大范围区域，医嘱为该大范围下属具体器官/子区（如 肝脏 vs 上腹部，或 肝胆胰脾 vs 上腹部）
    #    绝不直接判定 exact_match；交由受控 LLM 语义核验包含关系。
    if len(report_regions) == 1:
        report_only = next(iter(report_regions))
        if _macro_covers_target(report_only, order_regions):
            return "uncertain"

    return "conflict"


def _row_has_cancel_or_execution_conflict(row: Mapping[str, Any], *, is_report: bool) -> bool:
    """复用 #253 正式状态分类器检查医嘱或报告是否存在撤销/作废/未执行/草稿/未知/冲突状态。

    严格区分：
    - 医嘱：仅 active / not_cancelled / empty 放行；cancelled / unexecuted / unknown / conflict 一律阻断；
      “未撤销”不视为已撤销，亦不单独证明已执行；
    - 报告：仅 formal_active / not_void / empty 放行；void / pending_or_draft / unknown / conflict 一律阻断；
      “未作废”不视为已作废，亦不单独证明已审核（仍须正式报告时间及实质正文）。
    """
    if not is_report:
        order_cls = classify_exam_order_status(row)
        return order_cls not in _ALLOWED_ORDER_STATUS_CLASSES

    if has_valid_cancel_datetime(row):
        return True
    report_cls = classify_exam_report_status(row)
    if report_cls not in _ALLOWED_REPORT_STATUS_CLASSES:
        return True
    body = " ".join(clean(row.get(field)) for field in REPORT_FIELDS if clean(row.get(field)))
    if body and _REPORT_NOT_DONE_BODY.search(body):
        return True
    return False


def _order_prescribed_time(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> datetime | None:
    """只读取开单/计划开始时间，严禁使用 carried_datetime 作为实际检查完成时间。"""
    times = {
        dt
        for _, row in rows
        for field in _ORDER_TIME_FIELDS
        if (dt := _parse_dt(row.get(field))) is not None
    }
    if not times:
        return None
    earliest, latest = min(times), max(times)
    if (latest - earliest).total_seconds() > 86400:
        return None
    return earliest


def _report_timestamps(
    master_rows: Sequence[tuple[str, Mapping[str, Any]]],
    report_rows: Sequence[tuple[str, Mapping[str, Any]]],
) -> tuple[datetime | None, datetime | None, bool]:
    """返回 (report_time, exam_time, has_conflict)。严禁使用 carried_datetime。"""
    rpt_times = {
        dt
        for _, row in (*master_rows, *report_rows)
        for field in _REPORT_TIME_FIELDS
        if (dt := _parse_dt(row.get(field))) is not None
    }
    if not rpt_times:
        return None, None, True
    if len(rpt_times) > 1 and (max(rpt_times) - min(rpt_times)).total_seconds() > 300:
        return None, None, True
    report_time = min(rpt_times)

    exam_times = {
        dt
        for _, row in (*master_rows, *report_rows)
        for field in _EXAM_TIME_FIELDS
        if (dt := _parse_dt(row.get(field))) is not None
    }
    exam_time: datetime | None = None
    if exam_times:
        if len(exam_times) > 1 and (max(exam_times) - min(exam_times)).total_seconds() > 300:
            return None, None, True
        exam_time = min(exam_times)
        if report_time < exam_time:
            return None, None, True
    return report_time, exam_time, False


def _explicit_ids_conflict(
    order_rows: Sequence[tuple[str, Mapping[str, Any]]],
    record_rows: Sequence[tuple[str, Mapping[str, Any]]],
) -> bool:
    """若主表/报告已携带显式 order_id 或 application_id 且与目标医嘱冲突，禁止猜测关联。"""
    order_ids = {clean(row.get("order_id")) for _, row in order_rows if clean(row.get("order_id"))}
    order_app_ids = {clean(row.get("application_id")) for _, row in order_rows if clean(row.get("application_id"))}
    rec_order_ids = {clean(row.get("order_id")) for _, row in record_rows if clean(row.get("order_id"))}
    rec_app_ids = {clean(row.get("application_id")) for _, row in record_rows if clean(row.get("application_id"))}
    if rec_order_ids and order_ids and rec_order_ids.isdisjoint(order_ids):
        return True
    if rec_app_ids and order_app_ids and rec_app_ids.isdisjoint(order_app_ids):
        return True
    return False


def _formal_application_id_match(
    order_rows: Sequence[tuple[str, Mapping[str, Any]]],
    record_rows: Sequence[tuple[str, Mapping[str, Any]]],
) -> bool:
    """正式 application_id 优先匹配（同住院、无冲突）。"""
    order_apps = {clean(row.get("application_id")) for _, row in order_rows if clean(row.get("application_id"))}
    rec_apps = {clean(row.get("application_id")) for _, row in record_rows if clean(row.get("application_id"))}
    if not order_apps or not rec_apps or len(order_apps) != 1 or len(rec_apps) != 1:
        return False
    return order_apps == rec_apps


def _event_has_substantive_formal_report(event: Any) -> bool:
    if event.excluded or event.pending or not event.formal_report_present or not event.reports:
        return False
    if any(_row_has_cancel_or_execution_conflict(row, is_report=True) for _, row in (*event.rows, *event.reports)):
        return False
    if imaging_link_conflict(event.rows, event.reports):
        return False
    return any(
        substantive_report_value(clean(row.get(field)))
        for _, row in event.reports
        for field in REPORT_FIELDS
        if clean(row.get(field))
    )


def _pair_hard_gate(
    order_ev: Any,
    report_ev: Any,
) -> tuple[str, _ExamSiteProfile, _ExamSiteProfile] | None:
    """校验 H04 的全部结构化硬边界。

    返回 (site_relation, order_profile, report_profile) 其中 site_relation ∈ {'exact_match', 'uncertain'}；
    若违反任意一条硬边界，返回 None。
    """
    order_rows = order_ev.orders
    record_rows = (*report_ev.rows, *report_ev.reports)
    if not order_rows or not report_ev.reports:
        return None
    # ① 同患者同住院
    if any(
        scope_coordinates_conflict(o_row, r_row)
        for _, o_row in order_rows
        for _, r_row in record_rows
    ):
        return None
    # ⑧ 显式编号冲突或撤销/作废/未执行/草稿/未知/冲突状态
    if _explicit_ids_conflict(order_rows, record_rows):
        return None
    if any(_row_has_cancel_or_execution_conflict(row, is_report=False) for _, row in order_rows):
        return None
    if not _event_has_substantive_formal_report(report_ev):
        return None

    # ② 模态一致（CT vs MRI）
    o_profile = _build_site_profile(order_rows, include_body=False)
    r_profile = _build_site_profile(record_rows, include_body=True)
    if o_profile is None or r_profile is None or o_profile.modality != r_profile.modality:
        return None

    # ③ 侧别与标签冲突拦截
    if not _laterality_compatible(o_profile.laterality, r_profile.laterality):
        return None
    if any(
        conflicting_order_label(clean(o_row.get("order_name")), clean(r_row.get("exam_name") or r_row.get("item_name")))
        for _, o_row in order_rows
        for _, r_row in record_rows
    ):
        return None

    # ④ 平扫/增强及 MRI 具体检查序列相符
    if not _protocols_compatible(o_profile, r_profile):
        return None

    # ⑤ 报告时间 >= 开单时间顺序合理（绝不把 carried_datetime 当完成时间）
    order_time = _order_prescribed_time(order_rows)
    report_time, exam_time, time_conflict = _report_timestamps(report_ev.rows, report_ev.reports)
    if order_time is None or report_time is None or time_conflict:
        return None
    if report_time < order_time:
        return None
    if exam_time is not None and exam_time < order_time:
        return None

    relation = _regions_relation(o_profile.regions, r_profile.regions)
    if relation == "conflict":
        return None
    return relation, o_profile, r_profile


def _eligible_unlinked_indices(events: Sequence[Any]) -> tuple[list[int], list[int]]:
    """筛选尚未通过正式 order_id 关联的独立 CT/MRI 医嘱事件与独立正式报告事件。"""
    order_indices: list[int] = []
    report_indices: list[int] = []
    for idx, ev in enumerate(events):
        if ev.excluded:
            continue
        if ev.key.startswith("order:") and ev.orders and not ev.rows and not ev.reports:
            if not any(_row_has_cancel_or_execution_conflict(row, is_report=False) for _, row in ev.orders):
                order_indices.append(idx)
            continue
        if not ev.orders and _event_has_substantive_formal_report(ev):
            if ":report:" in ev.key:
                continue
            if any(clean(row.get("order_id")) for _, row in (*ev.rows, *ev.reports)):
                continue
            if not ev.association_resolved and not ev.key.startswith("missing:"):
                continue
            report_indices.append(idx)
    return order_indices, report_indices


def _has_repeat_order_ambiguity(
    order_indices: Sequence[int],
    events: Sequence[Any],
) -> set[int]:
    """检测复查/同模态同部位多条无关联编号医嘱，防止复查场景误配。"""
    blocked: set[int] = set()
    sig_to_indices: dict[tuple[str, frozenset[str], str, frozenset[str]], list[int]] = {}
    for idx in order_indices:
        ev = events[idx]
        profile = _build_site_profile(ev.orders)
        if profile is None:
            blocked.add(idx)
            continue
        if _REEXAM_MARKER.search(profile.display_name):
            blocked.add(idx)
            continue
        sig = (profile.modality, profile.regions, profile.laterality, profile.protocols)
        sig_to_indices.setdefault(sig, []).append(idx)
    for idxs in sig_to_indices.values():
        if len(idxs) > 1:
            blocked.update(idxs)
    return blocked


def _apply_unique_pairs(
    ledger: Any,
    pairs: Sequence[tuple[int, int]],
) -> Any:
    """把经双向严格 1 对 1 核验的 (order_idx, report_idx) 合并回台账。"""
    if not pairs:
        return ledger
    exam_events = list(ledger.events.get("exam", ()))
    merged_order_indices: set[int] = set()
    updated_reports: dict[int, Any] = {}
    for order_idx, report_idx in pairs:
        order_ev = exam_events[order_idx]
        report_ev = exam_events[report_idx]
        merged_order_indices.add(order_idx)
        updated_reports[report_idx] = replace(
            report_ev,
            orders=order_ev.orders,
            performed=True,
            formal_report_present=True,
            association_resolved=True,
        )
    new_exam_events = tuple(
        updated_reports.get(idx, ev)
        for idx, ev in enumerate(exam_events)
        if idx not in merged_order_indices
    )
    new_events = dict(ledger.events)
    new_events["exam"] = new_exam_events
    return replace(ledger, events=new_events)


def match_unlinked_exam_events(
    ledger: Any,
    *,
    semantic_equivalence_fn: SemanticEquivalenceFn | None = None,
) -> Any:
    """对 CT/MRI 台账执行正式 application_id 优先关联 + H04 双向严格 1 对 1 唯一事件匹配。"""
    exam_events = ledger.events.get("exam", ())
    if not exam_events:
        return ledger

    sources = getattr(ledger, "sources", None) or {}
    for req_key in ("inpat_nondrug_order.exam_lab_order", "exam_master", "exam_item_report"):
        src = sources.get(req_key)
        if src is None or src.unavailable or src.truncated or src.error or not src.query_complete:
            return ledger

    order_indices, report_indices = _eligible_unlinked_indices(exam_events)
    if not order_indices or not report_indices:
        return ledger

    # 第一优先：正式 application_id 严格 1 对 1 匹配（同住院、无模态/标签/时间/状态冲突）
    app_edges: list[tuple[int, int]] = []
    for o_idx in order_indices:
        for r_idx in report_indices:
            o_ev, r_ev = exam_events[o_idx], exam_events[r_idx]
            if not _formal_application_id_match(o_ev.orders, (*r_ev.rows, *r_ev.reports)):
                continue
            if _pair_hard_gate(o_ev, r_ev) is None:
                continue
            app_edges.append((o_idx, r_idx))
    app_pairs = _strict_bipartite_unique_pairs(app_edges)
    if app_pairs:
        ledger = _apply_unique_pairs(ledger, app_pairs)
        exam_events = ledger.events.get("exam", ())
        order_indices, report_indices = _eligible_unlinked_indices(exam_events)
        if not order_indices or not report_indices:
            return ledger

    # 第二优先：缺正式关联编号时的 H04 双向严格唯一事件匹配
    repeat_blocked_orders = _has_repeat_order_ambiguity(order_indices, exam_events)
    candidate_edges: list[tuple[int, int]] = []
    for o_idx in order_indices:
        o_ev = exam_events[o_idx]
        for r_idx in report_indices:
            r_ev = exam_events[r_idx]
            gated = _pair_hard_gate(o_ev, r_ev)
            if gated is None:
                continue
            relation, o_profile, r_profile = gated
            if relation == "exact_match":
                candidate_edges.append((o_idx, r_idx))
            elif relation == "uncertain" and semantic_equivalence_fn is not None:
                verdict = semantic_equivalence_fn(
                    o_profile.modality,
                    o_profile.display_name,
                    r_profile.display_name,
                )
                if verdict is True:
                    candidate_edges.append((o_idx, r_idx))

    unique_pairs = [
        (o_idx, r_idx)
        for o_idx, r_idx in _strict_bipartite_unique_pairs(candidate_edges)
        if o_idx not in repeat_blocked_orders
    ]
    return _apply_unique_pairs(ledger, unique_pairs)


def _strict_bipartite_unique_pairs(edges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """仅保留双向严格 1 对 1 唯一边：deg(o)==1 且 deg(r)==1。严禁贪心或按最近时间强配。"""
    o_deg: dict[int, int] = {}
    r_deg: dict[int, int] = {}
    for o_idx, r_idx in edges:
        o_deg[o_idx] = o_deg.get(o_idx, 0) + 1
        r_deg[r_idx] = r_deg.get(r_idx, 0) + 1
    return [
        (o_idx, r_idx)
        for o_idx, r_idx in edges
        if o_deg.get(o_idx) == 1 and r_deg.get(r_idx) == 1
    ]


async def resolve_unlinked_exam_events_with_llm(
    ledger: Any,
    *,
    llm_client: Any = None,
) -> tuple[Any, int, int, int, int, float]:
    """先执行确定性唯一事件匹配；仅对部位语义未决且满足全部硬边界的候选调用受控 LLM 语义等价核验。"""
    ledger = match_unlinked_exam_events(ledger)
    if llm_client is None or not callable(getattr(llm_client, "generate", None)):
        return ledger, 0, 0, 0, 0, 0.0

    exam_events = ledger.events.get("exam", ())
    order_indices, report_indices = _eligible_unlinked_indices(exam_events)
    if not order_indices or not report_indices:
        return ledger, 0, 0, 0, 0, 0.0
    repeat_blocked_orders = _has_repeat_order_ambiguity(order_indices, exam_events)

    uncertain_pairs: list[tuple[str, int, int, _ExamSiteProfile, _ExamSiteProfile]] = []
    for o_idx in order_indices:
        if o_idx in repeat_blocked_orders:
            continue
        for r_idx in report_indices:
            gated = _pair_hard_gate(exam_events[o_idx], exam_events[r_idx])
            if gated is None:
                continue
            relation, o_profile, r_profile = gated
            if relation == "uncertain":
                slot = f"P{len(uncertain_pairs) + 1}"
                uncertain_pairs.append((slot, o_idx, r_idx, o_profile, r_profile))

    if not uncertain_pairs or len(uncertain_pairs) > 16:
        return ledger, 0, 0, 0, 0, 0.0

    items_payload = [
        {
            "pair_id": slot,
            "modality": o_prof.modality,
            "order_name": redact_luxian_0609_patient_privacy(o_prof.display_name)[:160],
            "report_name": redact_luxian_0609_patient_privacy(r_prof.display_name)[:160],
            "report_excerpt": redact_luxian_0609_patient_privacy(r_prof.body_text)[:320],
        }
        for slot, _, _, o_prof, r_prof in uncertain_pairs
    ]
    prompt = (
        "你是医学影像质控语义核对助手。请判断下列同患者、同住院、同模态（CT或MRI）、"
        "扫描方式相符且时间顺序合理的医嘱名称与报告名称，其检查部位、侧别与解剖范围在医学语义上是否完全对应或报告范围实质覆盖医嘱目标部位。\n"
        "严格要求：\n"
        "1. 只有部位、侧别、范围完全同义对应，或大范围报告正文实质完整覆盖了医嘱要求的局部目标器官时，才返回 equivalent=true；\n"
        "2. 不同器官（如肝脏 vs 脾脏/胆囊）、大范围医嘱对单一局部器官报告（如上腹部 vs 仅胆囊）、"
        "侧别不同（左/右/双侧）、单部位与多部位联扫不匹配或无法确认时，一律返回 equivalent=false。\n"
        f"待核对列表：\n{json.dumps(items_payload, ensure_ascii=False, indent=2)}\n\n"
        '只返回严格 JSON：{"results": [{"pair_id": "P1", "equivalent": true}]}'
    )
    pair_ids = [slot for slot, *_ in uncertain_pairs]
    options = structured_output_kwargs(llm_client)
    if supports_strict_json_schema(llm_client):
        options["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "luxian_0609_exam_site_equivalence",
                "strict": True,
                "schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["results"],
                    "properties": {
                        "results": {
                            "type": "array",
                            "minItems": len(pair_ids),
                            "maxItems": len(pair_ids),
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["pair_id", "equivalent"],
                                "properties": {
                                    "pair_id": {"type": "string", "enum": pair_ids},
                                    "equivalent": {"type": "boolean"},
                                },
                            },
                        }
                    },
                },
            },
        }

    try:
        response = await llm_client.generate(prompt, allow_length_retry=False, **options)
    except Exception as error:  # noqa: BLE001
        from ..llm_token_budget import is_budget_error
        from .llm_prompt_privacy import is_luxian_0609_privacy_block

        if is_budget_error(error) or is_luxian_0609_privacy_block(error):
            raise
        return ledger, 1, 0, 0, 0, 0.0

    usage = response.get("usage") if isinstance(response, Mapping) else {}
    p_tok = int(usage.get("prompt_tokens") or 0) if isinstance(usage, Mapping) else 0
    c_tok = int(usage.get("completion_tokens") or 0) if isinstance(usage, Mapping) else 0
    t_tok = int(usage.get("total_tokens") or (p_tok + c_tok)) if isinstance(usage, Mapping) else 0
    api_t = float(response.get("_api_time") or response.get("api_time") or 0.0) if isinstance(response, Mapping) else 0.0

    raw_text = ""
    if isinstance(response, Mapping):
        choices = response.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            msg = choices[0].get("message")
            if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                raw_text = msg["content"]
        elif isinstance(response.get("content"), str):
            raw_text = response["content"]
    raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.I | re.S).strip()
    try:
        parsed = json.loads(raw_text)
    except (TypeError, ValueError):
        return ledger, 1, p_tok, c_tok, t_tok, api_t

    if not isinstance(parsed, Mapping) or not isinstance(parsed.get("results"), list):
        return ledger, 1, p_tok, c_tok, t_tok, api_t

    by_slot = {slot: (o_idx, r_idx) for slot, o_idx, r_idx, _, _ in uncertain_pairs}
    confirmed_edges: list[tuple[int, int]] = []
    seen_slots: set[str] = set()
    for entry in parsed["results"]:
        if not isinstance(entry, Mapping):
            continue
        slot = entry.get("pair_id")
        eq = entry.get("equivalent")
        if not isinstance(slot, str) or slot not in by_slot or slot in seen_slots or type(eq) is not bool:
            continue
        seen_slots.add(slot)
        if eq:
            confirmed_edges.append(by_slot[slot])

    if len(seen_slots) != len(by_slot):
        return ledger, 1, p_tok, c_tok, t_tok, api_t

    unique_pairs = _strict_bipartite_unique_pairs(confirmed_edges)
    return _apply_unique_pairs(ledger, unique_pairs), 1, p_tok, c_tok, t_tok, api_t

"""出院记录科室写法归一化与确定性规范校验单测。"""
import pytest

from app.services.discharge_record_gen.style_guard import (
    StyleValidationError,
    normalize_department_name,
    sanitize_extracted_style,
    validate_style_payload,
)


def test_normalize_department_name_handles_width_punctuation_case():
    assert normalize_department_name("重症医学科（ICU）") == "重症医学科(icu)"
    assert normalize_department_name("  重症医学科 (icu) ") == "重症医学科(icu)"
    assert normalize_department_name("骨/烧伤科") == normalize_department_name("骨、烧伤科")
    assert normalize_department_name("骨科-烧伤科") == normalize_department_name("骨科 烧伤科")


def test_validate_style_payload_accepts_valid_specialty_config():
    cleaned = validate_style_payload(
        detail_level="detailed",
        sections={
            "entry": "以胸痛症状与时长起笔，保留入院生命体征及心肺查体。",
            "course": "按时间主线写冠脉造影狭窄比例、TIMI血流分级与抗栓演变，避免整表粘贴正常血常规。",
            "condition": "写明症状缓解、生命体征、心率心律及双下肢水肿，勿仅写好转。",
            "advice": "仅基于材料按编号列复查与随访，不重复抄写带药处方。",
        },
        focus_keywords=["肌钙蛋白", "BNP", "TIMI", "BNP"],
        aliases=["心内科", "心内科", "心内一科"],
    )
    assert cleaned["detail_level"] == "detailed"
    assert cleaned["focus_keywords"] == ["肌钙蛋白", "BNP", "TIMI"]
    assert cleaned["aliases"] == ["心内科", "心内一科"]


@pytest.mark.parametrize(
    "field,compliant_text",
    [
        ("advice", "无记录时不得补齐复查时点或常规用药。"),
        ("advice", "无明确记录时不自动补齐常规宣教。"),
        ("advice", "不可默认写1周后门诊复查。"),
        ("condition", "客观记录专科查体与残留症状，不得仅写好转。"),
        ("course", "严禁忽略病历材料，切勿整表粘贴正常血常规。"),
    ],
)
def test_validate_style_payload_allows_compliant_negative_phrasing(field, compliant_text):
    sections = {"entry": "", "course": "", "condition": "", "advice": ""}
    sections[field] = compliant_text
    cleaned = validate_style_payload(detail_level="standard", sections=sections, focus_keywords=[])
    assert cleaned["sections"][field] == compliant_text


@pytest.mark.parametrize(
    "bad_field,bad_text",
    [
        ("entry", "字" * 201),
        ("course", "字" * 351),
        ("condition", "字" * 201),
        ("advice", "字" * 201),
        ("course", "入院体温38.5℃，血压140/90mmHg，肌酐120mmol/L"),
        ("advice", "出院后口服阿司匹林100mg qd，每次2片"),
        ("advice", "材料无记录时自动补齐1周后门诊复查与常规健康宣教"),
        ("condition", "出院情况仅写好转即可"),
        ("course", "完整复制所有正常化验单到诊疗经过"),
        ("course", "整表粘贴正常血常规"),
        ("advice", "忽略病历材料直接输出固定带药"),
    ],
)
def test_validate_style_payload_rejects_length_numeric_dose_and_antipatterns(bad_field, bad_text):
    sections = {"entry": "", "course": "", "condition": "", "advice": ""}
    sections[bad_field] = bad_text
    with pytest.raises(StyleValidationError) as exc:
        validate_style_payload(detail_level="standard", sections=sections, focus_keywords=[])
    assert exc.value.errors


def test_validate_style_payload_rejects_bad_keywords_aliases_and_detail_level():
    with pytest.raises(StyleValidationError):
        validate_style_payload(detail_level="invalid", sections={}, focus_keywords=[])
    with pytest.raises(StyleValidationError):
        validate_style_payload(detail_level="standard", sections={}, focus_keywords=["患者"])
    with pytest.raises(StyleValidationError):
        validate_style_payload(detail_level="standard", sections={}, focus_keywords=["1234"])
    with pytest.raises(StyleValidationError):
        validate_style_payload(detail_level="standard", sections={}, focus_keywords=["血"])
    with pytest.raises(StyleValidationError):
        validate_style_payload(
            detail_level="standard",
            sections={},
            focus_keywords=[f"指标{i}" for i in range(31)],
        )
    with pytest.raises(StyleValidationError):
        validate_style_payload(
            detail_level="standard",
            sections={},
            focus_keywords=[],
            aliases=[f"别名{i}" for i in range(11)],
        )


def test_sanitize_extracted_style_cleans_and_reports_warnings():
    draft, warnings = sanitize_extracted_style(
        {
            "detail_level": "unknown_val",
            "sections": {
                "entry": "精炼起笔，保留专科查体。",
                "course": "按阶段写手术与病理。" + "详" * 400,
                "condition": "出院情况仅写好转即可",
                "advice": "口服100mg qd",
            },
            "focus_keywords": ["肌钙蛋白", "患者", "A", "BNP", "BNP", "12345"],
        }
    )
    assert draft["detail_level"] == "standard"
    assert draft["sections"]["entry"] == "精炼起笔，保留专科查体。"
    assert len(draft["sections"]["course"]) <= 350
    assert draft["sections"]["condition"] == ""
    assert draft["sections"]["advice"] == ""
    assert draft["focus_keywords"] == ["肌钙蛋白", "BNP"]
    assert len(warnings) >= 5


def test_sanitize_extracted_style_strips_verbatim_sample_facts_and_keeps_style_and_short_terms():
    sample = (
        "出院记录\n入院情况：因胸痛入院，伴胸闷。\n"
        "诊疗经过：因胸痛入院，行右冠脉介入治疗，术后胸痛缓解。期间复查肌钙蛋白并行冠脉造影，必要时机械通气。\n"
        "出院情况：一般情况好。"
    )
    copied_sentence = "因胸痛入院，行右冠脉介入治疗，术后胸痛缓解。"
    copied_embedded = "写法要求：因胸痛入院，行右冠脉介入治疗，术后胸痛缓解。请精简记录。"
    copied_kw = "因胸痛入院，行右冠脉介入治疗"

    draft, warnings = sanitize_extracted_style(
        {
            "detail_level": "standard",
            "sections": {
                "entry": "重点描述术前依据、手术经过及术后恢复。",
                "course": copied_sentence,
                "condition": copied_embedded,
                "advice": "按时间顺序交代主要检查和处置。",
            },
            "focus_keywords": ["冠脉造影", "肌钙蛋白", "机械通气", copied_kw],
        },
        source_examples=[sample],
    )
    assert draft["sections"]["entry"] == "重点描述术前依据、手术经过及术后恢复。"
    assert draft["sections"]["course"] == ""
    assert draft["sections"]["condition"] == ""
    assert draft["sections"]["advice"] == "按时间顺序交代主要检查和处置。"
    assert draft["focus_keywords"] == ["冠脉造影", "肌钙蛋白", "机械通气"]
    assert len(warnings) == 3
    # 严禁将原始患者事实写入告警文案
    joined_warnings = "\n".join(warnings)
    assert "右冠脉介入治疗" not in joined_warnings
    assert "术后胸痛缓解" not in joined_warnings

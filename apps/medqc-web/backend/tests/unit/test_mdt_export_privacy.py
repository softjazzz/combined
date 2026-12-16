"""仅含合成身份、时间和剂量的院外材料用例。"""

from datetime import datetime, timezone

import pytest

from app.services.mdt_material.export_privacy import redact_external
from app.services.mdt_material.export_types import ExportBlocked

_ADMISSION = datetime(2026, 12, 30, 16, 10, tzinfo=timezone.utc)
_PATIENT = ("合成甲", "P-4567", "测试院区", "v11")
_STAFF = ("模拟乙", "Audit-987")


def redact(text: str) -> str:
    return redact_external(text, admission_time=_ADMISSION, patient_ids=_PATIENT, staff_names=_STAFF)


def test_authored_content_and_labels_are_redacted_without_erasing_clinical_values():
    text = (
        "测试院区，合 成甲病程，模拟乙医师记录。P-4567、V11、audit-987。\n"
        "病案号 XZ-789，住院号：A900，床号：12A，B03床。"
        "家庭住址：合成市模拟路9号，肌酐 142 μmol/L；机构：仿真院区。\n"
        "会诊医生：虚构丙，电话：138 0000 0000；11010120010101001X。用药 2.5 mg。"
    )
    cleaned = redact(text)
    for value in (
        *_PATIENT,
        *_STAFF,
        "合 成甲",
        "XZ-789",
        "A900",
        "12A",
        "B03",
        "模拟路",
        "仿真",
        "虚构丙",
        "138",
        "110101",
    ):
        assert value.lower() not in cleaned.lower()
    assert "医师" in cleaned
    assert "肌酐 142 μmol/L" in cleaned
    assert "用药 2.5 mg" in cleaned


def test_multiline_and_escaped_labels_and_unlabelled_hospital():
    cleaned = redact("病\n案号：\nZX-990；医师签名：\\n测试丁；某某市合成医院；床 号\\n+07。")
    assert all(part not in cleaned for part in ("ZX-990", "测试丁", "某某市", "07"))


def test_fullwidth_and_spaced_identifiers():
    text = "Ｐ－４５６７；身份证：110101 20010101 001X；患者病历号：V11。"
    assert redact(text) == "[已脱敏]；[已脱敏]；患者[已脱敏]。"


def test_shanghai_local_days_and_midnight_across_year():
    assert redact("2026-12-30T16:30:00Z") == "入院第 1 天 00:30:00"
    assert redact("2026-12-31 23:56") == "入院第 1 天 23:56"
    assert redact("2026年12月30日") == "入院前 1 天"
    for value in (
        "2027/1/2",
        "2027.01.02",
        "20270102",
        "2027年1月2日",
        "1月2日",
        "01-02",
    ):
        assert redact(value) == "入院第 3 天"
    assert redact("于1/2复查，1 / 2 08:00入院，1/2日") == (
        "于入院第 3 天复查，入院第 3 天 08:00入院，入院第 3 天"
    )


def test_distinguish_scores_and_fractions_from_dates_in_the_same_sentence():
    values = "肌力 4/5，合成评分 3/10，比例为1/3，VAS：2 / 10，4/5级，3/10分，1/2片"
    assert redact("1/2复查：" + values + "，日期 1/2") == "入院第 3 天复查：" + values + "，日期 入院第 3 天"
    assert redact("评分日期：1/2，肌力４／５。") == "评分日期：入院第 3 天，肌力4/5。"
    assert redact("1/2分娩，肌力恢复至4/5，占比小于1/2。") == "入院第 3 天分娩，肌力恢复至4/5，占比小于1/2。"
    assert redact("左侧肌力相当于 3/5。") == "左侧肌力相当于 3/5。"


def test_relative_day_ranges_do_not_turn_into_calendar_dates():
    text = "术后第1-2日复核。术后1-2日复查。甲药每次1片，疗程5-7日。住院第 3-5 日，入院第 2 - 4 天，术后第1-2日 10:00复查。"
    assert redact(text + "于1-2日复核。") == text + "于入院第 3 天复核。"
    assert redact("肌力维持于 3/5，评分维持于 3/10，病案首页提示复查。") == "肌力维持于 3/5，评分维持于 3/10，病案首页提示复查。"


@pytest.mark.parametrize(
    "text", ["1/2", "记录 4/5。", "合成项 3 / 10", "比例 1/2 09:00", "于1/2片", "1/2/2027"]
)
def test_ambiguous_short_dates_block_external_export(text):
    with pytest.raises(ExportBlocked):
        redact(text)


def test_short_dates_and_numeric_clinical_ranges():
    values = "2.5-5 mg，1-2片，1/2 片，4.0-10.0 ×10⁹/L，120/80 mmHg，SpO₂ 98%，肌酐 142 μmol/L"
    assert redact("01-02 10:00 " + values) == "入院第 3 天 10:00 " + values


def test_names_by_role_and_lab_abbreviations_after_dates():
    assert redact("01-02 LVEF 38%，王宁主治医师建议复查。") == "入院第 3 天 LVEF 38%，主治医师建议复查。"
    assert redact("肾内科会诊医师张明，复查。") == "肾内科会诊医师，复查。"


def test_do_not_infer_names_from_job_titles_or_dates_from_measurements():
    text = "主任医师查房记录，主管医生建议复查尿白细胞 2-3/HP，参考范围 4-10。"
    assert redact(text) == text
    assert redact("模拟乙主任医师，主管医师 张三 建议复查。") == "主任医师，主管医师 建议复查。"
    assert redact("住址: 合成市\n仿真街道 5号，床: A9，床位: 加23床") == "[已脱敏]，[已脱敏]，[已脱敏]"


def test_short_visit_numbers_only_redact_with_label():
    assert (
        redact_external(
            "就诊号 1，142，1 mg，肌酐 142 μmol/L",
            admission_time=_ADMISSION,
            patient_ids=(*_PATIENT, "1", "142"),
            staff_names=(),
        )
        == "[已脱敏]，142，1 mg，肌酐 142 μmol/L"
    )


@pytest.mark.parametrize(
    "text",
    [
        r"\u5408\u6210\u7532",
        "2026-02-31",
        "2026年12月",
        "2026-12-31 25:05",
        "病案号：",
        "住址：\n",
        "住址：合成市 用药 220 mg",
        "患者位于合成县合成村三组。",
    ],
)
def test_uncertain_values_block_without_echoing_original(text):
    with pytest.raises(ExportBlocked) as raised:
        redact("合成甲" + text)
    assert "合成甲" not in str(raised.value)
    assert text not in str(raised.value)


def test_missing_identity_blocks_even_when_no_visible_name():
    with pytest.raises(ExportBlocked):
        redact_external("待讨论", admission_time=_ADMISSION, patient_ids=(), staff_names=_STAFF)

"""公共检验趋势复用服务单元测试（覆盖 PRD V1.1 §4.3 与全部 AC-09 边界场景）。"""
from __future__ import annotations

import pytest

from app.services.clinical_lab_trends import (
    build_lab_trends,
    compare_trends_for_modules,
    format_trend_insertion,
    normalize_lab_item,
    normalize_specimen,
    normalize_unit,
    preserves_negated_trend_semantics,
    strip_lab_item_noise,
)


def _wrapped_lab(
    doc_id: str,
    item_name: str,
    result: str,
    *,
    unit: str = "",
    specimen: str = "全血",
    report_time: str = "2026-03-01 08:00:00",
    reference_range: str = "",
    abnormal_indicator: str = "",
    item_code: str = "",
    title: str = "检验报告",
    extra: dict | None = None,
) -> dict:
    raw = {
        "item_name": item_name,
        "item_code": item_code,
        "result": result,
        "unit": unit,
        "specimen": specimen,
        "report_time": report_time,
        "reference_range": reference_range,
        "abnormal_indicator": abnormal_indicator,
    }
    if extra:
        raw.update(extra)
    return {
        "document_id": doc_id,
        "document_type": "labtest_item_report",
        "title": title,
        "time": report_time,
        "raw": raw,
    }


def _flat_lab(
    doc_id: str,
    item_name: str,
    value: str,
    *,
    unit: str = "",
    specimen: str = "血清",
    record_time: str = "2026-03-01 08:00:00",
    reference_range: str = "",
    abnormal_indicator: str = "",
    item_code: str = "",
    source_title: str = "生化检验报告",
    extra: dict | None = None,
) -> dict:
    row = {
        "doc_type": "labtest_item_report",
        "document_id": doc_id,
        "source_title": source_title,
        "item_name": item_name,
        "item_code": item_code,
        "value": value,
        "unit": unit,
        "specimen": specimen,
        "record_time": record_time,
        "reference_range": reference_range,
        "abnormal_indicator": abnormal_indicator,
    }
    if extra:
        row.update(extra)
    return row


class TestNormalizer:
    def test_donghua_prefix_and_suffix_stripping(self):
        assert strip_lab_item_noise("*血红蛋白") == "血红蛋白"
        assert strip_lab_item_noise("＊癌胚抗原测定") == "癌胚抗原"
        assert strip_lab_item_noise("*凝血酶原时间测定") == "凝血酶原时间"
        assert strip_lab_item_noise("*纤维蛋白原定量检测") == "纤维蛋白原"
        assert strip_lab_item_noise("*C反应蛋白检测") == "C反应蛋白"

    @pytest.mark.parametrize(
        ("raw_name", "expected_id", "expected_name"),
        [
            ("*血红蛋白", "HGB", "血红蛋白"),
            ("HGB", "HGB", "血红蛋白"),
            ("*癌胚抗原测定", "CEA", "癌胚抗原"),
            ("CEA", "CEA", "癌胚抗原"),
            ("*细胞角蛋白19片段(CYFRA21-1)测定", "CYFRA21_1", "细胞角蛋白19片段"),
            ("CYFRA21-1", "CYFRA21_1", "细胞角蛋白19片段"),
            ("CA15-3", "CA15_3", "糖类抗原15-3"),
            ("*糖类抗原15-3定量", "CA15_3", "糖类抗原15-3"),
            ("HE4", "HE4", "人附睾蛋白4"),
            ("SCC", "SCC", "鳞状细胞癌相关抗原"),
            ("NSE", "NSE", "神经元特异性烯醇化酶"),
            ("ProGRP", "PROGRP", "胃泌素释放肽前体"),
            ("Fib", "FIB", "纤维蛋白原"),
            ("*纤维蛋白原测定", "FIB", "纤维蛋白原"),
            ("HCT", "HCT", "红细胞压积"),
            ("WBC", "WBC", "白细胞计数"),
            ("PLT", "PLT", "血小板计数"),
            ("LYMPH%", "LYMPH_PCT", "淋巴细胞百分数"),
            ("淋巴细胞百分比", "LYMPH_PCT", "淋巴细胞百分数"),
            ("CRP", "CRP", "C反应蛋白"),
            ("PCT", "PCT", "降钙素原"),
            ("Cr", "CR", "肌酐"),
            ("K+", "K", "钾"),
            ("Na+", "NA", "钠"),
            ("D-dimer", "D_DIMER", "D-二聚体"),
            ("*凝血酶原时间测定", "PT", "凝血酶原时间"),
        ],
    )
    def test_chinese_english_alias_mapping(self, raw_name: str, expected_id: str, expected_name: str):
        item = normalize_lab_item(raw_name)
        assert item is not None
        assert item.canonical_id == expected_id
        assert item.canonical_name == expected_name

    def test_similar_analytes_do_not_collide(self):
        assert normalize_lab_item("血红蛋白").canonical_id == "HGB"
        assert normalize_lab_item("糖化血红蛋白").canonical_id == "HBA1C"
        assert normalize_lab_item("平均红细胞血红蛋白量").canonical_id == "MCH"
        assert normalize_lab_item("平均红细胞血红蛋白浓度").canonical_id == "MCHC"
        assert normalize_lab_item("血小板压积(PCT)", unit="%").canonical_id == "PCT_PLT"
        assert normalize_lab_item("PCT", unit="%").canonical_id == "PCT_PLT"
        assert normalize_lab_item("PCT", unit="ng/mL").canonical_id == "PCT"
        # 复用短编码不得污染明确中文项目名
        assert normalize_lab_item("氧分压", item_code="HB").canonical_id == "PO2"

    def test_unit_normalization_is_explicit_and_case_sensitive(self):
        assert normalize_unit("ml") == "mL"
        assert normalize_unit("mL") == "mL"
        assert normalize_unit("ng/ml") == "ng/mL"
        assert normalize_unit("umol/L") == "μmol/L"
        assert normalize_unit("µmol/L") == "μmol/L"
        assert normalize_unit("ug/L") == "μg/L"
        assert normalize_unit("10^9/L") == "×10^9/L"
        # 严禁盲目 .lower()：S 与 s、mg/L 与 μg/L、g/L 与 mg/dL 严格区分
        assert normalize_unit("S") == "S"
        assert normalize_unit("s") == "s"
        assert normalize_unit("S") != normalize_unit("s")
        assert normalize_unit("mg/L") != normalize_unit("ug/L")
        assert normalize_unit("g/L") != normalize_unit("mg/dL")

    def test_specimen_normalization(self):
        assert normalize_specimen("尿") == "尿液"
        assert normalize_specimen("未注明") == ""
        assert normalize_specimen("全血") != normalize_specimen("血清")


class TestSixDimensionValidationAndTrends:
    def test_merges_donghua_star_suffix_and_aliases_across_formats(self):
        docs = [
            _wrapped_lab(
                "lab-1",
                "*血红蛋白",
                "105",
                unit="g/L",
                specimen="全血",
                report_time="2026-03-01 08:30:00",
                reference_range="115-150",
                abnormal_indicator="L",
                title="血常规",
            ),
            _flat_lab(
                "lab-2",
                "HGB",
                "130",
                unit="g/l",
                specimen="全血",
                record_time="2026-03-05 09:00:00",
                reference_range="115-150",
                abnormal_indicator="",
                source_title="复查血常规",
            ),
            _wrapped_lab(
                "lab-3",
                "*癌胚抗原测定",
                "8.5",
                unit="ng/ml",
                specimen="血清",
                report_time="2026-03-01 09:00:00",
                reference_range="0-5.0",
                abnormal_indicator="H",
                title="肿瘤标志物",
            ),
            _flat_lab(
                "lab-4",
                "CEA",
                "4.2",
                unit="ng/mL",
                specimen="血清",
                record_time="2026-03-06 09:00:00",
                reference_range="0-5.0",
                abnormal_indicator="N",
                source_title="肿瘤标志物复查",
            ),
        ]

        res = build_lab_trends(docs, admitted_at="2026-03-01")
        assert res["total_count"] == 2
        assert res["abnormal_count"] == 2
        assert res["unmerged_notes"] == []

        by_name = {item["canonical_name"]: item for item in res["items"]}
        hgb = by_name["血红蛋白"]
        assert hgb["point_count"] == 2
        assert hgb["raw_names"] == ["*血红蛋白", "HGB"]
        assert hgb["unit"] == "g/L"
        assert hgb["specimen"] == "全血"
        assert hgb["numeric_change"] == "105 -> 130 g/L (+25 g/L, +23.8%)"
        assert hgb["reference_shift"] == "偏低(L) -> 正常"
        assert hgb["clinical_direction"] == "回升至正常"
        assert hgb["source_document_ids"] == ["lab-1", "lab-2"]
        assert "2026-03-01" in hgb["insert_text"]
        assert "2026-03-05" in hgb["insert_text"]
        assert "血常规" in hgb["insert_text"]

        cea = by_name["癌胚抗原"]
        assert cea["point_count"] == 2
        assert cea["unit"] == "ng/mL"
        assert cea["reference_shift"] == "偏高(H) -> 正常"
        assert cea["clinical_direction"] == "下降至正常"

    def test_classic_polarity_guard_lymph_pct_low_to_normal_is_recovery(self):
        """经典防错：淋巴细胞百分数 14.9% (L) -> 20.4% (正常) 必须标为 回升至正常，绝不可标 加重。"""
        docs = [
            _wrapped_lab(
                "lym-1",
                "淋巴细胞百分数",
                "14.9",
                unit="%",
                specimen="全血",
                report_time="2026-03-02 07:30:00",
                reference_range="20.0-50.0",
                abnormal_indicator="L",
            ),
            _wrapped_lab(
                "lym-2",
                "LYMPH%",
                "20.4",
                unit="%",
                specimen="全血",
                report_time="2026-03-06 07:30:00",
                reference_range="20.0-50.0",
                abnormal_indicator="",
            ),
        ]

        res = build_lab_trends(docs)
        assert res["total_count"] == 1
        item = res["items"][0]
        assert item["canonical_name"] == "淋巴细胞百分数"
        assert item["numeric_change"] == "14.9% -> 20.4% (+5.5%)"
        assert item["reference_shift"] == "偏低(L) -> 正常"
        assert item["clinical_direction"] == "回升至正常"
        assert item["clinical_direction"] != "加重"
        assert item["is_abnormal_series"] is True

        # only_abnormal=True 仍保留由异常恢复正常的序列
        res_abn = build_lab_trends(docs, only_abnormal=True)
        assert len(res_abn["items"]) == 1

    def test_same_name_different_units_never_merged_and_explained(self):
        docs = [
            _wrapped_lab("u1", "血红蛋白", "120", unit="g/L", specimen="全血", report_time="2026-03-01 08:00:00"),
            _wrapped_lab("u2", "血红蛋白", "12.0", unit="mg/dL", specimen="全血", report_time="2026-03-02 08:00:00"),
            _wrapped_lab("u3", "C反应蛋白", "15", unit="mg/L", specimen="血清", report_time="2026-03-01 08:00:00"),
            _wrapped_lab("u4", "C反应蛋白", "15000", unit="ug/L", specimen="血清", report_time="2026-03-02 08:00:00"),
            _wrapped_lab("u5", "*凝血酶原时间测定", "12.5", unit="s", specimen="血浆", report_time="2026-03-01 08:00:00"),
            _wrapped_lab("u6", "*凝血酶原时间测定", "13.0", unit="S", specimen="血浆", report_time="2026-03-02 08:00:00"),
        ]

        res = build_lab_trends(docs)
        assert res["total_count"] == 6
        assert all(item["point_count"] == 1 for item in res["items"])
        notes_joined = "\n".join(res["unmerged_notes"])
        assert "血红蛋白" in notes_joined and "g/L" in notes_joined and "mg/dL" in notes_joined
        assert "C反应蛋白" in notes_joined and "mg/L" in notes_joined and "μg/L" in notes_joined
        assert "凝血酶原时间" in notes_joined and "s" in notes_joined and "S" in notes_joined

    def test_same_name_different_specimens_never_merged_and_empty_specimen_isolated(self):
        docs = [
            _wrapped_lab("s1", "白蛋白", "38", unit="g/L", specimen="血清", report_time="2026-03-01 08:00:00"),
            _wrapped_lab("s2", "白蛋白", "2.1", unit="g/L", specimen="尿液", report_time="2026-03-02 08:00:00"),
            _wrapped_lab("s3", "白蛋白", "36", unit="g/L", specimen="", report_time="2026-03-03 08:00:00"),
            _wrapped_lab("s4", "白蛋白", "39", unit="g/L", specimen="", report_time="2026-03-04 08:00:00"),
        ]

        res = build_lab_trends(docs)
        assert res["total_count"] == 3
        by_spec = {item["specimen"]: item for item in res["items"]}
        assert by_spec["血清"]["point_count"] == 1
        assert by_spec["尿液"]["point_count"] == 1
        # 空标本同组可合并，但绝不与明确标本混并
        assert by_spec[""]["point_count"] == 2
        assert any("白蛋白" in n and "不同标本" in n for n in res["unmerged_notes"])

    def test_inequality_zero_baseline_and_non_numeric_never_produce_percentage_or_multiple(self):
        docs = [
            # 不等号 <0.01 -> 0.15
            _wrapped_lab(
                "i1",
                "肌钙蛋白I",
                "<0.01",
                unit="ng/mL",
                specimen="血清",
                report_time="2026-03-01 08:00:00",
                reference_range="<0.04",
                abnormal_indicator="N",
            ),
            _wrapped_lab(
                "i2",
                "肌钙蛋白I",
                "0.15",
                unit="ng/mL",
                specimen="血清",
                report_time="2026-03-02 08:00:00",
                reference_range="<0.04",
                abnormal_indicator="H",
            ),
            # 不等号 >500 -> <=0.5
            _wrapped_lab("i3", "D-dimer", ">500", unit="ng/mL", specimen="血浆", report_time="2026-03-01 08:00:00", abnormal_indicator="H"),
            _wrapped_lab("i4", "D-二聚体", "<=0.5", unit="ng/mL", specimen="血浆", report_time="2026-03-03 08:00:00", abnormal_indicator="N"),
            # 零基数 0 -> 12.5
            _wrapped_lab(
                "z1",
                "降钙素原",
                "0",
                unit="ng/mL",
                specimen="血清",
                report_time="2026-03-01 08:00:00",
                reference_range="0-0.5",
                abnormal_indicator="N",
            ),
            _wrapped_lab(
                "z2",
                "PCT",
                "12.5",
                unit="ng/mL",
                specimen="血清",
                report_time="2026-03-03 08:00:00",
                reference_range="0-0.5",
                abnormal_indicator="H",
            ),
            # 非纯数值
            _wrapped_lab("q1", "尿隐血", "阴性", unit="", specimen="尿液", report_time="2026-03-01 08:00:00"),
            _wrapped_lab("q2", "尿隐血", "阳性", unit="", specimen="尿液", report_time="2026-03-02 08:00:00", abnormal_indicator="阳性"),
        ]

        res = build_lab_trends(docs)
        by_name = {item["canonical_name"]: item for item in res["items"]}

        for name in ("肌钙蛋白I", "D-二聚体", "降钙素原", "尿隐血"):
            item = by_name[name]
            assert item["clinical_direction"] == "仅展示原值"
            assert "%" not in item["numeric_change"]
            assert "仅展示原值" in item["numeric_change"]
            assert item["warnings"]
            # 不应生成“X倍”或“+XX%”
            assert "%" not in item["insert_text"]

        assert "基数为0" in by_name["降钙素原"]["numeric_change"]
        assert "不等号" in by_name["肌钙蛋白I"]["numeric_change"]

    def test_reference_range_change_records_warning(self):
        docs = [
            _wrapped_lab(
                "r1",
                "血红蛋白",
                "120",
                unit="g/L",
                specimen="全血",
                report_time="2026-03-01 08:00:00",
                reference_range="115-150",
            ),
            _wrapped_lab(
                "r2",
                "血红蛋白",
                "125",
                unit="g/L",
                specimen="全血",
                report_time="2026-03-05 08:00:00",
                reference_range="130-175",
                abnormal_indicator="L",
            ),
        ]

        res = build_lab_trends(docs)
        item = res["items"][0]
        assert any("参考区间" in w and "115-150" in w and "130-175" in w for w in item["warnings"])
        assert "参考区间有变更" in item["insert_text"]

    def test_excludes_void_unaudited_superseded_and_pre_admission_records(self):
        docs = [
            # 入院前记录应排除
            _wrapped_lab("pre", "Cr", "70", unit="umol/L", specimen="血清", report_time="2026-02-20 08:00:00"),
            # 作废与未审核记录应排除
            _wrapped_lab(
                "void-1",
                "Cr",
                "999",
                unit="umol/L",
                specimen="血清",
                report_time="2026-03-02 08:00:00",
                extra={"report_status": "作废"},
            ),
            _wrapped_lab(
                "unaudit-1",
                "Cr",
                "888",
                unit="umol/L",
                specimen="血清",
                report_time="2026-03-02 09:00:00",
                extra={"document_status": "未审核"},
            ),
            # 同 test_id 冲突旧版与审核新版：只保留新版
            _wrapped_lab(
                "v1",
                "Cr",
                "140",
                unit="umol/L",
                specimen="血清",
                report_time="2026-03-01 10:00:00",
                reference_range="44-106",
                abnormal_indicator="H",
                extra={"test_id": "T100", "version": 1, "review_datetime": "2026-03-01 10:10:00"},
            ),
            _wrapped_lab(
                "v2",
                "Cr",
                "120",
                unit="umol/L",
                specimen="血清",
                report_time="2026-03-01 10:00:00",
                reference_range="44-106",
                abnormal_indicator="H",
                extra={"test_id": "T100", "version": 2, "review_datetime": "2026-03-01 10:30:00"},
            ),
            _wrapped_lab(
                "v3",
                "肌酐",
                "180",
                unit="μmol/L",
                specimen="血清",
                report_time="2026-03-04 10:00:00",
                reference_range="44-106",
                abnormal_indicator="H",
                extra={"test_id": "T200"},
            ),
        ]

        res = build_lab_trends(docs, admitted_at="2026-03-01 08:00:00")
        assert res["total_count"] == 1
        cr = res["items"][0]
        assert cr["point_count"] == 2
        assert [p["value_raw"] for p in cr["points"]] == ["120", "180"]
        assert cr["source_document_ids"] == ["v2", "v3"]
        assert cr["reference_shift"] == "持续偏高(H)"
        assert cr["clinical_direction"] == "加重"

    def test_only_abnormal_filter_and_non_lab_documents_ignored(self):
        docs = [
            {"document_id": "course-1", "document_type": "daily_course_record", "content": "一般情况可"},
            _wrapped_lab(
                "k1",
                "血钾",
                "4.0",
                unit="mmol/L",
                specimen="血清",
                report_time="2026-03-01 08:00:00",
                reference_range="3.5-5.3",
                abnormal_indicator="N",
            ),
            _wrapped_lab(
                "k2",
                "K+",
                "4.1",
                unit="mmol/L",
                specimen="血清",
                report_time="2026-03-03 08:00:00",
                reference_range="3.5-5.3",
                abnormal_indicator="N",
            ),
            _wrapped_lab(
                "na1",
                "血钠",
                "140",
                unit="mmol/L",
                specimen="血清",
                report_time="2026-03-01 08:00:00",
                reference_range="137-147",
                abnormal_indicator="N",
            ),
            _wrapped_lab(
                "na2",
                "Na+",
                "131",
                unit="mmol/L",
                specimen="血清",
                report_time="2026-03-03 08:00:00",
                reference_range="137-147",
                abnormal_indicator="L",
            ),
        ]

        full = build_lab_trends(docs, only_abnormal=False)
        abn = build_lab_trends(docs, only_abnormal=True)
        assert full["total_count"] == 2
        assert full["abnormal_count"] == 1
        assert abn["total_count"] == 2
        assert abn["abnormal_count"] == 1
        assert len(abn["items"]) == 1
        assert abn["items"][0]["canonical_name"] == "钠"
        assert abn["items"][0]["reference_shift"] == "正常 -> 偏低(L)"
        assert abn["items"][0]["clinical_direction"] == "新发异常"


class TestNegationGuardAndModuleConsistency:
    def test_preserves_negated_trend_semantics(self):
        assert preserves_negated_trend_semantics("肌酐较前升高，但未翻倍", "肌酐较前升高，未达2倍") is True
        assert preserves_negated_trend_semantics("肌酐较前升高，但未翻倍", "肌酐较前翻倍") is False
        assert preserves_negated_trend_semantics("肌酐较前升高，但未翻倍", "肌酐较前已达2倍") is False

        assert preserves_negated_trend_semantics("CEA未见明显升高", "CEA目前稳定，未见明显升高") is True
        assert preserves_negated_trend_semantics("CEA未见明显升高", "CEA明显升高") is False
        assert preserves_negated_trend_semantics("CEA未见明显升高", "CEA增高") is False

        assert preserves_negated_trend_semantics("血红蛋白未见明显下降", "血红蛋白明显下降") is False
        assert preserves_negated_trend_semantics("血红蛋白未见明显下降", "血红蛋白无明显下降") is True

        # 多指标句中独立主语的否定保护
        assert (
            preserves_negated_trend_semantics("白细胞升高，CRP未见明显升高", "白细胞升高，CRP未见明显升高")
            is True
        )
        assert (
            preserves_negated_trend_semantics("白细胞升高，CRP未见明显升高", "白细胞升高，CRP升高")
            is False
        )

    def test_compare_trends_for_modules_is_consistent_on_same_input(self):
        docs = [
            _wrapped_lab(
                "m1",
                "*血红蛋白",
                "92",
                unit="g/L",
                specimen="全血",
                report_time="2026-03-01 08:00:00",
                reference_range="115-150",
                abnormal_indicator="L",
            ),
            _flat_lab(
                "m2",
                "HGB",
                "108",
                unit="g/L",
                specimen="全血",
                record_time="2026-03-04 08:00:00",
                reference_range="115-150",
                abnormal_indicator="L",
            ),
            _wrapped_lab(
                "m3",
                "白蛋白",
                "31",
                unit="g/L",
                specimen="血清",
                report_time="2026-03-01 08:00:00",
                reference_range="40-55",
                abnormal_indicator="L",
            ),
            _wrapped_lab(
                "m4",
                "白蛋白",
                "3100",
                unit="mg/dL",
                specimen="血清",
                report_time="2026-03-04 08:00:00",
                reference_range="4000-5500",
                abnormal_indicator="L",
            ),
        ]

        comparison = compare_trends_for_modules(docs, admitted_at="2026-03-01")
        assert comparison["consistent"] is True
        assert comparison["differences"] == []
        digests = comparison["module_digests"]
        assert digests["ward_round"] == digests["mdt"] == digests["discharge_record"]
        assert comparison["summary"]["total_count"] == 3
        assert comparison["summary"]["unmerged_count"] == 1

        # 显式传入不一致的模块输入时应能检测差异
        divergent = compare_trends_for_modules(
            docs,
            admitted_at="2026-03-01",
            module_documents={
                "ward_round": docs,
                "discharge_record": docs[:2],
            },
        )
        assert divergent["consistent"] is False
        assert len(divergent["differences"]) >= 1

    def test_format_trend_insertion_standalone(self):
        docs = [
            _wrapped_lab(
                "f1",
                "CRP",
                "86.4",
                unit="mg/L",
                specimen="血清",
                report_time="2026-03-01 09:00:00",
                reference_range="0-10",
                abnormal_indicator="H",
                title="炎症指标检测",
            ),
            _wrapped_lab(
                "f2",
                "*C反应蛋白测定",
                "22.4",
                unit="mg/L",
                specimen="血清",
                report_time="2026-03-05 09:00:00",
                reference_range="0-10",
                abnormal_indicator="H",
                title="炎症指标复查",
            ),
        ]
        item = build_lab_trends(docs)["items"][0]
        text = format_trend_insertion(item)
        assert "C反应蛋白（血清）" in text
        assert "2026-03-01 86.4 mg/L(H)" in text
        assert "2026-03-05 22.4 mg/L(H)" in text
        assert "持续偏高(H)" in text
        assert "改善" in text
        assert "炎症指标检测" in text
        assert "2026-03-01至2026-03-05" in text

    def test_contract_schema_json_serializable_and_additional_edge_cases(self):
        import json

        docs = [
            # labtest_master 补全标本
            {
                "document_id": "master-1",
                "document_type": "labtest_master",
                "raw": {"test_id": "TM-1", "specimen": "血清"},
            },
            _wrapped_lab(
                "tm-pt-1",
                "*癌胚抗原测定",
                "10.0",
                unit="ng/mL",
                specimen="",
                report_time="2026-03-01 08:00:00",
                reference_range="0-5.0",
                abnormal_indicator="H",
                extra={"test_id": "TM-1"},
            ),
            _wrapped_lab(
                "tm-pt-2",
                "CEA",
                "16.0",
                unit="ng/mL",
                specimen="血清",
                report_time="2026-03-05 08:00:00",
                reference_range="0~5.0",  # 同边界不同符号，不应误报参考区间变更
                abnormal_indicator="H",
            ),
            # 同刻无版本区分冲突
            _wrapped_lab("conf-1", "WBC", "11.2", unit="10^9/L", specimen="全血", report_time="2026-03-02 08:00:00", abnormal_indicator="H"),
            _wrapped_lab("conf-2", "WBC", "14.8", unit="×10^9/L", specimen="全血", report_time="2026-03-02 08:00:00", abnormal_indicator="H"),
            # 带 % 字符的原值与 % 单位不重复拼接 %%
            _wrapped_lab("pct-1", "淋巴细胞百分数", "14.9%", unit="%", specimen="全血", report_time="2026-03-01 08:00:00", reference_range="20-50", abnormal_indicator="L"),
            _wrapped_lab("pct-2", "淋巴细胞百分数", "12.0%", unit="%", specimen="全血", report_time="2026-03-04 08:00:00", reference_range="20-50", abnormal_indicator="L"),
        ]

        res = build_lab_trends(docs, admitted_at="2026-03-01")
        # 全量结果必须可无损 JSON 序列化
        json.dumps(res, ensure_ascii=False)

        required_item_keys = {
            "trend_key",
            "canonical_name",
            "raw_names",
            "specimen",
            "unit",
            "is_abnormal_series",
            "point_count",
            "points",
            "numeric_change",
            "reference_shift",
            "clinical_direction",
            "insert_text",
            "source_document_ids",
            "warnings",
        }
        required_point_keys = {
            "value_raw",
            "unit",
            "time",
            "reference_range",
            "abnormal_indicator",
            "document_id",
            "source_title",
        }
        for item in res["items"]:
            assert required_item_keys <= set(item.keys())
            for pt in item["points"]:
                assert required_point_keys <= set(pt.keys())

        by_name = {item["canonical_name"]: item for item in res["items"]}
        cea = by_name["癌胚抗原"]
        assert cea["specimen"] == "血清"
        assert cea["point_count"] == 2
        assert cea["clinical_direction"] == "加重"
        assert not any("参考区间" in w for w in cea["warnings"])

        wbc = by_name["白细胞计数"]
        assert wbc["clinical_direction"] == "仅展示原值"
        assert "%" not in wbc["numeric_change"]
        assert any("冲突" in w for w in wbc["warnings"])

        lym = by_name["淋巴细胞百分数"]
        assert "%%" not in lym["numeric_change"]
        assert "%%" not in lym["insert_text"]
        assert lym["reference_shift"] == "持续偏低(L)"
        assert lym["clinical_direction"] == "加重"

    def test_specimen_conflict_is_order_independent_and_isolated(self):
        """回补 MDT 标本冲突保护：多主表顺序无关，主表与明细冲突时隔离为 来源冲突（待核）。"""
        master_a = {
            "document_id": "M1",
            "document_type": "labtest_master",
            "raw": {"test_id": "T-100", "specimen": "血清"},
        }
        master_b = {
            "document_id": "M2",
            "document_type": "labtest_master",
            "raw": {"test_id": "T-100", "specimen": "尿液"},
        }
        detail_no_spec = _wrapped_lab(
            "D1",
            "钾",
            "3.2",
            unit="mmol/L",
            specimen="",
            report_time="2026-03-02 08:00:00",
            abnormal_indicator="L",
            extra={"test_id": "T-100"},
        )
        # 无论主表顺序 [A, B] 还是 [B, A]，结果必须完全一致且标为来源冲突
        res_ab = build_lab_trends([master_a, master_b, detail_no_spec])
        res_ba = build_lab_trends([master_b, master_a, detail_no_spec])
        assert len(res_ab["items"]) == 1
        assert res_ab["items"][0]["specimen"] == "来源冲突（待核）"
        assert res_ba["items"][0]["specimen"] == "来源冲突（待核）"

        # 单一主表（尿液）与明细（血清）不一致，且与正常血清序列不能合并
        master_urine = {
            "document_id": "M3",
            "document_type": "labtest_master",
            "raw": {"test_id": "T-200", "specimen": "尿液"},
        }
        detail_conflict = _wrapped_lab(
            "D2",
            "钾",
            "4.8",
            unit="mmol/L",
            specimen="血清",
            report_time="2026-03-03 08:00:00",
            abnormal_indicator="N",
            extra={"test_id": "T-200"},
        )
        detail_normal_serum = _wrapped_lab(
            "D3",
            "钾",
            "3.1",
            unit="mmol/L",
            specimen="血清",
            report_time="2026-03-01 08:00:00",
            abnormal_indicator="L",
        )
        res_mix = build_lab_trends([master_urine, detail_conflict, detail_normal_serum])
        specimens = {item["specimen"] for item in res_mix["items"]}
        assert specimens == {"血清", "来源冲突（待核）"}

    def test_specimen_conflict_isolated_and_multiple_conflicts_never_compute_trend(self):
        """主从标本冲突独立归入“来源冲突（待核）”，且多条冲突记录之间绝不互相计算涨跌比例或改善加重。"""
        docs = [
            {"document_id": "m1", "document_type": "labtest_master", "raw": {"test_id": "T1", "specimen_name": "血清"}},
            {"document_id": "m2", "document_type": "labtest_master", "raw": {"test_id": "T2", "specimen_name": "尿液"}},
            {"document_id": "m3", "document_type": "labtest_master", "raw": {"test_id": "T3", "specimen_name": "尿液"}},
            _wrapped_lab("k1", "钾", "3.1", unit="mmol/L", specimen="血清", report_time="2026-03-01 08:00:00", reference_range="3.5-5.5", abnormal_indicator="L", extra={"test_id": "T1"}),
            _wrapped_lab("k2", "钾", "4.8", unit="mmol/L", specimen="血清", report_time="2026-03-02 08:00:00", reference_range="3.5-5.5", abnormal_indicator="N", extra={"test_id": "T2"}),
            _wrapped_lab("k3", "钾", "5.9", unit="mmol/L", specimen="血清", report_time="2026-03-03 08:00:00", reference_range="3.5-5.5", abnormal_indicator="H", extra={"test_id": "T3"}),
        ]
        res = build_lab_trends(docs)
        by_spec = {item["specimen"]: item for item in res["items"]}
        assert "血清" in by_spec and by_spec["血清"]["point_count"] == 1
        conflict = by_spec["来源冲突（待核）"]
        assert conflict["specimen_status"] == "conflict"
        assert conflict["point_count"] == 2
        assert conflict["is_comparable"] is False
        assert conflict["comparability_blocked_reason"] == "specimen_conflict"
        assert conflict["clinical_direction"] == "仅展示原值"
        assert "%" not in conflict["numeric_change"]
        assert conflict["latest_comparison"]["is_comparable"] is False
        assert conflict["latest_comparison"]["delta"] == ""
        assert "%" not in conflict["latest_comparison"]["numeric_change"]

        # 三方模块（出院记录/MDT/查房要点）对冲突数据口径完全一致
        comp = compare_trends_for_modules(docs)
        assert comp["consistent"] is True

    def test_missing_specimen_and_unit_never_computes_trend(self):
        """同时缺少标本和单位时不具备可比条件，仅保留原值，严禁生成涨跌百分比或加重结论。"""
        docs = [
            _wrapped_lab("u1", "血红蛋白", "90", unit="", specimen="", report_time="2026-03-01 08:00:00", abnormal_indicator="L"),
            _wrapped_lab("u2", "血红蛋白", "78", unit="", specimen="", report_time="2026-03-02 08:00:00", abnormal_indicator="L"),
        ]
        res = build_lab_trends(docs)
        item = res["items"][0]
        assert item["is_comparable"] is False
        assert item["comparability_blocked_reason"] == "missing_comparability"
        assert item["clinical_direction"] == "仅展示原值"
        assert "%" not in item["numeric_change"]
        assert item["latest_comparison"]["delta"] == ""
        assert item["latest_comparison"]["clinical_direction"] == "仅展示原值"

    def test_three_point_series_exposes_consistent_latest_and_course_comparisons(self):
        """90 -> 140 -> 125 三点序列：全程变化 90->125 与最近较前变化 140->125 分别按同一比较对一致输出。"""
        docs = [
            _wrapped_lab("p1", "血红蛋白", "90", unit="g/L", specimen="全血", report_time="2026-03-01 08:00:00", reference_range="110-150", abnormal_indicator="L"),
            _wrapped_lab("p2", "血红蛋白", "140", unit="g/L", specimen="全血", report_time="2026-03-02 08:00:00", reference_range="110-150", abnormal_indicator="N"),
            _wrapped_lab("p3", "血红蛋白", "125", unit="g/L", specimen="全血", report_time="2026-03-03 08:00:00", reference_range="110-150", abnormal_indicator="N"),
        ]
        item = build_lab_trends(docs)["items"][0]
        assert item["numeric_change"].startswith("90 -> 125 g/L")
        assert item["clinical_direction"] == "回升至正常"
        latest = item["latest_comparison"]
        assert latest["is_comparable"] is True
        assert latest["previous"] == "140" and latest["current"] == "125"
        assert latest["delta"] == "-15"
        assert "140 -> 125 g/L (-15 g/L" in latest["numeric_change"]
        assert latest["reference_shift"] == "正常 -> 正常"
        assert latest["clinical_direction"] == "稳定"


"""检验项目名、标本类型与单位的权威归一化模块。

严格遵循临床医学安全规范：
1. 剥离东华 LIS 常见前导星号（* / ＊）与尾部测定/检测/定量噪声修饰；
2. 建立常见临床检验（血常规、肝肾功、电解质、凝血、心肌标志物、感染/炎症、肿瘤标志物、血气等）
   权威中英文别名映射，防止近似词与复用编码误归（如血红蛋白 vs 糖化血红蛋白/MCH/MCHC，
   降钙素原 PCT vs 血小板压积 PCT）；
3. 单位规范化采用显式大小写敏感映射表，严禁盲目 `.lower()`（如 S 与 s、mg/L 与 μg/L、
   g/L 与 mg/dL 严禁混为一谈）。
"""
from __future__ import annotations

from dataclasses import dataclass
import re

_LEADING_NOISE_RE = re.compile(r"^[\s*＊★☆•·▲△※]+")
_TRAILING_NOISE_SUFFIXES: tuple[str, ...] = (
    "定量测定",
    "定量检测",
    "定性测定",
    "定性检测",
    "浓度测定",
    "活性测定",
    "含量测定",
    "水平测定",
    "计数测定",
    "测定值",
    "检测值",
    "测定",
    "检测",
    "定量",
)
_PAREN_SPLIT_RE = re.compile(r"^(.*?)\(([^()]+)\)\s*$")
_ASCII_CODE_RE = re.compile(r"^[A-Za-z0-9_.\-+%/]+$")
_REMARK_ITEMS: frozenset[str] = frozenset({"备注", "报告备注", "检验备注", "临床备注"})


@dataclass(frozen=True)
class NormalizedLabItem:
    """归一化后的检验项目身份。"""

    canonical_id: str
    canonical_name: str
    cleaned_name: str
    is_cataloged: bool
    is_core: bool


@dataclass(frozen=True)
class _AnalyteSpec:
    canonical_id: str
    canonical_name: str
    aliases: tuple[str, ...]
    is_core: bool = True


# 常见临床检验权威中英文别名表（精确匹配，避免子串误伤近似指标）
_ANALYTE_SPECS: tuple[_AnalyteSpec, ...] = (
    # ---- 血常规 (CBC) ----
    _AnalyteSpec("HGB", "血红蛋白", ("血红蛋白", "血血红蛋白", "血红蛋白浓度", "HGB", "Hb", "HB")),
    _AnalyteSpec("WBC", "白细胞计数", ("白细胞", "白细胞计数", "白细胞总数", "WBC")),
    _AnalyteSpec("RBC", "红细胞计数", ("红细胞", "红细胞计数", "RBC")),
    _AnalyteSpec("PLT", "血小板计数", ("血小板", "血小板计数", "PLT")),
    _AnalyteSpec("HCT", "红细胞压积", ("红细胞压积", "红细胞比容", "血细胞比容", "HCT")),
    _AnalyteSpec("MCV", "平均红细胞体积", ("平均红细胞体积", "MCV"), is_core=False),
    _AnalyteSpec("MCH", "平均红细胞血红蛋白量", ("平均红细胞血红蛋白量", "平均红细胞血红蛋白含量", "MCH"), is_core=False),
    _AnalyteSpec("MCHC", "平均红细胞血红蛋白浓度", ("平均红细胞血红蛋白浓度", "MCHC"), is_core=False),
    _AnalyteSpec("MPV", "平均血小板体积", ("平均血小板体积", "MPV"), is_core=False),
    _AnalyteSpec("PDW", "血小板分布宽度", ("血小板分布宽度", "PDW"), is_core=False),
    _AnalyteSpec("PCT_PLT", "血小板压积", ("血小板压积", "血小板比容"), is_core=False),
    _AnalyteSpec(
        "NEUT_PCT",
        "中性粒细胞百分数",
        ("中性粒细胞百分数", "中性粒细胞百分比", "中性粒细胞比率", "中性粒细胞比例", "NEUT%", "NEU%", "NE%", "GR%"),
    ),
    _AnalyteSpec(
        "NEUT_ABS",
        "中性粒细胞绝对值",
        ("中性粒细胞绝对值", "中性粒细胞计数", "中性粒细胞数", "NEUT#", "NEU#", "ANC", "NEUT"),
    ),
    _AnalyteSpec(
        "LYMPH_PCT",
        "淋巴细胞百分数",
        ("淋巴细胞百分数", "淋巴细胞百分比", "淋巴细胞比率", "淋巴细胞比例", "LYMPH%", "LYM%", "LY%"),
    ),
    _AnalyteSpec(
        "LYMPH_ABS",
        "淋巴细胞绝对值",
        ("淋巴细胞绝对值", "淋巴细胞计数", "淋巴细胞数", "LYMPH#", "LYM#", "ALC", "LYMPH"),
    ),
    _AnalyteSpec(
        "MONO_PCT",
        "单核细胞百分数",
        ("单核细胞百分数", "单核细胞百分比", "单核细胞比率", "MONO%", "MO%"),
        is_core=False,
    ),
    _AnalyteSpec(
        "MONO_ABS",
        "单核细胞绝对值",
        ("单核细胞绝对值", "单核细胞计数", "单核细胞数", "MONO#", "MO#"),
        is_core=False,
    ),
    _AnalyteSpec(
        "EOS_PCT",
        "嗜酸性粒细胞百分数",
        ("嗜酸性粒细胞百分数", "嗜酸性粒细胞百分比", "嗜酸粒细胞百分数", "EOS%", "EO%"),
        is_core=False,
    ),
    _AnalyteSpec(
        "EOS_ABS",
        "嗜酸性粒细胞绝对值",
        ("嗜酸性粒细胞绝对值", "嗜酸性粒细胞计数", "EOS#", "EO#"),
        is_core=False,
    ),
    _AnalyteSpec(
        "BASO_PCT",
        "嗜碱性粒细胞百分数",
        ("嗜碱性粒细胞百分数", "嗜碱性粒细胞百分比", "BASO%", "BA%"),
        is_core=False,
    ),
    _AnalyteSpec(
        "BASO_ABS",
        "嗜碱性粒细胞绝对值",
        ("嗜碱性粒细胞绝对值", "嗜碱性粒细胞计数", "BASO#", "BA#"),
        is_core=False,
    ),
    _AnalyteSpec(
        "RDW_CV",
        "红细胞分布宽度CV",
        ("红细胞分布宽度CV", "红细胞分布宽度-CV", "RDW-CV", "RDW"),
        is_core=False,
    ),
    _AnalyteSpec(
        "RET_PCT",
        "网织红细胞百分比",
        ("网织红细胞百分比", "网织红细胞百分数", "RET%"),
        is_core=False,
    ),
    # ---- 肝功能 ----
    _AnalyteSpec(
        "ALT",
        "丙氨酸氨基转移酶",
        ("丙氨酸氨基转移酶", "血清丙氨酸氨基转移酶", "谷丙转氨酶", "丙氨酸转氨酶", "ALT", "GPT"),
    ),
    _AnalyteSpec(
        "AST",
        "天门冬氨酸氨基转移酶",
        ("天门冬氨酸氨基转移酶", "血清天门冬氨酸氨基转移酶", "门冬氨酸氨基转移酶", "天冬氨酸氨基转移酶", "谷草转氨酶", "AST", "GOT"),
    ),
    _AnalyteSpec("ALP", "碱性磷酸酶", ("碱性磷酸酶", "血清碱性磷酸酶", "ALP", "AKP")),
    _AnalyteSpec(
        "GGT",
        "γ-谷氨酰基转移酶",
        ("γ-谷氨酰基转移酶", "γ-谷氨酰转移酶", "谷氨酰转肽酶", "谷氨酰基转移酶", "GGT", "γ-GT"),
    ),
    _AnalyteSpec("TBIL", "总胆红素", ("总胆红素", "血清总胆红素", "TBIL", "T-BIL", "TB")),
    _AnalyteSpec("DBIL", "直接胆红素", ("直接胆红素", "血清直接胆红素", "结合胆红素", "DBIL", "D-BIL", "DB")),
    _AnalyteSpec("IBIL", "间接胆红素", ("间接胆红素", "非结合胆红素", "IBIL", "I-BIL"), is_core=False),
    _AnalyteSpec("TP", "总蛋白", ("总蛋白", "血清总蛋白", "TP"), is_core=False),
    _AnalyteSpec("ALB", "白蛋白", ("白蛋白", "血清白蛋白", "ALB", "Alb")),
    _AnalyteSpec("GLB", "球蛋白", ("球蛋白", "GLB"), is_core=False),
    _AnalyteSpec("TBA", "总胆汁酸", ("总胆汁酸", "血清总胆汁酸", "TBA"), is_core=False),
    _AnalyteSpec("LDH", "乳酸脱氢酶", ("乳酸脱氢酶", "血清乳酸脱氢酶", "LDH"), is_core=False),
    _AnalyteSpec("PA", "前白蛋白", ("前白蛋白", "血清前白蛋白", "PA"), is_core=False),
    # ---- 肾功能 ----
    _AnalyteSpec("CR", "肌酐", ("肌酐", "血肌酐", "血清肌酐", "CR", "Cr", "CREA", "CRE", "SCr", "SCR")),
    _AnalyteSpec("UREA", "尿素", ("尿素", "尿素氮", "血尿素", "血尿素氮", "血清尿素", "BUN", "UREA", "Urea")),
    _AnalyteSpec("UA", "尿酸", ("尿酸", "血尿酸", "血清尿酸", "UA"), is_core=False),
    _AnalyteSpec("EGFR", "估算肾小球滤过率", ("估算肾小球滤过率", "肾小球滤过率", "eGFR", "EGFR")),
    _AnalyteSpec("CYSC", "胱抑素C", ("胱抑素C", "半胱氨酸蛋白酶抑制剂C", "CysC", "CYSC", "Cys-C"), is_core=False),
    # ---- 电解质 ----
    _AnalyteSpec("K", "钾", ("钾", "血钾", "血清钾", "钾离子", "K", "K+")),
    _AnalyteSpec("NA", "钠", ("钠", "血钠", "血清钠", "钠离子", "Na", "NA", "Na+", "NA+")),
    _AnalyteSpec("CL", "氯", ("氯", "血氯", "血清氯", "氯离子", "Cl", "CL", "Cl-", "CL-")),
    _AnalyteSpec("CA", "钙", ("钙", "血钙", "血清钙", "总钙", "Ca", "CA", "Ca2+")),
    _AnalyteSpec("MG", "镁", ("镁", "血镁", "血清镁", "Mg", "MG", "Mg2+"), is_core=False),
    _AnalyteSpec("P", "无机磷", ("无机磷", "血磷", "血清磷", "磷", "PHOS"), is_core=False),
    _AnalyteSpec(
        "CO2_CP",
        "二氧化碳结合力",
        ("二氧化碳结合力", "碳酸氢根", "二氧化碳总量", "CO2CP", "CO2-CP", "HCO3-", "TCO2"),
        is_core=False,
    ),
    # ---- 血糖与血脂 ----
    _AnalyteSpec("GLU", "葡萄糖", ("葡萄糖", "血清葡萄糖", "空腹血糖", "血糖", "GLU")),
    _AnalyteSpec("HBA1C", "糖化血红蛋白", ("糖化血红蛋白", "糖化血红蛋白A1c", "HbA1c", "HBA1C", "GHB")),
    _AnalyteSpec("TC", "总胆固醇", ("总胆固醇", "TC", "CHOL"), is_core=False),
    _AnalyteSpec("TG", "甘油三酯", ("甘油三酯", "三酰甘油", "TG"), is_core=False),
    _AnalyteSpec("HDL_C", "高密度脂蛋白胆固醇", ("高密度脂蛋白胆固醇", "HDL-C", "HDLC"), is_core=False),
    _AnalyteSpec("LDL_C", "低密度脂蛋白胆固醇", ("低密度脂蛋白胆固醇", "LDL-C", "LDLC"), is_core=False),
    # ---- 凝血功能 ----
    _AnalyteSpec("PT", "凝血酶原时间", ("凝血酶原时间", "血浆凝血酶原时间", "PT")),
    _AnalyteSpec("PTA", "凝血酶原活动度", ("凝血酶原活动度", "凝血酶原时间活动度", "PTA")),
    _AnalyteSpec("INR", "国际标准化比值", ("国际标准化比值", "凝血酶原国际标准化比值", "INR", "PT-INR")),
    _AnalyteSpec("APTT", "活化部分凝血活酶时间", ("活化部分凝血活酶时间", "部分凝血活酶时间", "APTT")),
    _AnalyteSpec("TT", "凝血酶时间", ("凝血酶时间", "血浆凝血酶时间", "TT")),
    _AnalyteSpec("FIB", "纤维蛋白原", ("纤维蛋白原", "血浆纤维蛋白原", "FIB", "Fib")),
    _AnalyteSpec("D_DIMER", "D-二聚体", ("D-二聚体", "D二聚体", "血浆D-二聚体", "D-Dimer", "D-dimer", "D-D", "DD")),
    _AnalyteSpec("FDP", "纤维蛋白降解产物", ("纤维蛋白降解产物", "纤维蛋白(原)降解产物", "FDP")),
    # ---- 心肌标志物 ----
    _AnalyteSpec(
        "CTNI",
        "肌钙蛋白I",
        ("肌钙蛋白I", "心肌肌钙蛋白I", "超敏肌钙蛋白I", "高敏肌钙蛋白I", "cTnI", "CTNI", "TnI", "hs-cTnI", "hs-TnI"),
    ),
    _AnalyteSpec(
        "CTNT",
        "肌钙蛋白T",
        ("肌钙蛋白T", "心肌肌钙蛋白T", "超敏肌钙蛋白T", "高敏肌钙蛋白T", "cTnT", "CTNT", "TnT", "hs-cTnT", "hs-TnT"),
    ),
    _AnalyteSpec("BNP", "B型钠尿肽", ("B型钠尿肽", "脑钠肽", "BNP")),
    _AnalyteSpec(
        "NT_PROBNP",
        "N末端脑钠肽前体",
        ("N末端脑钠肽前体", "N端脑钠肽前体", "N末端B型钠尿肽前体", "氨基末端脑钠肽前体", "NT-proBNP", "NTproBNP"),
    ),
    _AnalyteSpec("CK", "肌酸激酶", ("肌酸激酶", "CK")),
    _AnalyteSpec("CK_MB", "肌酸激酶同工酶", ("肌酸激酶同工酶", "肌酸激酶MB同工酶", "CK-MB", "CKMB")),
    _AnalyteSpec("MYO", "肌红蛋白", ("肌红蛋白", "MYO", "Myo")),
    # ---- 感染/炎症指标 ----
    _AnalyteSpec(
        "CRP",
        "C反应蛋白",
        ("C反应蛋白", "C-反应蛋白", "超敏C反应蛋白", "超敏C-反应蛋白", "全程C反应蛋白", "CRP", "hs-CRP", "hsCRP"),
    ),
    _AnalyteSpec("PCT", "降钙素原", ("降钙素原", "血清降钙素原", "PCT")),
    _AnalyteSpec("IL6", "白介素-6", ("白介素-6", "白细胞介素-6", "白介素6", "白细胞介素6", "IL-6", "IL6")),
    _AnalyteSpec("SAA", "血清淀粉样蛋白A", ("血清淀粉样蛋白A", "SAA")),
    _AnalyteSpec("ESR", "红细胞沉降率", ("红细胞沉降率", "血沉", "ESR")),
    # ---- 肿瘤标志物 ----
    _AnalyteSpec("CEA", "癌胚抗原", ("癌胚抗原", "血清癌胚抗原", "CEA")),
    _AnalyteSpec(
        "CYFRA21_1",
        "细胞角蛋白19片段",
        ("细胞角蛋白19片段", "细胞角蛋白19片段抗原", "细胞角蛋白19片段21-1", "CYFRA21-1", "CYFRA 21-1", "CY21-1", "CYFRA211"),
    ),
    _AnalyteSpec("CA15_3", "糖类抗原15-3", ("糖类抗原15-3", "糖链抗原15-3", "癌抗原15-3", "CA15-3", "CA153", "CA 15-3")),
    _AnalyteSpec("CA125", "糖类抗原125", ("糖类抗原125", "糖链抗原125", "癌抗原125", "CA125", "CA-125", "CA 125")),
    _AnalyteSpec("CA19_9", "糖类抗原19-9", ("糖类抗原19-9", "糖链抗原19-9", "癌抗原19-9", "CA19-9", "CA199", "CA 19-9")),
    _AnalyteSpec("CA72_4", "糖类抗原72-4", ("糖类抗原72-4", "糖链抗原72-4", "CA72-4", "CA724")),
    _AnalyteSpec("HE4", "人附睾蛋白4", ("人附睾蛋白4", "人附睾分泌蛋白4", "HE4", "HE-4")),
    _AnalyteSpec(
        "SCC",
        "鳞状细胞癌相关抗原",
        ("鳞状细胞癌相关抗原", "鳞状上皮细胞癌抗原", "鳞癌相关抗原", "SCC", "SCCA", "SCC-Ag"),
    ),
    _AnalyteSpec("NSE", "神经元特异性烯醇化酶", ("神经元特异性烯醇化酶", "NSE")),
    _AnalyteSpec("PROGRP", "胃泌素释放肽前体", ("胃泌素释放肽前体", "ProGRP", "PROGRP", "Pro-GRP")),
    _AnalyteSpec("AFP", "甲胎蛋白", ("甲胎蛋白", "血清甲胎蛋白", "AFP")),
    _AnalyteSpec("TPSA", "总前列腺特异性抗原", ("总前列腺特异性抗原", "前列腺特异性抗原", "tPSA", "TPSA", "PSA")),
    _AnalyteSpec("FPSA", "游离前列腺特异性抗原", ("游离前列腺特异性抗原", "fPSA", "FPSA")),
    _AnalyteSpec("FER", "铁蛋白", ("铁蛋白", "血清铁蛋白", "FER", "Ferritin", "SF"), is_core=False),
    # ---- 血气分析 ----
    _AnalyteSpec("PH", "酸碱度", ("酸碱度", "pH", "PH", "pH值")),
    _AnalyteSpec("PO2", "氧分压", ("氧分压", "动脉氧分压", "pO2", "PO2", "PaO2")),
    _AnalyteSpec("PCO2", "二氧化碳分压", ("二氧化碳分压", "动脉二氧化碳分压", "pCO2", "PCO2", "PaCO2")),
    _AnalyteSpec("LAC", "乳酸", ("乳酸", "血乳酸", "LAC", "Lac", "Lactate")),
    _AnalyteSpec("SO2", "血氧饱和度", ("血氧饱和度", "氧饱和度", "sO2", "SO2", "SaO2")),
)


def _alias_lookup_key(text: str) -> str:
    """构建别名检索键（仅用于项目名别名索引，不用于单位）。"""
    normalized = (
        text.strip()
        .replace("（", "(")
        .replace("）", ")")
        .replace("－", "-")
        .replace("—", "-")
        .replace("–", "-")
        .replace("％", "%")
        .replace("＋", "+")
    )
    normalized = re.sub(r"\s+", "", normalized)
    return normalized.upper()


_ALIAS_TO_SPEC: dict[str, _AnalyteSpec] = {}
for _spec in _ANALYTE_SPECS:
    for _alias in _spec.aliases:
        _ALIAS_TO_SPEC[_alias_lookup_key(_alias)] = _spec


# 显式权威单位规范化映射表（严格区分大小写，严禁盲目 .lower()）
# 关键安全约束：
# - 'S'（西门子）与 's'（秒）严格区分，不得合并；
# - 'mg/L' 与 'μg/L'、'g/L' 与 'mg/dL'、'mmol/L' 与 'mg/dL' 严格区分，不得无依据换算合并。
_EXPLICIT_UNIT_MAP: dict[str, str] = {
    # 体积
    "ml": "mL",
    "mL": "mL",
    "dl": "dL",
    "dL": "dL",
    "ul": "μL",
    "uL": "μL",
    "μl": "μL",
    "μL": "μL",
    "fl": "fL",
    "fL": "fL",
    "L": "L",
    # 质量浓度
    "g/l": "g/L",
    "g/L": "g/L",
    "g/dl": "g/dL",
    "g/dL": "g/dL",
    "mg/l": "mg/L",
    "mg/L": "mg/L",
    "mg/dl": "mg/dL",
    "mg/dL": "mg/dL",
    "mg/ml": "mg/mL",
    "mg/mL": "mg/mL",
    "ug/l": "μg/L",
    "ug/L": "μg/L",
    "μg/l": "μg/L",
    "μg/L": "μg/L",
    "ug/ml": "μg/mL",
    "ug/mL": "μg/mL",
    "μg/ml": "μg/mL",
    "μg/mL": "μg/mL",
    "ug/dl": "μg/dL",
    "ug/dL": "μg/dL",
    "μg/dl": "μg/dL",
    "μg/dL": "μg/dL",
    "ng/ml": "ng/mL",
    "ng/mL": "ng/mL",
    "ng/l": "ng/L",
    "ng/L": "ng/L",
    "ng/dl": "ng/dL",
    "ng/dL": "ng/dL",
    "pg/ml": "pg/mL",
    "pg/mL": "pg/mL",
    "pg/l": "pg/L",
    "pg/L": "pg/L",
    "pg": "pg",
    # 物质的量浓度
    "mmol/l": "mmol/L",
    "mmol/L": "mmol/L",
    "umol/l": "μmol/L",
    "umol/L": "μmol/L",
    "μmol/l": "μmol/L",
    "μmol/L": "μmol/L",
    "nmol/l": "nmol/L",
    "nmol/L": "nmol/L",
    "pmol/l": "pmol/L",
    "pmol/L": "pmol/L",
    "mol/l": "mol/L",
    "mol/L": "mol/L",
    # 酶活性与国际单位
    "U/l": "U/L",
    "U/L": "U/L",
    "U/ml": "U/mL",
    "U/mL": "U/mL",
    "IU/l": "IU/L",
    "IU/L": "IU/L",
    "IU/ml": "IU/mL",
    "IU/mL": "IU/mL",
    "mIU/l": "mIU/L",
    "mIU/L": "mIU/L",
    "mIU/ml": "mIU/mL",
    "mIU/mL": "mIU/mL",
    "uIU/ml": "μIU/mL",
    "uIU/mL": "μIU/mL",
    "μIU/ml": "μIU/mL",
    "μIU/mL": "μIU/mL",
    "kU/l": "kU/L",
    "kU/L": "kU/L",
    # 血细胞计数
    "10^9/L": "×10^9/L",
    "10^9/l": "×10^9/L",
    "×10^9/L": "×10^9/L",
    "×10^9/l": "×10^9/L",
    "x10^9/L": "×10^9/L",
    "x10^9/l": "×10^9/L",
    "X10^9/L": "×10^9/L",
    "X10^9/l": "×10^9/L",
    "*10^9/L": "×10^9/L",
    "*10^9/l": "×10^9/L",
    "10*9/L": "×10^9/L",
    "10*9/l": "×10^9/L",
    "10⁹/L": "×10^9/L",
    "×10⁹/L": "×10^9/L",
    "10^12/L": "×10^12/L",
    "10^12/l": "×10^12/L",
    "×10^12/L": "×10^12/L",
    "×10^12/l": "×10^12/L",
    "x10^12/L": "×10^12/L",
    "x10^12/l": "×10^12/L",
    "X10^12/L": "×10^12/L",
    "X10^12/l": "×10^12/L",
    "*10^12/L": "×10^12/L",
    "*10^12/l": "×10^12/L",
    "10*12/L": "×10^12/L",
    "10*12/l": "×10^12/L",
    "10¹²/L": "×10^12/L",
    "×10¹²/L": "×10^12/L",
    # 时间与速率（注意：严禁将大写 'S' 映射为 's'）
    "s": "s",
    "sec": "s",
    "秒": "s",
    "min": "min",
    "mm/h": "mm/h",
    "mm/1h": "mm/h",
    "mm/H": "mm/h",
    # 压力与比例
    "mmHg": "mmHg",
    "kPa": "kPa",
    "%": "%",
    # 肾小球滤过率与 D-二聚体 FEU
    "mL/min": "mL/min",
    "ml/min": "mL/min",
    "mL/min/1.73m2": "mL/min/1.73m²",
    "ml/min/1.73m2": "mL/min/1.73m²",
    "mL/min/1.73m²": "mL/min/1.73m²",
    "ml/min/1.73m²": "mL/min/1.73m²",
    "mg/L FEU": "mg/L FEU",
    "mg/l FEU": "mg/L FEU",
    "ug/mL FEU": "μg/mL FEU",
    "ug/ml FEU": "μg/mL FEU",
    "μg/mL FEU": "μg/mL FEU",
    "μg/ml FEU": "μg/mL FEU",
}

_EMPTY_SPECIMEN_VALUES: frozenset[str] = frozenset(
    {"", "-", "--", "无", "未知", "未注明", "未填", "不详", "null", "none", "n/a"}
)
_EXPLICIT_SPECIMEN_MAP: dict[str, str] = {
    "尿": "尿液",
    "尿液": "尿液",
    "随机尿": "尿液",
    "大便": "粪便",
    "粪": "粪便",
    "粪便": "粪便",
    "痰": "痰液",
    "痰液": "痰液",
    "胸水": "胸腔积液",
    "胸腔积液": "胸腔积液",
    "腹水": "腹腔积液",
    "腹腔积液": "腹腔积液",
    "脑脊液": "脑脊液",
    "CSF": "脑脊液",
    "血清": "血清",
    "血浆": "血浆",
    "全血": "全血",
    "静脉血": "静脉血",
    "动脉血": "动脉血",
    "末梢血": "末梢血",
}


def strip_lab_item_noise(raw_name: str) -> str:
    """剥离东华 LIS 前导星号与尾部测定/检测/定量噪声修饰。"""
    text = str(raw_name or "").strip()
    if not text:
        return ""
    text = (
        text.replace("＊", "*")
        .replace("（", "(")
        .replace("）", ")")
        .replace("－", "-")
        .replace("—", "-")
        .replace("–", "-")
        .replace("％", "%")
        .replace("＋", "+")
    )
    text = _LEADING_NOISE_RE.sub("", text).strip()
    changed = True
    while changed and text:
        changed = False
        for suffix in _TRAILING_NOISE_SUFFIXES:
            if text.endswith(suffix) and len(text) - len(suffix) >= 2:
                text = text[: -len(suffix)].strip()
                changed = True
                break
    return text


def normalize_unit(raw_unit: str | None) -> str:
    """按显式权威映射表规范化检验单位，严禁盲目 `.lower()` 忽略大小写。"""
    if raw_unit is None:
        return ""
    text = str(raw_unit).strip()
    if not text:
        return ""
    # 仅做无歧义的符号排版统一（微符号 µ -> μ，全角百分号与斜杠，压缩多余空白）
    text = (
        text.replace("µ", "μ")
        .replace("％", "%")
        .replace("／", "/")
        .replace("　", " ")
    )
    text = re.sub(r"\s+", " ", text).strip()
    if text in _EXPLICIT_UNIT_MAP:
        return _EXPLICIT_UNIT_MAP[text]
    compact = text.replace(" ", "")
    if compact in _EXPLICIT_UNIT_MAP:
        return _EXPLICIT_UNIT_MAP[compact]
    return text


def normalize_specimen(raw_specimen: str | None) -> str:
    """保守规范化标本类型；缺失/占位统一为空串，不同标本绝不混并。"""
    if raw_specimen is None:
        return ""
    text = re.sub(r"\s+", "", str(raw_specimen).strip())
    if text.lower() in _EMPTY_SPECIMEN_VALUES:
        return ""
    return _EXPLICIT_SPECIMEN_MAP.get(text, text)


def is_remark_item(raw_name: str | None) -> bool:
    cleaned = strip_lab_item_noise(raw_name or "")
    return cleaned in _REMARK_ITEMS


def normalize_lab_item(
    item_name: str | None,
    item_code: str | None = None,
    *,
    unit: str | None = None,
) -> NormalizedLabItem | None:
    """将检验项目名与可选编码归一化为权威项目身份。"""
    cleaned = strip_lab_item_noise(item_name or "")
    code = str(item_code or "").strip()
    if not cleaned and not code:
        return None
    if cleaned in _REMARK_ITEMS:
        return None

    norm_unit = normalize_unit(unit)

    # 1) 完整清洗名直接命中权威别名表
    if cleaned:
        spec = _ALIAS_TO_SPEC.get(_alias_lookup_key(cleaned))
        if spec is not None:
            # 防止纯缩写 PCT 在单位为 % 时被误归为降钙素原
            if spec.canonical_id == "PCT" and norm_unit == "%" and cleaned.upper() == "PCT":
                plt_spec = _ALIAS_TO_SPEC[_alias_lookup_key("血小板压积")]
                return NormalizedLabItem(
                    canonical_id=plt_spec.canonical_id,
                    canonical_name=plt_spec.canonical_name,
                    cleaned_name=cleaned,
                    is_cataloged=True,
                    is_core=plt_spec.is_core,
                )
            return NormalizedLabItem(
                canonical_id=spec.canonical_id,
                canonical_name=spec.canonical_name,
                cleaned_name=cleaned,
                is_cataloged=True,
                is_core=spec.is_core,
            )

        # 2) 处理“中文名(英文缩写)”或“中文名(英文缩写)测定”形态：外层中文名优先于括号内缩写
        paren_match = _PAREN_SPLIT_RE.match(cleaned)
        if paren_match:
            outer = strip_lab_item_noise(paren_match.group(1))
            inner = strip_lab_item_noise(paren_match.group(2))
            if outer:
                outer_spec = _ALIAS_TO_SPEC.get(_alias_lookup_key(outer))
                if outer_spec is not None:
                    return NormalizedLabItem(
                        canonical_id=outer_spec.canonical_id,
                        canonical_name=outer_spec.canonical_name,
                        cleaned_name=outer,
                        is_cataloged=True,
                        is_core=outer_spec.is_core,
                    )
            if inner:
                inner_spec = _ALIAS_TO_SPEC.get(_alias_lookup_key(inner))
                if inner_spec is not None:
                    if inner_spec.canonical_id == "PCT" and ("血小板" in outer or norm_unit == "%"):
                        plt_spec = _ALIAS_TO_SPEC[_alias_lookup_key("血小板压积")]
                        return NormalizedLabItem(
                            canonical_id=plt_spec.canonical_id,
                            canonical_name=plt_spec.canonical_name,
                            cleaned_name=outer or cleaned,
                            is_cataloged=True,
                            is_core=plt_spec.is_core,
                        )
                    return NormalizedLabItem(
                        canonical_id=inner_spec.canonical_id,
                        canonical_name=inner_spec.canonical_name,
                        cleaned_name=outer or cleaned,
                        is_cataloged=True,
                        is_core=inner_spec.is_core,
                    )

    # 3) 仅当项目名为空或本身为纯 ASCII 编码时，才允许使用 item_code 回退，防止复用编码污染中文项目名
    if code and (not cleaned or _ASCII_CODE_RE.fullmatch(cleaned)):
        code_spec = _ALIAS_TO_SPEC.get(_alias_lookup_key(code))
        if code_spec is not None:
            if code_spec.canonical_id == "PCT" and norm_unit == "%":
                plt_spec = _ALIAS_TO_SPEC[_alias_lookup_key("血小板压积")]
                return NormalizedLabItem(
                    canonical_id=plt_spec.canonical_id,
                    canonical_name=plt_spec.canonical_name,
                    cleaned_name=cleaned or code,
                    is_cataloged=True,
                    is_core=plt_spec.is_core,
                )
            return NormalizedLabItem(
                canonical_id=code_spec.canonical_id,
                canonical_name=code_spec.canonical_name,
                cleaned_name=cleaned or code,
                is_cataloged=True,
                is_core=code_spec.is_core,
            )

    fallback_name = cleaned or code
    return NormalizedLabItem(
        canonical_id=f"CUSTOM:{_alias_lookup_key(fallback_name)}",
        canonical_name=fallback_name,
        cleaned_name=fallback_name,
        is_cataloged=False,
        is_core=False,
    )

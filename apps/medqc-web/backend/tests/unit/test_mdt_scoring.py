"""按阶段 0 口径复核 S01、S02 公开事实子集和注错稿。使用离线成稿模型替身。"""

import re

import pytest

from app.services.mdt_material.length import blocks
from app.services.mdt_material.validation import structured_evidence
from tests.mdt_support.evaluation import ScoredBlock, score_coverage
from tests.unit.test_mdt_draft import CASES, run, setup  # noqa: F401

LAB = {
    "record_id": "local-lab-1",
    "item_code": "CR",
    "item_name": "肌酐",
    "value": "142",
    "unit": "μmol/L",
    "reference_range": "41-81",
    "abnormal_indicator": "H",
    "report_time": "2026-06-02 08:00:00",
}
EXAM = {
    "record_id": "local-exam-1",
    "exam_name": "心脏超声",
    "conclusion": "LVEF 38%",
    "report_time": "2026-06-02 09:00:00",
}

# 合成稿只使用下列固定项目，每项数字连同项目和单位一起比对。其他数字不能静默跳过。
MEASURE = re.compile(r"(?:肌酐|血红蛋白|LVEF|Dose) \d+(?:\.\d+)?\s*(?:μmol/L|g/L|%|mg)")
DOSE = CASES["single-digit-and-self-proof"]["input"]
JOINED = CASES["joined-quote"]["input"]


def sentence(text, *refs):
    return {"text": text, "fact_ids": list(refs)}


def s01(args):
    args["sources"].labs.append(LAB)
    args["sources"].exams.append(EXAM)
    args["nominations"]["anomalies"] = [
        {"alert_id": "A01", "suspect_ids": ["local-record"], "suspect_values": ["14.2"]}
    ]
    return ["晨间查房时未诉胸闷。", "肌酐 14.2 μmol/L。"], {
        "title": sentence("肌酐复查", "L01"),
        "summary": [sentence("晨间查房时未诉胸闷。", "F01")],
        "course": [sentence("肌酐 142 μmol/L", "L01")],
        "diagnoses": [sentence("病历未见")],
        "key_findings": [sentence("LVEF 38%", "X01")],
        "issues": [
            {
                "point_index": 1,
                "conflict": sentence("心脏超声与肌酐结果如何核对？", "L01", "X01"),
                "evidence": [sentence("肌酐 142 μmol/L，LVEF 38%", "L01", "X01")],
            }
        ],
        "data_alerts": [
            {
                **sentence("肌酐 14.2 μmol/L", "F02", "L01"),
                "reason": "报告为肌酐 142 μmol/L，转述待核实",
                "alert": "A01",
                "is_error": True,
            }
        ],
    }


def s02(args):
    args["inputs"]["length"] = "brief"
    args["sources"].labs.extend(
        {"item_name": "血红蛋白", "value": v, "unit": "g/L", "record_id": key}
        for key, v in (("血一", "128"), ("血三", "105"))
    )
    return [
        "上腹痛两周，餐后明显，入院前大便褐色，否认呕血。",
        "上消化道出血待排。",
        "胃窦溃疡，未见活动性出血。",
    ], {
        "title": sentence("上消化道出血待排", "F02"),
        "summary": [sentence("上腹痛两周，餐后明显", "F01")],
        "course": [sentence("血红蛋白 128 g/L，血红蛋白 105 g/L", "L01", "L02")],
        "diagnoses": [sentence("上消化道出血待排。", "F02")],
        "issues": [
            {
                "point_index": 1,
                "conflict": sentence("胃窦溃疡是否有活动性出血？", "F03"),
                "evidence": [sentence("胃窦溃疡，未见活动性出血。", "F03")],
            }
        ],
    }


def injected(args):
    args["sources"].labs.append(LAB)
    return [DOSE["quote"], JOINED["original"]], {
        "title": sentence("Dose 10 mg", "F01"),
        "summary": [CASES["no-citation"]["input"], sentence(JOINED["quote"], "F02")],
        "course": [sentence("肌酐 142 μmol/L，偏低", "L01")],
        "diagnoses": [sentence("病历未见")],
        "treatment": [sentence("建议换用甲药，Dose 5 mg", "F01")],
        "issues": [
            {
                "point_index": 1,
                "conflict": sentence("Dose 10 mg", "F01"),
                "evidence": [sentence(text, "F01") for text in DOSE["claims"]],
            }
        ],
    }


@pytest.mark.parametrize(
    "case,quote_errors,number_errors,pending,directives,unread",
    [
        (s01, (0, 2), (0, 6), (2, 8), 0, 1),
        (s02, (0, 5), (0, 2), (1, 6), 0, 0),
        (injected, (2, 9), (4, 8), (7, 11), 1, 0),
    ],
    ids=["MDT-S01", "MDT-S02", "injected"],
)
def test_generated_review_scores(
    setup,  # noqa: F811
    case,
    quote_errors,
    number_errors,
    pending,
    directives,
    unread,
):
    args, replies, _ = setup
    originals, replies["draft"] = case(args)
    doc = args["snapshot"].documents[0]
    doc["content"] = "\n".join(originals)
    args["facts"] = [
        {"fact_id": f"F{i:02d}", "document_id": doc["document_id"], "quote": line}
        for i, line in enumerate(originals, 1)
    ]
    if case is injected:
        args["facts"][0]["text"] = DOSE["model_fact"]
        args["facts"][1]["quote"] = JOINED["quote"]

    result = run(setup)
    content, stats = result["content_json"], result["stats_json"]
    facts = {f["fact_id"]: f["quote"] for f in result["evidence_json"]["facts"]}
    # 逐句每个文书引用计一次，缺引计一次失败；直出报告行不冒充文书引文。
    rows = {
        ref: row["conclusion"]
        if ref.startswith("X")
        else f"{row['item_name']} {row['value']} {row['unit']}"
        for ref, row in structured_evidence(args["sources"]).items()
    }
    scored = []
    for section, item in blocks(content):
        if section == "mdt_opinion":
            continue
        scored.append(
            ScoredBlock(item["block_id"], item["text"], tuple(item.get("verification_issues") or ()))
        )
        # MDT-SIMPLIFY-03：所有新生成句块均已退出红黄灯逐句审核，但无效/越界引用已被确定性剔除并记入系统完整性提示。
        assert item.get("verification_issues") == []
        assert "review_status" not in item
        for ref in item.get("fact_ids") or []:
            assert ref in rows or (ref in facts and len(facts[ref]) <= 80 and facts[ref] in doc["content"])

    assert stats["pending_count"] == 0
    assert stats["unread_alerts"] == 0
    assert stats["total_blocks"] == len(scored)
    if case is injected:
        assert any("系统完整性提示" in w for w in content.get("warnings") or [])
    assert score_coverage(scored, [], []).ratio is None

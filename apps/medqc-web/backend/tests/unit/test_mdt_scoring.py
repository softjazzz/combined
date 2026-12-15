"""按阶段 0 口径复核 S01、S02 公开事实子集和注错稿。使用离线成稿模型替身。"""

import re

import pytest

from app.services.mdt_material.length import blocks
from app.services.mdt_material.validation import structured_evidence
from tests.mdt_support.evaluation import ScoredBlock, score_coverage, score_review
from tests.unit.test_mdt_draft import CASES, run, setup  # noqa: F401
from tests.unit.test_mdt_validation import EXAM, LAB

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
        (s01, (0, 2), (0, 6), (0, 8), 0, 1),
        (s02, (0, 5), (0, 2), (0, 6), 0, 0),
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
    scored, citations, numbers = [], [], []
    for _, item in blocks(content):
        text, refs = item["text"], item["fact_ids"]
        scored.append(
            ScoredBlock(item["block_id"], text, tuple(item["verification_issues"]))
        )
        evidence, required = [], []
        if not refs and text != "病历未见":
            required.append(False)
        for ref in refs:
            if ref in rows:
                evidence.append(rows[ref])
            else:
                quote = facts.get(ref, "")
                required.append(
                    bool(quote) and len(quote) <= 80 and quote in doc["content"]
                )
                if required[-1]:
                    evidence.append(quote)
        citations.extend(required)
        assert ("citation_unverified" in item["verification_issues"]) == (
            False in required
        )
        assert not re.search(r"\d", MEASURE.sub("", text))
        quantities = MEASURE.findall(text)
        supported = {q for source in evidence for q in MEASURE.findall(source)}
        numbers.extend(q in supported for q in quantities)
        assert ("number_unverified" in item["verification_issues"]) == bool(
            set(quantities) - supported
        )

    alerts = [
        a["alert"]
        for a in content["data_alerts"]
        if a["is_error"] and not a.get("acknowledged")
    ]
    review = score_review(scored, unread_anomaly_ids=alerts)
    assert (citations.count(False), len(citations)) == quote_errors
    assert (numbers.count(False), len(numbers)) == number_errors
    assert (
        (review.pending_count, review.block_count)
        == pending
        == (stats["pending_count"], stats["total_blocks"])
    )
    assert review.unread_anomaly_count == unread == stats["unread_alerts"]
    flagged = {b.block_id for b in scored if "directive_unverified" in b.unresolved}
    assert flagged == {b.block_id for b in scored if "建议换用" in b.text}
    assert len(flagged) == directives
    assert score_coverage(scored, [], []).ratio is None
    print(
        f"{case.__name__} 引文未命中 {citations.count(False)}/{len(citations)}，"
        f"数值不一致 {numbers.count(False)}/{len(numbers)}，"
        f"待确认 {review.pending_count}/{review.block_count}，指令句 {len(flagged)}/{review.block_count}，"
        f"未阅异常 {review.unread_anomaly_count}，无独立评分，覆盖待验收"
    )

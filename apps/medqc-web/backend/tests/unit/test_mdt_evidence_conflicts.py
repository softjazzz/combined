"""合成短句只验证引文与转述的文本差异，不能推定病历事实或发生顺序。"""

from types import SimpleNamespace

import pytest

from app.services.mdt_material.validation import validate_draft


def verify(claim, *quotes, exams=(), question=None, order=None):
    # 模型摘要重复候选句。每条引文单独绑定到文书，问句也不能顶替临床来源。
    docs = [dict(document_id=f"D{i}", content=q) for i, q in enumerate(quotes, 1)]
    facts = [
        dict(fact_id=f"F{i:02d}", document_id=d["document_id"], quote=d["content"], text=claim)
        for i, d in enumerate(docs, 1)
    ]
    rows = [dict(record_id=f"R{i}", conclusion=q) for i, q in enumerate(exams, 1)]
    ids = [f["fact_id"] for f in facts] + [f"X{i:02d}" for i in range(1, len(rows) + 1)]
    orders = []
    if order:
        orders.append(dict(record_id="O", drug_name=order, dose="5", unit="mg"))
        ids.append("O01")
    if question:
        ids.append("Q01")
    result = validate_draft(
        {"summary": [dict(text=claim, fact_ids=ids, verification_status="verified")]},
        snapshot=SimpleNamespace(documents=docs),
        sources=SimpleNamespace(labs=[], exams=rows, orders=orders),
        facts=facts,
        nominations={},
        discussion_points=[dict(text=question)] if question else [],
    )["summary"][0]
    assert result["text"] == claim and result["fact_ids"] == ids
    return result


@pytest.mark.parametrize(
    ("claim", "quotes"),
    [
        ("左膝压痛，右膝肿胀。", ("查体左膝压痛；右膝肿胀。",)),
        ("右膝压痛。", ("左膝压痛。", "复查右膝压痛明显。")),
        ("甲状腺左叶结节。", ("甲状腺左叶结节。", "肝右叶结节。")),
        ("已完成清创术。", ("清创术暂缓，后复核已完成清创术。",)),
        ("已行胃镜检查。", ("拟行胃镜检查。", "患者已完成胃镜检查。")),
        ("已完成清创术前准备。", ("拟行清创术。", "清创术前准备完成。")),
        ("清创术暂缓。", ("术前拟行清创术。", "清创术暂缓。")),
        ("本人有乙药过敏史。", ("母亲有甲药过敏史。", "本人有乙药过敏史。")),
        ("患者有甲药过敏史。", ("母亲有甲药过敏史。", "母亲代诉患者有甲药过敏史。")),
        ("母亲有甲药过敏史，本人过敏史待核。", ("母亲有甲药过敏史。", "本人过敏史待核。")),
        ("肺炎确诊。", ("待排诊断：肺炎。", "复核后确诊为肺炎。")),
        ("乙病改诊为甲病。", ("初步考虑甲病。", "乙病改诊为甲病。")),
        ("是否已确诊甲病？", ("甲病待明确。",)),
        ("术中转为开腹探查。", ("拟行腹腔镜探查。", "术中转为开腹探查。")),
        ("全程腹腔镜探查。", ("拟行腹腔镜探查。", "术中转为全身麻醉。", "全程行腹腔镜探查。")),
        ("全程腹腔镜探查。", ("拟行腹腔镜探查，术中转开腹探查。", "另次手术全程采用腹腔镜探查。")),
        ("已实际给予乙药。", ("开立甲药医嘱。", "已给予乙药。")),
        ("已给予甲药。", ("已开立甲药医嘱。", "甲药医嘱已执行。")),
    ],
)
def test_separate_findings_and_supported_changes_do_not_raise_conflicts(claim, quotes):
    result = verify(claim, *quotes)
    assert result["review_status"] in {"data_consistent", "pending_review"}
    assert "citation_unverified" not in result["verification_issues"]
    assert "number_unverified" not in result["verification_issues"]


@pytest.mark.parametrize(
    ("claim", "quotes", "reason"),
    [
        ("查体右膝压痛。", ("主诉左膝疼痛。", "查体左膝压痛。"), "侧别"),
        ("左叶囊肿，右叶结节。", ("左叶结节。", "右叶囊肿。"), "侧别"),
        ("已完成清创术。", ("术前拟行清创术。", "清创术暂缓。"), "实施"),
        ("胃镜检查已完成。", ("计划行胃镜检查。", "已完成其他检查。"), "实施"),
        ("已行活检。", ("暂缓活检。",), "实施"),
        ("已完成活检。", ("活检已暂缓。",), "实施"),
        ("本人有甲药过敏史。", ("家属补述母亲有甲药过敏史。", "本人过敏史待查。"), "病史"),
        ("患者有哮喘史。", ("父亲有哮喘史。", "患者有皮炎史。"), "病史"),
        ("父亲有哮喘史。", ("患者有哮喘史。",), "病史"),
        ("肺炎确诊。", ("待排诊断：肺炎。", "肺炎诊断待明确。"), "诊断"),
        ("甲病已确诊。", ("疑似甲病。",), "诊断"),
        ("乙病改诊为甲病。", ("初步考虑甲病。", "复核后考虑乙病。"), "诊断"),
        ("确诊为甲病。", ("甲病待排。", "已确诊乙病。"), "诊断"),
        ("全程腹腔镜探查。", ("拟行腹腔镜探查。", "术中转开腹探查。"), "转换"),
        ("已实际给予甲药。", ("已开立甲药医嘱。", "甲药执行情况待查。"), "执行"),
        ("已给予乙药。", ("乙药执行情况不明。", "已实际给予甲药。"), "执行"),
    ],
)
def test_explicit_conflicts_preserve_evidence_and_ask_for_review(claim, quotes, reason):
    block = verify(claim, *quotes)
    assert block["verification_status"] == "citation_unverified"
    assert block["verification_issues"] == ["citation_unverified"]
    (note,) = block["verification_notes"]
    assert reason in note and "核对" in note


def test_only_cited_clinical_records_can_resolve_a_side_conflict():
    claim = "左侧胸腔积液。"
    assert verify(claim, exams=["右胸腔积液。"], question=claim)["verification_issues"] == [
        "citation_unverified"
    ]
    resolved = verify(claim, exams=["右胸腔积液。", "左胸腔积液。"])
    assert resolved["review_status"] in {"data_consistent", "pending_review"}
    assert "citation_unverified" not in resolved["verification_issues"]
    assert verify("左胸腔积液。", exams=["右胸腔积液。", "左胸腔积液。"])["verification_issues"] == []


def test_order_needs_independent_evidence_to_support_administration():
    assert verify("已给予甲药。", order="甲药")["verification_issues"] == ["citation_unverified"]
    executed = verify("已给予甲药。", "甲药已执行。", order="甲药")
    assert executed["review_status"] == "pending_review"
    assert "citation_unverified" not in executed["verification_issues"]
    assert verify("甲药已执行。", "甲药已执行。", order="甲药")["verification_issues"] == []
    assert verify("甲药在用。", order="甲药")["verification_issues"] == []


@pytest.mark.parametrize(
    ("claim", "original"),
    [
        ("抗酸阳性，血培养阴性", "抗酸阴性，血培养阳性"),
        ("血培养阴性", "痰培养阴性，血培养阳性"),
        ("乙项阳性", "甲项阳性"),
        ("甲药在用", "已停用甲药"),
        ("合成丙药仍在口服", "合成丙药已停服"),
        ("继续静滴甲药", "甲药已停用"),
        ("乙药仍在用，甲药目前口服", "乙药正在口服，甲药已停用"),
        ("咽拭子(-)，血培养（＋）", "咽拭子阳性，血培养阴性"),
        ("咽拭子（−）", "咽拭子（+）"),
        ("咽拭子：+", "咽拭子：（－）"),
        ("咽拭子（±）", "咽拭子阴性"),
        ("咽拭子（++）", "咽拭子（+）"),
        ("仍在使用甲药，乙药已停用", "甲药已停，乙药在用"),
        ("甲药已停药", "正在服用甲药"),
        ("甲药服用中", "甲药已停用"),
        ("甲药已停服", "甲药在用"),
        ("甲药、乙药在用", "甲药已停，乙药在用"),
        ("抗酸、血培养阳性", "抗酸阴性，血培养阳性"),
        ("甲药在用", "甲药曾在用，甲药已停用"),
        ("甲药已停用", "拟停用甲药"),
        ("甲药已停用", "尚未停用甲药"),
        ("08:00甲药在用", "08:00已停用甲药，09:00甲药在用"),
        ("8:00甲药在用", "18:00甲药在用"),
        ("1月2日抗酸阳性", "11月2日抗酸阳性"),
        ("08:00，抗酸阳性", "08:00抗酸阴性，09:00抗酸阳性"),
        ("血培养阳性", "血培养阴性，复查血培养阳性"),
    ],
)
def test_each_state_requires_its_own_subject_and_time(claim, original):
    result = verify(claim, original, question=claim)
    assert result["verification_status"] == "citation_unverified"
    assert any("核对" in note for note in result["verification_notes"])


def test_separate_citations_do_not_share_polarity_or_medication_state():
    assert verify("血培养阳性，抗酸阴性", "抗酸阴性", "血培养阳性")["verification_issues"] == []
    assert verify("抗酸阳性", exams=["抗酸阴性，血培养阳性"])["verification_issues"] == [
        "citation_unverified"
    ]
    paraphrase = verify("甲药在用，已停用乙药", "乙药已停用", order="甲药")
    assert paraphrase["review_status"] == "pending_review"
    assert "citation_unverified" not in paraphrase["verification_issues"]
    assert verify("甲药在用", order="甲药")["verification_issues"] == []
    assert verify("乙药已停用", "乙药已停用")["verification_issues"] == []
    assert verify("乙药在用", "已停用乙药", order="甲药")["verification_issues"] == [
        "citation_unverified"
    ]


@pytest.mark.parametrize(
    ("claim", "original"),
    [
        ("血培养阳性，抗酸阴性", "抗酸：阴性，血培养结果为阳性"),
        ("乙药在用，甲药已停用", "已停用甲药，正在使用乙药"),
        ("甲药目前仍在用", "正在服用甲药"),
        ("甲药在用", "目前继续口服甲药"),
        ("甲药已停用", "已停止口服甲药"),
        ("咽拭子（ − ），血培养（+）", "血培养阳性，咽拭子阴性"),
        ("咽拭子阳性", "咽拭子:＋"),
        ("咽拭子（++）", "咽拭子(＋＋)"),
        ("K+测定", "K+测定"),
        ("体重变化 -2 kg", "体重变化 -2 kg"),
        ("甲药已停用", "已停服甲药"),
        ("甲药已停用、乙药在用", "乙药在用、已停用甲药"),
        ("08:00甲药已停，09:00甲药在用", "08:00停用甲药，09:00甲药在用"),
        ("2026-08-03抗酸阳性", "2026-08-02抗酸阴性，2026-08-03抗酸阳性"),
        ("09:00，抗酸阳性", "08:00抗酸阴性，09:00抗酸阳性"),
    ],
)
def test_reordered_supported_states_are_verified(claim, original):
    result = verify(claim, original)
    assert result["review_status"] in {"data_consistent", "pending_review"}
    assert "citation_unverified" not in result["verification_issues"]
    assert "number_unverified" not in result["verification_issues"]

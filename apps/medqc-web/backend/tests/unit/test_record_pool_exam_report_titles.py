"""病历池检查报告标题回归：经真实投影、分组装配与 EMR API 路由验证 item_name 链路。"""
from __future__ import annotations

from copy import deepcopy
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.bundles import assembly, current_view, emr_view


IDENTITY = {
    "institute_id": "SYN_INST_01",
    "patient_id": "SYN_PAT_01",
    "visit_id": "SYN_VISIT_01",
}

PROD_EXAM_ITEM_REPORT_COLUMNS: frozenset[str] = frozenset({
    "institute_id",
    "patient_id",
    "visit_id",
    "document_id",
    "visit_type",
    "record_content",
    "exam_no",
    "exam_id",
    "item_no",
    "item_id",
    "item_code",
    "item_name",
    "exam_name",
    "exam_item_name",
    "exam_type",
    "exam_result",
    "exam_impression",
    "exam_conclusion",
    "exam_findings",
    "findings",
    "impression",
    "conclusion",
    "diagnosis",
    "description",
    "summary_text",
    "report_time",
    "last_modifier",
    "last_modifier_id",
    "last_modified_datetime",
    "update_time",
    "document_title",
    "document_status",
    "submitter",
    "submitter_id",
    "submit_datetime",
    "inpat_no",
    "mr_no",
    "name",
    "sex",
    "age_year",
    "age_month",
    "age",
})


def _make_exam_row(**overrides):
    row = {
        **IDENTITY,
        "document_id": "SYN_DOC_EXAM_001",
        "exam_id": "SYN_EXAM_001",
        "item_no": "1",
        "item_id": "SYN_ITEM_001",
        "item_code": "SYN_CODE_001",
        "item_name": "经皮动静脉造影术(检查)",
        "document_title": "",
        "description": "合成影像所见：目标血管显影清晰。",
        "impression": "合成检查结论：未见明显异常。",
        "report_time": "2026-12-01 10:30:00",
        "report_status": "已审核",
        "record_content": "",
    }
    row.update(overrides)
    return row


@pytest.fixture
def projected_record_pool(monkeypatch):
    """模拟实际 SQL 列投影：只返回 source_projection_columns 选中的列。"""
    monkeypatch.setenv("MEDQC_CLINICAL_SOURCE_MODE", "legacy_compat")
    rows: dict[str, list[dict]] = {
        "inpat_registration": [{**IDENTITY, "admission_datetime": "2026-12-01 08:00:00"}],
        "exam_item_report": [],
        "exam_item": [],
    }

    def _select_projected(*, schema, table, institute_id, patient_id, visit_id, limit=3):
        table_rows = rows.get(table, [])
        if not table_rows:
            return []
        available = set(PROD_EXAM_ITEM_REPORT_COLUMNS) if table == "exam_item_report" else set().union(
            *(item.keys() for item in table_rows)
        )
        selected = assembly.source_projection_columns(table, available)
        return [
            {key: value for key, value in deepcopy(item).items() if key in selected}
            for item in table_rows[:limit]
        ]

    monkeypatch.setattr(assembly, "engine", object())
    monkeypatch.setattr(assembly, "_cache_binding", lambda *args, **kwargs: "synthetic-cdm-binding")
    monkeypatch.setattr(assembly, "_select_records", _select_projected)
    monkeypatch.setattr(
        assembly,
        "_get_table_columns",
        lambda schema, table: set(PROD_EXAM_ITEM_REPORT_COLUMNS)
        if table == "exam_item_report"
        else set().union(*(item.keys() for item in rows.get(table, []))),
    )
    forbidden = Mock(side_effect=AssertionError("当前病历池查看不得读写持久化 Bundle"))
    for module, names in (
        (assembly, ("load_domain_bundle", "load_or_assemble_domain_bundle", "_upsert_domain_bundle")),
        (emr_view, ("load_domain_bundle", "load_or_assemble_domain_bundle", "load_bundle_documents")),
    ):
        for name in names:
            monkeypatch.setattr(module, name, forbidden)

    from app.routers import emr_render

    app = FastAPI()
    app.include_router(emr_render.router)
    for dependency in emr_render.router.dependencies:
        app.dependency_overrides[dependency.dependency] = lambda: {}
    app.dependency_overrides[emr_render.get_current_user] = lambda: {
        "id": "tester",
        "role": "super_admin",
    }
    with TestClient(app) as client:
        yield rows, client
    assert not current_view._pending


def _fetch_current_exam_payload(client: TestClient) -> tuple[list[dict], list[dict]]:
    response = client.get(
        f"/api/v1/emr/{IDENTITY['visit_id']}/documents",
        params={**IDENTITY, "source_view": "current", "view": "full"},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    exam_docs = [doc for doc in data["documents"] if doc["doc_type"] == "exam_item_report"]
    exam_tree_nodes = [
        node
        for group in data["documents_tree"]
        if group["key"] != "all"
        for node in group["children"]
        if node["doc_type"] == "exam_item_report"
    ]
    return exam_docs, exam_tree_nodes


def test_single_named_exam_report_preserves_item_name_through_projection_and_api(projected_record_pool):
    """情况①：单份具名报告，目录与详情均显示原项目名，不追加“检查报告”，且保留文书类型与临床内容。"""
    rows, client = projected_record_pool
    rows["exam_item_report"] = [_make_exam_row()]

    assert "item_name" in assembly.source_projection_columns(
        "exam_item_report", set(PROD_EXAM_ITEM_REPORT_COLUMNS)
    )

    exam_docs, exam_tree_nodes = _fetch_current_exam_payload(client)

    assert len(exam_docs) == 1
    assert len(exam_tree_nodes) == 1
    doc = exam_docs[0]
    node = exam_tree_nodes[0]

    assert doc["doc_type"] == "exam_item_report"
    assert doc["document_id"] == "SYN_EXAM_001"
    assert doc["doc_key"] == "exam_item_report::SYN_EXAM_001"
    assert doc["document_title"] == "经皮动静脉造影术(检查)"
    assert doc["label"] == "经皮动静脉造影术(检查)"
    assert doc["doc_name"] == "经皮动静脉造影术(检查)"
    assert node["title"] == "经皮动静脉造影术(检查)"
    assert node["document_id"] == "SYN_EXAM_001"
    assert doc["record_time"] == "2026-12-01 10:30:00"
    assert doc["report_items"][0]["item_name"] == "经皮动静脉造影术(检查)"
    assert "合成影像所见：目标血管显影清晰。" in doc["content"]
    assert "合成检查结论：未见明显异常。" in doc["content"]


def test_two_same_day_exams_keep_separate_titles_and_keys_without_cross_grouping(projected_record_pool):
    """情况②：同住院、同日期的两份不同检查各显示自己的名称，不串组（含带 exam_id 与无 exam_id 回退）。"""
    rows, client = projected_record_pool
    rows["exam_item_report"] = [
        _make_exam_row(
            document_id="SYN_DOC_A",
            exam_id="SYN_EXAM_A",
            item_id="ITEM_A",
            item_name="经皮动静脉造影术(检查)",
            description="合成所见甲",
            impression="合成结论甲",
            report_time="2026-12-01 10:30:00",
        ),
        _make_exam_row(
            document_id="SYN_DOC_B",
            exam_id="SYN_EXAM_B",
            item_id="ITEM_B",
            item_name="经胸超声心动图",
            description="合成所见乙",
            impression="合成结论乙",
            report_time="2026-12-01 10:30:00",
        ),
    ]

    exam_docs, exam_tree_nodes = _fetch_current_exam_payload(client)

    assert len(exam_docs) == 2
    assert len(exam_tree_nodes) == 2
    by_id = {doc["document_id"]: doc for doc in exam_docs}
    tree_by_id = {node["document_id"]: node for node in exam_tree_nodes}

    assert set(by_id) == {"SYN_EXAM_A", "SYN_EXAM_B"}
    assert by_id["SYN_EXAM_A"]["document_title"] == "经皮动静脉造影术(检查)"
    assert by_id["SYN_EXAM_A"]["label"] == "经皮动静脉造影术(检查)"
    assert tree_by_id["SYN_EXAM_A"]["title"] == "经皮动静脉造影术(检查)"
    assert "合成所见甲" in by_id["SYN_EXAM_A"]["content"]
    assert "合成所见乙" not in by_id["SYN_EXAM_A"]["content"]

    assert by_id["SYN_EXAM_B"]["document_title"] == "经胸超声心动图"
    assert by_id["SYN_EXAM_B"]["label"] == "经胸超声心动图"
    assert tree_by_id["SYN_EXAM_B"]["title"] == "经胸超声心动图"
    assert "合成所见乙" in by_id["SYN_EXAM_B"]["content"]
    assert "合成所见甲" not in by_id["SYN_EXAM_B"]["content"]

    # 无 exam_id/exam_no 时按同日期 + item_name 分组，也不应串组。
    rows["exam_item_report"] = [
        _make_exam_row(
            document_id="SYN_FALLBACK_A",
            exam_id="",
            item_id="FB_A",
            document_title="检查报告",
            item_name="经皮动静脉造影术(检查)",
            description="无号所见甲",
            report_time="2026-12-01 10:30:00",
        ),
        _make_exam_row(
            document_id="SYN_FALLBACK_B",
            exam_id="",
            item_id="FB_B",
            document_title="检查报告",
            item_name="经胸超声心动图",
            description="无号所见乙",
            report_time="2026-12-01 10:30:00",
        ),
    ]
    fb_docs, fb_nodes = _fetch_current_exam_payload(client)
    assert len(fb_docs) == 2
    assert {doc["document_title"] for doc in fb_docs} == {"经皮动静脉造影术(检查)", "经胸超声心动图"}
    assert {node["title"] for node in fb_nodes} == {"经皮动静脉造影术(检查)", "经胸超声心动图"}


def test_same_group_empty_first_row_duplicate_and_multi_item_titles_are_stable(projected_record_pool):
    """情况③：同组首行空/后续有名、多明细重名去重、多不同项目汇总顺序稳定。"""
    rows, client = projected_record_pool

    # 3a: 首行空、次行有名，保留全组正文与时间。
    rows["exam_item_report"] = [
        _make_exam_row(
            document_id="SYN_DOC_3A_1",
            exam_id="SYN_EXAM_3A",
            item_no="1",
            item_id="I1",
            item_name="   ",
            description="第一行所见",
            impression="第一行结论",
        ),
        _make_exam_row(
            document_id="SYN_DOC_3A_2",
            exam_id="SYN_EXAM_3A",
            item_no="2",
            item_id="I2",
            item_name="经皮动静脉造影术(检查)",
            description="第二行所见",
            impression="第二行结论",
        ),
    ]
    docs_3a, nodes_3a = _fetch_current_exam_payload(client)
    assert len(docs_3a) == 1
    assert docs_3a[0]["document_id"] == "SYN_EXAM_3A"
    assert docs_3a[0]["document_title"] == "经皮动静脉造影术(检查)"
    assert docs_3a[0]["label"] == "经皮动静脉造影术(检查)"
    assert nodes_3a[0]["title"] == "经皮动静脉造影术(检查)"
    assert "第一行所见" in docs_3a[0]["content"]
    assert "第二行所见" in docs_3a[0]["content"]

    # 3b: 同组多明细重名 -> 去重为单项目名。
    rows["exam_item_report"] = [
        _make_exam_row(
            document_id="SYN_DOC_3B_1",
            exam_id="SYN_EXAM_3B",
            item_no="1",
            item_id="I1",
            item_name="胸部CT平扫",
            description="肺窗所见",
        ),
        _make_exam_row(
            document_id="SYN_DOC_3B_2",
            exam_id="SYN_EXAM_3B",
            item_no="2",
            item_id="I2",
            item_name="胸部CT平扫",
            description="纵隔窗所见",
        ),
    ]
    docs_3b, nodes_3b = _fetch_current_exam_payload(client)
    assert len(docs_3b) == 1
    assert docs_3b[0]["document_title"] == "胸部CT平扫"
    assert nodes_3b[0]["title"] == "胸部CT平扫"

    # 3c: 多不同项目 + 重名，调换输入行顺序后结果保持一致。
    multi_rows = [
        _make_exam_row(
            document_id="SYN_DOC_3C_1",
            exam_id="SYN_EXAM_3C",
            item_no="1",
            item_id="I1",
            item_name="胸部CT平扫",
            description="胸部所见",
        ),
        _make_exam_row(
            document_id="SYN_DOC_3C_2",
            exam_id="SYN_EXAM_3C",
            item_no="2",
            item_id="I2",
            item_name="上腹部CT平扫",
            description="上腹所见",
        ),
        _make_exam_row(
            document_id="SYN_DOC_3C_3",
            exam_id="SYN_EXAM_3C",
            item_no="3",
            item_id="I3",
            item_name="胸部CT平扫",
            description="复核所见",
        ),
    ]
    rows["exam_item_report"] = list(multi_rows)
    docs_forward, nodes_forward = _fetch_current_exam_payload(client)
    rows["exam_item_report"] = list(reversed(multi_rows))
    docs_reversed, nodes_reversed = _fetch_current_exam_payload(client)

    assert len(docs_forward) == 1
    assert docs_forward[0]["document_title"] == "胸部CT平扫等2项"
    assert docs_forward[0]["label"] == "胸部CT平扫等2项"
    assert nodes_forward[0]["title"] == "胸部CT平扫等2项"
    assert docs_reversed[0]["document_title"] == docs_forward[0]["document_title"]
    assert nodes_reversed[0]["title"] == nodes_forward[0]["title"]


def test_blank_group_falls_back_to_generic_exam_report_without_guessing(projected_record_pool):
    """情况④：整组名称为空或仅空白时回退为“检查报告”，不从 item_code、正文或所见猜名称。"""
    rows, client = projected_record_pool
    rows["exam_item_report"] = [
        _make_exam_row(
            document_id="SYN_DOC_4_1",
            exam_id="SYN_EXAM_4",
            item_no="1",
            item_id="I1",
            item_code="CT_CHEST_001",
            item_name="",
            document_title="",
            description="胸部CT平扫：双肺纹理清晰。",
            impression="头颅MRI及胸部CT未见异常。",
            record_content="检查项目：不应从正文猜测",
        ),
        _make_exam_row(
            document_id="SYN_DOC_4_2",
            exam_id="SYN_EXAM_4",
            item_no="2",
            item_id="I2",
            item_code="MRI_BRAIN_002",
            item_name="   \t  ",
            document_title="   ",
            description="无名称第二行所见",
            impression="无名称第二行结论",
        ),
    ]

    exam_docs, exam_tree_nodes = _fetch_current_exam_payload(client)

    assert len(exam_docs) == 1
    assert len(exam_tree_nodes) == 1
    doc = exam_docs[0]
    node = exam_tree_nodes[0]

    assert doc["doc_type"] == "exam_item_report"
    assert doc["document_id"] == "SYN_EXAM_4"
    assert doc["document_title"] == "检查报告"
    assert doc["label"] == "检查报告"
    assert node["title"] == "检查报告"
    assert doc["record_time"] == "2026-12-01 10:30:00"
    assert "胸部CT平扫：双肺纹理清晰。" in doc["content"]
    assert "无名称第二行所见" in doc["content"]


def test_missing_exam_ids_with_same_item_name_keep_distinct_document_titles_and_bodies(
    projected_record_pool,
):
    """P1 回归：缺 exam_id/exam_no、同时间、同 item_name='CTA' 但具体报告标题不同时，不得并组或串正文。"""
    rows, client = projected_record_pool
    rows["exam_item_report"] = [
        _make_exam_row(
            document_id="SYN_DOC_CTA_1",
            exam_id="",
            exam_no="",
            item_id="ITEM_CTA_1",
            item_name="CTA",
            document_title="脑动脉 CTA",
            description="脑动脉合成影像所见： Willis 环显影清晰。",
            impression="脑动脉合成结论：未见明显动脉瘤。",
            report_time="2026-12-01 10:30:00",
        ),
        _make_exam_row(
            document_id="SYN_DOC_CTA_2",
            exam_id="",
            exam_no="",
            item_id="ITEM_CTA_2",
            item_name="CTA",
            document_title="肾动脉 CTA",
            description="肾动脉合成影像所见：双侧肾动脉走形自然。",
            impression="肾动脉合成结论：未见明显狭窄。",
            report_time="2026-12-01 10:30:00",
        ),
    ]

    exam_docs, exam_tree_nodes = _fetch_current_exam_payload(client)

    assert len(exam_docs) == 2
    assert len(exam_tree_nodes) == 2
    assert len({doc["doc_key"] for doc in exam_docs}) == 2
    assert len({doc["document_id"] for doc in exam_docs}) == 2
    assert len({node["doc_key"] for node in exam_tree_nodes}) == 2

    by_title = {doc["document_title"]: doc for doc in exam_docs}
    tree_titles = {node["title"] for node in exam_tree_nodes}
    assert set(by_title) == {"脑动脉 CTA", "肾动脉 CTA"}
    assert tree_titles == {"脑动脉 CTA", "肾动脉 CTA"}

    brain_doc = by_title["脑动脉 CTA"]
    renal_doc = by_title["肾动脉 CTA"]
    assert brain_doc["label"] == "脑动脉 CTA"
    assert renal_doc["label"] == "肾动脉 CTA"
    assert "脑动脉合成影像所见" in brain_doc["content"]
    assert "肾动脉合成影像所见" not in brain_doc["content"]
    assert "肾动脉合成影像所见" in renal_doc["content"]
    assert "脑动脉合成影像所见" not in renal_doc["content"]


def test_missing_exam_ids_with_placeholder_item_name_keep_distinct_exam_names_and_bodies(
    projected_record_pool,
):
    """P1 反例②：缺 exam_id/exam_no、同时间、item_name 均为占位词“检查明细”，按具体 exam_name 区分两份报告且不串正文。"""
    rows, client = projected_record_pool
    rows["exam_item_report"] = [
        _make_exam_row(
            document_id="SYN_DOC_PH_1",
            exam_id="",
            exam_no="",
            item_id="ITEM_PH_1",
            item_name="检查明细",
            exam_name="胸部CT",
            document_title="",
            description="胸部CT合成所见：双肺纹理清晰。",
            impression="胸部CT合成结论：未见明显实变。",
            report_time="2026-12-01 10:30:00",
        ),
        _make_exam_row(
            document_id="SYN_DOC_PH_2",
            exam_id="",
            exam_no="",
            item_id="ITEM_PH_2",
            item_name="检查明细",
            exam_name="腰椎MRI",
            document_title="",
            description="腰椎MRI合成所见：椎间盘信号均匀。",
            impression="腰椎MRI合成结论：未见明显突出。",
            report_time="2026-12-01 10:30:00",
        ),
    ]

    exam_docs, exam_tree_nodes = _fetch_current_exam_payload(client)

    assert len(exam_docs) == 2
    assert len(exam_tree_nodes) == 2
    assert len({doc["doc_key"] for doc in exam_docs}) == 2
    assert len({doc["document_id"] for doc in exam_docs}) == 2
    assert len({node["doc_key"] for node in exam_tree_nodes}) == 2

    by_title = {doc["document_title"]: doc for doc in exam_docs}
    assert set(by_title) == {"胸部CT", "腰椎MRI"}
    assert {node["title"] for node in exam_tree_nodes} == {"胸部CT", "腰椎MRI"}

    ct_doc = by_title["胸部CT"]
    mri_doc = by_title["腰椎MRI"]
    assert ct_doc["label"] == "胸部CT"
    assert mri_doc["label"] == "腰椎MRI"
    assert "胸部CT合成所见" in ct_doc["content"]
    assert "腰椎MRI合成所见" not in ct_doc["content"]
    assert "腰椎MRI合成所见" in mri_doc["content"]
    assert "胸部CT合成所见" not in mri_doc["content"]


def test_shared_exam_id_with_distinct_report_numbers_preserves_own_title_and_linked_item_order_invariance(
    projected_record_pool,
):
    """P2 回归（经真实 API 投影）：同 exam_id 下多份独立 exam_no，保留各自标题且仅用关联项目补名，交换行序结果一致。"""
    rows, client = projected_record_pool
    exam_items_forward = [
        {**IDENTITY, "exam_id": "SYN_SHARED_EXAM", "item_id": "ITEM_HEAD", "item_name": "头颅 CT"},
        {**IDENTITY, "exam_id": "SYN_SHARED_EXAM", "item_id": "ITEM_CHEST", "item_name": "胸部 CT"},
    ]
    exam_items_reversed = list(reversed(exam_items_forward))

    # 2a) 明细缺 item_name，但各自已有具体 document_title -> 保留各自标题，不被项目表汇总覆盖。
    named_report_rows = [
        _make_exam_row(
            document_id="SYN_RPT_DOC_1",
            exam_id="SYN_SHARED_EXAM",
            exam_no="RPT_HEAD",
            item_id="ITEM_HEAD",
            item_name="",
            document_title="头颅 CT 报告",
            description="头颅合成所见",
            impression="头颅合成结论",
        ),
        _make_exam_row(
            document_id="SYN_RPT_DOC_2",
            exam_id="SYN_SHARED_EXAM",
            exam_no="RPT_CHEST",
            item_id="ITEM_CHEST",
            item_name="",
            document_title="胸部 CT 报告",
            description="胸部合成所见",
            impression="胸部合成结论",
        ),
    ]
    for exam_items in (exam_items_forward, exam_items_reversed):
        for report_rows in (named_report_rows, list(reversed(named_report_rows))):
            rows["exam_item"] = list(exam_items)
            rows["exam_item_report"] = list(report_rows)
            exam_docs, exam_tree_nodes = _fetch_current_exam_payload(client)
            assert len(exam_docs) == 2
            assert len(exam_tree_nodes) == 2
            by_id = {doc["document_id"]: doc for doc in exam_docs}
            tree_by_id = {node["document_id"]: node for node in exam_tree_nodes}
            assert set(by_id) == {"RPT_HEAD", "RPT_CHEST"}
            assert by_id["RPT_HEAD"]["doc_key"] == "exam_item_report::RPT_HEAD"
            assert by_id["RPT_CHEST"]["doc_key"] == "exam_item_report::RPT_CHEST"
            assert by_id["RPT_HEAD"]["document_title"] == "头颅 CT 报告"
            assert by_id["RPT_CHEST"]["document_title"] == "胸部 CT 报告"
            assert tree_by_id["RPT_HEAD"]["title"] == "头颅 CT 报告"
            assert tree_by_id["RPT_CHEST"]["title"] == "胸部 CT 报告"
            assert "头颅合成所见" in by_id["RPT_HEAD"]["content"]
            assert "胸部合成所见" not in by_id["RPT_HEAD"]["content"]
            assert "胸部合成所见" in by_id["RPT_CHEST"]["content"]
            assert "头颅合成所见" not in by_id["RPT_CHEST"]["content"]

    # 2b) 明细既缺 item_name 又缺 document_title -> 仅采用按 (exam_id, item_id) 关联到本报告的项目名。
    unnamed_report_rows = [
        {**row, "document_title": ""} for row in named_report_rows
    ]
    for exam_items in (exam_items_forward, exam_items_reversed):
        for report_rows in (unnamed_report_rows, list(reversed(unnamed_report_rows))):
            rows["exam_item"] = list(exam_items)
            rows["exam_item_report"] = list(report_rows)
            exam_docs, exam_tree_nodes = _fetch_current_exam_payload(client)
            assert len(exam_docs) == 2
            assert len(exam_tree_nodes) == 2
            by_id = {doc["document_id"]: doc for doc in exam_docs}
            tree_by_id = {node["document_id"]: node for node in exam_tree_nodes}
            assert set(by_id) == {"RPT_HEAD", "RPT_CHEST"}
            assert by_id["RPT_HEAD"]["document_title"] == "头颅 CT"
            assert by_id["RPT_CHEST"]["document_title"] == "胸部 CT"
            assert tree_by_id["RPT_HEAD"]["title"] == "头颅 CT"
            assert tree_by_id["RPT_CHEST"]["title"] == "胸部 CT"
            assert "头颅合成所见" in by_id["RPT_HEAD"]["content"]
            assert "胸部合成所见" not in by_id["RPT_HEAD"]["content"]
            assert "胸部合成所见" in by_id["RPT_CHEST"]["content"]
            assert "头颅合成所见" not in by_id["RPT_CHEST"]["content"]


def test_shared_exam_id_with_partial_exam_items_does_not_borrow_mismatched_item_key(
    projected_record_pool,
):
    """P2 补洞回归：同 exam_id 下项目表仅有一条 I1->Head CT 时，带明确项目键 I2 的 OTHER 报告不得借用 Head CT。"""
    rows, client = projected_record_pool
    rows["exam_item"] = [
        {**IDENTITY, "exam_id": "SYN_SHARED_PARTIAL", "item_id": "I1", "item_name": "Head CT"},
    ]
    rows["exam_item_report"] = [
        _make_exam_row(
            document_id="SYN_PARTIAL_DOC_1",
            exam_id="SYN_SHARED_PARTIAL",
            exam_no="HEAD",
            item_id="I1",
            item_name="",
            document_title="",
            description="HEAD 报告合成所见",
            impression="HEAD 报告合成结论",
        ),
        _make_exam_row(
            document_id="SYN_PARTIAL_DOC_2",
            exam_id="SYN_SHARED_PARTIAL",
            exam_no="OTHER",
            item_id="I2",
            item_name="",
            document_title="",
            description="OTHER 报告合成所见",
            impression="OTHER 报告合成结论",
        ),
    ]

    exam_docs, exam_tree_nodes = _fetch_current_exam_payload(client)

    assert len(exam_docs) == 2
    assert len(exam_tree_nodes) == 2
    by_id = {doc["document_id"]: doc for doc in exam_docs}
    tree_by_id = {node["document_id"]: node for node in exam_tree_nodes}

    assert set(by_id) == {"HEAD", "OTHER"}
    assert by_id["HEAD"]["doc_key"] == "exam_item_report::HEAD"
    assert by_id["OTHER"]["doc_key"] == "exam_item_report::OTHER"

    assert by_id["HEAD"]["document_title"] == "Head CT"
    assert by_id["HEAD"]["label"] == "Head CT"
    assert tree_by_id["HEAD"]["title"] == "Head CT"
    assert "检查项目：Head CT" in by_id["HEAD"]["content"]
    assert "HEAD 报告合成所见" in by_id["HEAD"]["content"]

    assert by_id["OTHER"]["document_title"] == "检查报告"
    assert by_id["OTHER"]["label"] == "检查报告"
    assert tree_by_id["OTHER"]["title"] == "检查报告"
    assert by_id["OTHER"]["report_items"][0]["item_name"] == ""
    assert "Head CT" not in by_id["OTHER"]["content"]
    assert "OTHER 报告合成所见" in by_id["OTHER"]["content"]

    # OTHER 自带具体标题但项目键 I2 仍未命中项目表时，保留本报告标题且正文不借用 Head CT。
    rows["exam_item_report"][1]["document_title"] = "腹部超声报告"
    docs_named, nodes_named = _fetch_current_exam_payload(client)
    named_other = next(doc for doc in docs_named if doc["document_id"] == "OTHER")
    named_other_node = next(node for node in nodes_named if node["document_id"] == "OTHER")
    assert named_other["document_title"] == "腹部超声报告"
    assert named_other["label"] == "腹部超声报告"
    assert named_other_node["title"] == "腹部超声报告"
    assert named_other["report_items"][0]["item_name"] == ""
    assert "Head CT" not in named_other["content"]
    assert "OTHER 报告合成所见" in named_other["content"]

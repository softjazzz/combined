"""MEDQC-BIZ-FIX-04 临床材料与字段供给永久回归测试。

全程仅使用隔离 SQLite 数据库、合成病例与确定性规则执行，零生产库连接、零真实患者数据、零外部模型调用：
1. 旧 CDM（缺 exam_item_report.order_id / anesthesia_record.anesthesia_method）与候选 CDM 真实 SQLite 读取及动态列兼容；
2. CT/MRI 复合 exam_id（^）与复合 order_id（+）拆分归一化、跨病例/跨就诊/跨模态拒绝、撤销/非目标过滤、不伪造执行时间且不提升整次完整性；
3. 麻醉方式（LX0609-04-04-03）完整 7 场景矩阵；
4. P1 全部 7 项遗漏字段正反例（含抢救医嘱“执行”/“核实”/“大抢救”/“撤销”临床边界）；
5. 7 个结构化文书字段供给与防静默拼接/冲突失败关闭；
6. 独立文件型 SQLite 持久化 -> dispose/重开模拟重启 -> 隔离 FastAPI TestClient Admin/Doctor 双角色 API 读回。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from app.routers import qc_sichuan
from app.services import custom_qc_workspace_service as workspace_mod
from app.services.case_identity import CaseRef
from app.services.luxian_0609 import (
    native_basic_timeliness as basic_timeliness,
    native_exam_lab_execution as exam_lab_exec,
    native_extended_document_execution as extended_doc_exec,
    native_surgery_document_execution as surgery_doc,
    native_tumor_pathology_execution as tumor_pathology,
    rescue_record_completeness as rescue_comp,
    source_evidence_reader as reader,
)
from app.services.luxian_0609.course_quality.rule_018 import _lx018_complaint_text
from app.services.luxian_0609.culture_order_linkage import build_culture_linkage_plan
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.exam_order_linkage import (
    normalize_composite_exam_id,
    resolve_exam_master_order_ids,
    split_composite_ids,
)
from app.services.luxian_0609.exam_report_identity import is_formal_audited_report_status
from app.services.luxian_0609.handbook_exam_lab import (
    build_handbook_ledger,
    course_text,
    evaluate_report_completeness,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.pathology_report_completeness import pathology_report_blocked
from app.services.luxian_0609.structured_field_conflict import (
    detect_document_structured_conflicts,
    structured_narrative_conflict,
)
from app.services.luxian_0609.surgery_procedure_catalog import effective_surgery_level
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.material_review import material_review
from app.services.qc_workspace import batch_record_identity
from app.services.qc_workspace.canonical_result_store import (
    CanonicalResultStore,
    envelope_item_from_rule_result,
    keyed_ref,
)

INST = "INST-FIX04"
PAT = "PAT-FIX04"
VIS = "VIS-FIX04"
SYNTHETIC_HMAC_KEY = "medqc-biz-fix-04-synthetic-hmac-key"


def _create_sqlite_cdm(
    tmp_path: Path,
    *,
    db_name: str,
    candidate_cdm: bool,
    rows_by_table: Mapping[str, Sequence[Mapping[str, Any]]],
):
    """创建隔离的真实 SQLite CDM 库，支持旧 CDM 与候选 CDM 两种物理列集。"""
    db_path = tmp_path / db_name
    engine = create_engine(f"sqlite:///{db_path}")

    exam_item_cols = [
        "institute_id", "patient_id", "visit_id",
        "document_id", "exam_id", "exam_no", "item_id",
        "modality", "exam_name", "item_name", "report_time",
        "exam_result", "exam_impression", "exam_findings",
        "report_status", "document_status", "record_content",
    ]
    if candidate_cdm:
        exam_item_cols.append("order_id")

    anesthesia_cols = [
        "institute_id", "patient_id", "visit_id",
        "document_id", "document_title", "record_time", "submit_datetime",
        "surgery_begin_datetime", "surgery_end_datetime",
        "anesthesia_begin_datetime", "anesthesia_end_datetime",
        "document_status", "record_content",
    ]
    if candidate_cdm:
        anesthesia_cols.extend(
            [
                "anesthesia_method",
                "leave_operateroom_datetime",
                "anesthetist_sign",
                "anesthetist_sign_datetime",
            ]
        )

    table_schemas: dict[str, list[str]] = {
        "exam_item_report": exam_item_cols,
        "exam_master": [
            "institute_id", "patient_id", "visit_id",
            "exam_id", "order_id", "exam_name", "modality",
            "exam_time", "report_time", "exam_result_status",
            "report_status", "record_content",
        ],
        "anesthesia_record": anesthesia_cols,
        "surgery_record": [
            "institute_id", "patient_id", "visit_id",
            "document_id", "document_title", "record_time", "document_status",
            "surgery_name", "surgery_code", "anesthesia_method",
            "surgical_level", "surgery_level", "surgical_incisionheal_level",
            "surgery_begin_time", "surgery_end_time",
            "surgery_process", "record_content",
        ],
        "surgery_application": [
            "institute_id", "patient_id", "visit_id",
            "application_id", "order_id", "surgery_code", "surgery_name",
            "request_surgery_datetime", "request_datetime", "record_datetime",
            "surgery_level", "anesthesia_method", "surgeon",
            "update_time", "record_content",
        ],
        "pathology_exam_master": [
            "institute_id", "patient_id", "visit_id",
            "pathology_exam_id", "pathology_id", "specimen_name",
            "surgery_name", "clinical_history", "request_datetime",
            "specimen_invitro_time", "specimen_fixation_time", "specimen_received_time",
            "record_content",
        ],
        "pathology_exam_report": [
            "institute_id", "patient_id", "visit_id",
            "pathology_exam_id", "pathology_id", "specimen_name",
            "diagnosis", "eye_findings", "microscope_findings",
            "report_datetime", "review_datetime", "reviewer", "reporter",
            "specimen_received_time", "report_status", "record_content",
        ],
        "inpat_nondrug_order": [
            "institute_id", "patient_id", "visit_id",
            "order_id", "order_name", "order_status",
            "start_time", "order_time", "prescribed_datetime",
            "carried_datetime", "canceled_datetime",
        ],
        "admission_record": [
            "institute_id", "patient_id", "visit_id",
            "document_id", "document_title", "record_time", "admission_datetime",
            "chief_complaint", "history_of_present_illness", "past_history",
            "document_status", "record_content",
        ],
        "first_course_record": [
            "institute_id", "patient_id", "visit_id",
            "document_id", "document_title", "record_time",
            "case_characteristic", "differential_diagnosis", "treatment_plan",
            "document_status", "record_content",
        ],
        "discharge_record": [
            "institute_id", "patient_id", "visit_id",
            "document_id", "document_title", "record_time",
            "admission_date", "discharge_date", "discharge_order",
            "discharge_condition", "document_status", "record_content",
        ],
        "rescue_record": [
            "institute_id", "patient_id", "visit_id",
            "document_id", "document_title", "record_time",
            "document_status", "record_content",
        ],
        "consent_form": [
            "institute_id", "patient_id", "visit_id",
            "document_id", "document_title", "record_time",
            "document_status", "record_content",
        ],
        "labtest_master": [
            "institute_id", "patient_id", "visit_id",
            "test_id", "order_id", "labtest_subject", "specimen",
            "request_datetime", "report_datetime", "labtest_result_status",
            "record_content",
        ],
        "labtest_item_report": [
            "institute_id", "patient_id", "visit_id",
            "document_id", "test_id", "item_name", "result",
            "report_datetime", "report_status", "document_status", "record_content",
        ],
    }

    with engine.begin() as conn:
        for table, cols in table_schemas.items():
            col_defs = ", ".join(f'"{col}" TEXT' for col in cols)
            conn.execute(text(f'CREATE TABLE "{table}" ({col_defs})'))
            for row in rows_by_table.get(table, ()):
                row_data = {"institute_id": INST, "patient_id": PAT, "visit_id": VIS, **dict(row)}
                filtered = {col: row_data.get(col) for col in cols}
                col_names = ", ".join(f'"{col}"' for col in cols)
                placeholders = ", ".join(f":{col}" for col in cols)
                conn.execute(
                    text(f'INSERT INTO "{table}" ({col_names}) VALUES ({placeholders})'),
                    filtered,
                )
    return engine


def _bind_sqlite_reader(monkeypatch: pytest.MonkeyPatch, engine) -> None:
    """将 source_evidence_reader 绑定到隔离 SQLite 引擎（无 schema 前缀，真实执行 SQL）。"""
    inspector = inspect(engine)
    monkeypatch.setattr(reader.bundle_assembly, "engine", engine)
    monkeypatch.setattr(reader.bundle_assembly, "_source_engine", lambda _schema: engine)
    monkeypatch.setattr(reader.bundle_assembly, "_default_source_schema", lambda: "main")
    monkeypatch.setattr(
        reader,
        "_case_source_schema",
        lambda *, institute_id, patient_id, visit_id, source_schema: "main",
    )
    monkeypatch.setattr(
        reader.bundle_assembly,
        "_qualified_table",
        lambda _schema, table: reader.bundle_assembly._quote_ident(table),
    )
    monkeypatch.setattr(
        reader.bundle_assembly,
        "_get_table_columns",
        lambda _schema, table: [
            col["name"] for col in inspector.get_columns(table)
        ] if inspector.has_table(table) else [],
    )


async def _run_040403(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    with_material_review: bool = False,
    llm_client: Any = None,
):
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-04-04-03",),
        institute_id=INST,
        patient_id=PAT,
        visit_id=VIS,
        source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=tuple(dict(row) for row in rows_by_source.get(source_key, ())),
            truncated=False,
            limit_rows=50,
        ),
    )
    if with_material_review:
        with material_review():
            execution = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
                rule_ids=("LX0609-04-04-03",),
                wrapper_rules=[],
                evidence_payload=None,
                llm_client=llm_client,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                decision_rule_ids=("LX0609-04-04-03",),
            )
    else:
        execution = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-04-03",),
            wrapper_rules=[],
            evidence_payload=None,
            llm_client=llm_client,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=("LX0609-04-04-03",),
        )
    decision = next(d for d in execution.decisions if d.rule_id == "LX0609-04-04-03")
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(decision,),
        expected_rule_ids=("LX0609-04-04-03",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    return reduced, dict(execution.customer_display_facts).get("LX0609-04-04-03")


# ===========================================================================
# 1. 隔离 SQLite：旧 CDM 与候选 CDM 动态列读取端到端验证
# ===========================================================================


@pytest.mark.asyncio
async def test_sqlite_old_cdm_without_new_columns_degrades_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """旧 CDM 缺少 exam_item_report.order_id 与 anesthesia_record.anesthesia_method 时零 SQL 报错。"""
    engine = _create_sqlite_cdm(
        tmp_path,
        db_name="old_cdm.db",
        candidate_cdm=False,
        rows_by_table={
            "exam_item_report": [
                {
                    "document_id": "EIR-OLD-1",
                    "exam_id": "EX-OLD-1",
                    "modality": "CT",
                    "exam_name": "胸部CT平扫",
                    "report_time": "2026-12-01 10:00:00",
                    "exam_impression": "双肺未见明显活动性病变。",
                    "report_status": "已审核",
                }
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-OLD-1",
                    "document_title": "麻醉记录单",
                    "record_time": "2026-12-01 11:00:00+08:00",
                    "surgery_begin_datetime": "2026-12-01 09:00:00+08:00",
                    "surgery_end_datetime": "2026-12-01 10:30:00+08:00",
                    "record_content": "麻醉方式：全身麻醉；术中生命体征平稳。",
                }
            ],
            "surgery_record": [
                {
                    "document_id": "SRG-OLD-1",
                    "document_title": "手术记录",
                    "record_time": "2026-12-01 12:00:00+08:00",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 10:30:00+08:00",
                    "record_content": "顺利完成腹腔镜胆囊切除术。",
                }
            ],
        },
    )
    try:
        _bind_sqlite_reader(monkeypatch, engine)
        exam_rows = reader.read_luxian_0609_snapshot_source_rows(
            source_key="exam_item_report",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        )
        assert len(exam_rows.rows) == 1
        assert "order_id" not in exam_rows.rows[0]
        assert exam_rows.rows[0]["exam_id"] == "EX-OLD-1"

        ane_rows = reader.read_luxian_0609_snapshot_source_rows(
            source_key="anesthesia_record",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        )
        assert len(ane_rows.rows) == 1
        assert "anesthesia_method" not in ane_rows.rows[0]

        # 端到端规则执行：旧 CDM 缺列仍可通过 surgery_record + 麻醉单正文标签完成 04-04-03 判定。
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-04-04-03",),
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
            created_at="2026-12-10T12:00:00+08:00",
        )
        execution = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
            rule_ids=("LX0609-04-04-03",),
            wrapper_rules=[],
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=("LX0609-04-04-03",),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-04-04-03",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        assert reduced.final_state.value == "compliant"
        assert reduced.reason_code == "requirement_satisfied"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_candidate_cdm_reads_all_new_and_p1_fields_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """候选 CDM 补齐全部新列与 P1 字段后，SQLite -> 快照冻结 -> 规则消费端到端打通。"""
    engine = _create_sqlite_cdm(
        tmp_path,
        db_name="candidate_cdm.db",
        candidate_cdm=True,
        rows_by_table={
            "exam_item_report": [
                {
                    "document_id": "EIR-NEW-1",
                    "exam_id": "EX1 ^ EX2",
                    "order_id": " ORD-CT-1 + ORD-CT-1 ",
                    "modality": "CT",
                    "exam_name": "胸部CT平扫",
                    "report_time": "2026-12-01 10:30:00",
                    "exam_impression": "右肺下叶斑片影，建议随访。",
                    "report_status": "已审核",
                }
            ],
            "inpat_nondrug_order": [
                {
                    "order_id": "ORD-CT-1",
                    "order_name": "胸部CT平扫",
                    "order_status": "执行",
                    "prescribed_datetime": "2026-12-01 08:00:00",
                    "carried_datetime": "2026-12-01 09:00:00",
                    "canceled_datetime": None,
                },
                {
                    "order_id": "ORD-CUL-1",
                    "order_name": "痰细菌培养+药敏",
                    "order_status": "执行",
                    "prescribed_datetime": "2026-12-01 08:10:00",
                    "carried_datetime": "2026-12-01 08:40:00",
                    "canceled_datetime": None,
                },
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-NEW-1",
                    "document_title": "麻醉记录单",
                    "record_time": "2026-12-01 11:00:00+08:00",
                    "anesthesia_method": "硬膜外麻醉",
                    "surgery_begin_datetime": "2026-12-01 09:00:00+08:00",
                    "surgery_end_datetime": "2026-12-01 10:30:00+08:00",
                    "leave_operateroom_datetime": "2026-12-01 11:15:00+08:00",
                    "anesthetist_sign": "张麻师",
                    "anesthetist_sign_datetime": "2026-12-01 11:20:00+08:00",
                    "record_content": "术中过程平稳，顺利出室。",
                }
            ],
            "pathology_exam_report": [
                {
                    "pathology_exam_id": "PATH-1",
                    "pathology_id": "P-2026-001",
                    "specimen_name": "胆囊切除标本",
                    "diagnosis": "慢性胆囊炎伴结石",
                    "report_datetime": "",
                    "review_datetime": "2026-12-03 15:00:00",
                    "reviewer": "李病理主任",
                    "report_status": "审核",
                    "record_content": "镜下见慢性炎细胞浸润。",
                }
            ],
            "pathology_exam_master": [
                {
                    "pathology_exam_id": "PATH-1",
                    "pathology_id": "P-2026-001",
                    "specimen_name": "组织标本",
                    "surgery_name": "",
                    "clinical_history": "行腹腔镜胆囊切除术，术后切除标本送检。",
                    "request_datetime": "2026-12-01 11:00:00",
                    "specimen_invitro_time": "2026-12-01 10:25:00",
                    "specimen_fixation_time": "2026-12-01 10:35:00",
                    "specimen_received_time": "2026-12-01 11:30:00",
                    "record_content": "常规送检。",
                }
            ],
            "surgery_record": [
                {
                    "document_id": "SRG-NEW-1",
                    "document_title": "手术记录",
                    "record_time": "2026-12-01 12:00:00+08:00",
                    "surgery_name": "未收录新型微创手术",
                    "surgery_code": "44.1999",
                    "anesthesia_method": "硬膜外麻醉",
                    "surgery_level": "三级",
                    "surgical_incisionheal_level": "Ⅰ/甲",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 10:30:00+08:00",
                    "record_content": "顺利完成手术。",
                }
            ],
            "surgery_application": [
                {
                    "application_id": "APP-1",
                    "order_id": "ORD-SRG-1",
                    "surgery_code": "51.2300",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "request_surgery_datetime": "2026-12-01 09:00:00",
                    "request_datetime": "2026-11-30 16:00:00",
                    "record_datetime": "2026-11-30 16:05:00",
                    "surgery_level": "三级",
                    "anesthesia_method": "全身麻醉",
                    "surgeon": "王主刀",
                    "update_time": "2026-11-30 16:06:00",
                    "record_content": "择期手术申请。",
                }
            ],
            "admission_record": [
                {
                    "document_id": "ADM-1",
                    "record_time": "2026-12-01 08:30:00",
                    "admission_datetime": "2026-12-01 08:00:00",
                    "chief_complaint": "右上腹痛3天",
                    "history_of_present_illness": "3天前无明显诱因出现右上腹隐痛。",
                    "past_history": "既往高血压病史5年。",
                    "record_content": "主诉：右上腹痛3天。\n现病史：3天前无明显诱因出现右上腹隐痛。\n既往史：既往高血压病史5年。",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "FC-1",
                    "record_time": "2026-12-01 10:00:00",
                    "case_characteristic": "老年女性，急性起病，右上腹痛3天。",
                    "differential_diagnosis": "需与急性胰腺炎及消化性溃疡穿孔鉴别。",
                    "treatment_plan": "完善腹部CT，予抗感染及解痉止痛治疗。",
                    "record_content": "病例特点：老年女性，急性起病，右上腹痛3天。\n鉴别诊断：需与急性胰腺炎及消化性溃疡穿孔鉴别。\n诊疗计划：完善腹部CT，予抗感染及解痉止痛治疗。",
                }
            ],
            "discharge_record": [
                {
                    "document_id": "DIS-1",
                    "record_time": "2026-12-05 10:00:00",
                    "admission_date": "2026-12-01",
                    "discharge_date": "2026-12-05",
                    "discharge_order": "出院带药：头孢呋辛酯片 0.25g 口服 每日二次。",
                    "discharge_condition": "患者一般情况可，好转出院。",
                    "record_content": "出院情况：患者一般情况可，好转出院。\n出院带药：头孢呋辛酯片 0.25g 口服 每日二次。",
                }
            ],
        },
    )
    try:
        _bind_sqlite_reader(monkeypatch, engine)

        # 验证 exam_item_report.order_id 读取
        exam_snap = reader.read_luxian_0609_snapshot_source_rows(
            source_key="exam_item_report",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        )
        assert exam_snap.rows[0]["order_id"] == " ORD-CT-1 + ORD-CT-1 "

        # 验证 anesthesia_record 4 个新增字段全部读取
        ane_snap = reader.read_luxian_0609_snapshot_source_rows(
            source_key="anesthesia_record",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        )
        assert ane_snap.rows[0]["anesthesia_method"] == "硬膜外麻醉"
        assert ane_snap.rows[0]["leave_operateroom_datetime"] == "2026-12-01 11:15:00+08:00"
        assert ane_snap.rows[0]["anesthetist_sign"] == "张麻师"
        assert ane_snap.rows[0]["anesthetist_sign_datetime"] == "2026-12-01 11:20:00+08:00"

        # 验证 pathology_exam_report review_datetime / reviewer 读取并解锁“审核”正式发布判定
        path_rpt = reader.read_luxian_0609_snapshot_source_rows(
            source_key="pathology_exam_report",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        ).rows[0]
        assert path_rpt["review_datetime"] == "2026-12-03 15:00:00"
        assert path_rpt["reviewer"] == "李病理主任"
        assert is_formal_audited_report_status(path_rpt, key="report_status") is True
        with material_review():
            assert pathology_report_blocked(path_rpt) is False

        # 验证 pathology_exam_master clinical_history + 标本时间读取并被肿瘤病理切除识别消费
        path_mst = reader.read_luxian_0609_snapshot_source_rows(
            source_key="pathology_exam_master",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        ).rows[0]
        assert "切除标本" in path_mst["clinical_history"]
        assert path_mst["specimen_invitro_time"] == "2026-12-01 10:25:00"
        assert path_mst["specimen_fixation_time"] == "2026-12-01 10:35:00"
        assert path_mst["specimen_received_time"] == "2026-12-01 11:30:00"
        mst_mat = tumor_pathology.SourceMaterial(state="present", rows=(path_mst,))
        rpt_mat = tumor_pathology.SourceMaterial(state="empty", rows=())
        assert tumor_pathology._has_surgical_resection_pathology(mst_mat, rpt_mat) is True

        # 验证 surgery_record surgery_level / surgical_incisionheal_level 读取及判定
        srg_row = reader.read_luxian_0609_snapshot_source_rows(
            source_key="surgery_record",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        ).rows[0]
        assert srg_row["surgery_level"] == "三级"
        assert srg_row["surgical_incisionheal_level"] == "Ⅰ/甲"
        assert reader.has_qualified_traditional_surgery_row(srg_row) is True
        assert effective_surgery_level(srg_row) == "三级"

        # 验证 surgery_application 必要申请字段读取
        app_row = reader.read_luxian_0609_snapshot_source_rows(
            source_key="surgery_application",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        ).rows[0]
        assert app_row["application_id"] == "APP-1"
        assert app_row["surgery_name"] == "腹腔镜胆囊切除术"
        assert app_row["request_surgery_datetime"] == "2026-12-01 09:00:00"
        assert app_row["request_datetime"] == "2026-11-30 16:00:00"
        assert app_row["record_datetime"] == "2026-11-30 16:05:00"

        # 验证 inpat_nondrug_order.exam_lab_order 读取 carried_datetime / canceled_datetime
        order_rows = reader.read_luxian_0609_exam_lab_order_rows(
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        ).rows
        assert len(order_rows) == 2
        by_id = {row["order_id"]: row for row in order_rows}
        assert by_id["ORD-CUL-1"]["carried_datetime"] == "2026-12-01 08:40:00"
        assert "canceled_datetime" in by_id["ORD-CUL-1"]

        # 验证 7 个结构化文书字段全部从 SQLite 读取进入快照
        adm_row = reader.read_luxian_0609_snapshot_source_rows(
            source_key="admission_record",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        ).rows[0]
        fc_row = reader.read_luxian_0609_snapshot_source_rows(
            source_key="first_course_record",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        ).rows[0]
        dis_row = reader.read_luxian_0609_snapshot_source_rows(
            source_key="discharge_record",
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema="main",
        ).rows[0]
        assert adm_row["chief_complaint"] == "右上腹痛3天"
        assert "右上腹隐痛" in adm_row["history_of_present_illness"]
        assert "高血压" in adm_row["past_history"]
        assert "右上腹痛3天" in fc_row["case_characteristic"]
        assert "急性胰腺炎" in fc_row["differential_diagnosis"]
        assert "抗感染" in fc_row["treatment_plan"]
        assert "头孢呋辛酯片" in dis_row["discharge_order"]
    finally:
        engine.dispose()


# ===========================================================================
# 2. P0-3 CT/MRI exam_item_report.order_id 全矩阵验证
# ===========================================================================


def test_ct_mri_composite_id_splitting_normalization_and_scope_isolation() -> None:
    """复合 ^ / + 拆分、去空白去重去空项、跨病例/跨住院/非已知医嘱严格拒绝。"""
    assert split_composite_ids(" EX1 ^ EX2 ^ ^ EX1 ", separator="^") == ("EX1", "EX2")
    assert split_composite_ids(" ORD1 + ORD2 + + ORD1 ", separator="+") == ("ORD1", "ORD2")
    assert normalize_composite_exam_id(" EX1 ^ EX2 ^ EX1 ") == "EX1^EX2"

    # PACS 复合 exam_id + HIS 复合 order_id
    assert resolve_exam_master_order_ids(
        {"exam_id": "EX1 ^ EX2", "order_id": " ORD1 + ORD2 + ORD1 "},
        known_order_ids=("ORD1", "ORD2"),
    ) == ("ORD1", "ORD2")
    # 单值 exam_id + 复合 order_id
    assert resolve_exam_master_order_ids(
        {"exam_id": "EX-SINGLE", "order_id": " ORD1 + ORD2 + "},
        known_order_ids=("ORD1", "ORD2"),
    ) == ("ORD1", "ORD2")
    # 东华同住院附加计费项兼容
    assert resolve_exam_master_order_ids(
        {"exam_id": "V1||44^V1||43", "order_id": "V1||43+V1||43"},
        known_order_ids=("V1||43",),
    ) == ("V1||43",)
    # 跨住院前缀拒绝
    assert resolve_exam_master_order_ids(
        {"exam_id": "V1||43^V2||44", "order_id": "V1||43+V1||43"},
        known_order_ids=("V1||43",),
    ) == ()
    assert resolve_exam_master_order_ids(
        {"exam_id": "EX1^EX2", "order_id": "V1||43+V2||44"},
        known_order_ids=("V1||43", "V2||44"),
    ) == ()
    # 跨院区 / 跨患者 / 跨就诊边界拒绝
    scope = {"institute_id": INST, "patient_id": PAT, "visit_id": VIS}
    assert resolve_exam_master_order_ids(
        {"exam_id": "EX1", "order_id": "ORD1", "institute_id": INST, "patient_id": "OTHER-PAT", "visit_id": VIS},
        known_order_ids=("ORD1",),
        expected_scope=scope,
    ) == ()
    assert resolve_exam_master_order_ids(
        {"exam_id": "EX1", "order_id": "ORD1", "institute_id": INST, "patient_id": PAT, "visit_id": "OTHER-VIS"},
        known_order_ids=("ORD1",),
        expected_scope=scope,
    ) == ()
    # 包含未知医嘱号时失败关闭
    assert resolve_exam_master_order_ids(
        {"exam_id": "EX1", "order_id": "ORD1+ORD_UNKNOWN"},
        known_order_ids=("ORD1",),
    ) == ()


def test_ct_mri_report_without_exam_master_preserves_facts_never_fakes_completeness_or_exam_time() -> None:
    """exam_master 为空时保留报告级事实，绝不伪造执行时间，绝不提升为整次检查完整。"""
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-06-01-03",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(
                # 有效 CT 医嘱 + 已撤销 CT 医嘱 + 非目标项（PCT / CT胶片）
                (
                    {"order_id": "ORD-CT-1", "order_name": "胸部CT平扫", "order_status": "执行", "prescribed_datetime": "2026-12-01 08:00:00"},
                    {"order_id": "ORD-CT-CANCEL", "order_name": "头颅CT平扫", "order_status": "撤销", "prescribed_datetime": "2026-12-01 08:05:00"},
                    {"order_id": "ORD-CT-CANCELDT", "order_name": "腹部CT平扫", "order_status": "新开", "canceled_datetime": "2026-12-01 08:20:00"},
                    {"order_id": "ORD-PCT", "order_name": "降钙素原(PCT)测定", "order_status": "执行"},
                    {"order_id": "ORD-FILM", "order_name": "CT胶片费 14*17in", "order_status": "执行"},
                )
                if source_key == reader.CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY
                else ()
                if source_key == "exam_master"
                else (
                    {
                        "document_id": "RPT-CT-1",
                        "exam_id": "EX-CT-1",
                        "order_id": " ORD-CT-1 + ORD-CT-1 ",
                        "modality": "CT",
                        "exam_name": "胸部CT平扫",
                        "report_time": "2026-12-01 10:30:00",
                        "exam_impression": "右肺下叶炎症，建议复查。",
                        "report_status": "已审核",
                    },
                )
                if source_key == "exam_item_report"
                else ()
            ),
            truncated=False,
            limit_rows=200,
        ),
    )
    ledger = build_handbook_ledger(
        rule_ids=("LX0609-06-01-03",),
        snapshot=session.snapshot,
        materials=session.materials,
    )
    evaluation = evaluate_report_completeness("LX0609-06-01-03", ledger)

    # 绝不提升为整次就诊完整：必须保持 data_gap + review_scope_complete=False + exam_master_unconfirmed
    assert evaluation.status == "data_gap"
    assert evaluation.display_facts is not None
    assert evaluation.display_facts["review_scope_complete"] is False
    assert evaluation.display_facts["scope_gap_kind"] == "exam_master_unconfirmed"

    # 报告级事实完整保留；PCT/胶片被排除；两条撤销/含 canceled_datetime 的 CT 医嘱不构成缺失报告缺陷
    events = evaluation.display_facts["event_results"]
    by_name = {ev["event_name"]: ev for ev in events}
    assert "降钙素原(PCT)测定" not in by_name
    assert "CT胶片费 14*17in" not in by_name
    assert by_name["胸部CT平扫"]["event_status"] == "compliant"
    assert by_name["胸部CT平扫"]["issue_kind"] == "report_present"
    assert "右肺下叶炎症" in by_name["胸部CT平扫"]["report_result"]
    assert by_name["胸部CT平扫"]["report_time"] == "2026-12-01 10:30:00"
    assert by_name["头颅CT平扫"]["event_status"] == "not_applicable"
    assert by_name["腹部CT平扫"]["event_status"] == "not_applicable"

    # 确认未伪造 exam_time
    ct_event = next(ev for ev in ledger.events["exam"] if ev.key == "EX-CT-1")
    assert ct_event.rows == ()
    assert all(not row.get("exam_time") and not row.get("exam_datetime") for _, row in ct_event.reports)


def test_ct_mri_rejects_modality_conflict_and_cross_visit_report_row() -> None:
    """模态冲突（CT医嘱连MRI报告）与跨就诊报告行必须失败关闭，绝不误判合规。"""
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-06-01-03",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(
                (
                    {"institute_id": INST, "patient_id": PAT, "visit_id": VIS, "order_id": "ORD-1", "order_name": "胸部CT平扫", "order_status": "已完成"},
                    {"institute_id": INST, "patient_id": PAT, "visit_id": VIS, "order_id": "ORD-2", "order_name": "头颅MRI平扫", "order_status": "已完成"},
                )
                if source_key == reader.CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY
                else (
                    {"institute_id": INST, "patient_id": PAT, "visit_id": VIS, "exam_id": "EX-MOD-CONFLICT", "order_id": "ORD-1", "exam_name": "头颅MRI平扫", "modality": "MRI", "exam_time": "2026-12-01 09:00:00"},
                    {"institute_id": INST, "patient_id": PAT, "visit_id": "OTHER-VISIT", "exam_id": "EX-CROSS-VIS", "order_id": "ORD-2", "exam_name": "头颅MRI平扫", "modality": "MRI", "exam_time": "2026-12-01 09:30:00"},
                )
                if source_key == "exam_master"
                else (
                    {"institute_id": INST, "patient_id": PAT, "visit_id": VIS, "document_id": "R1", "exam_id": "EX-MOD-CONFLICT", "order_id": "ORD-1", "exam_name": "头颅MRI平扫", "modality": "MRI", "report_time": "2026-12-01 10:00:00", "exam_impression": "颅脑未见异常。"},
                    {"institute_id": INST, "patient_id": PAT, "visit_id": "OTHER-VISIT", "document_id": "R2", "exam_id": "EX-CROSS-VIS", "order_id": "ORD-2", "exam_name": "头颅MRI平扫", "modality": "MRI", "report_time": "2026-12-01 10:30:00", "exam_impression": "颅脑未见异常。"},
                )
                if source_key == "exam_item_report"
                else ()
            ),
            truncated=False,
            limit_rows=200,
        ),
    )
    ledger = build_handbook_ledger(
        rule_ids=("LX0609-06-01-03",),
        snapshot=session.snapshot,
        materials=session.materials,
    )
    evaluation = evaluate_report_completeness("LX0609-06-01-03", ledger)
    assert evaluation.status == "data_gap"
    assert evaluation.reason_code == "association_failed"
    for key in ("EX-MOD-CONFLICT", "EX-CROSS-VIS"):
        ev = next(item for item in ledger.events["exam"] if item.key == key)
        assert ev.association_resolved is False


# ===========================================================================
# 3. P0-3 麻醉方式（LX0609-04-04-03）完整 7 场景矩阵
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ("全身麻醉", "硬膜外麻醉"))
async def test_040403_scenario_1_single_nonlocal_surgery_with_anesthesia_record_is_compliant(
    method: str,
) -> None:
    """场景 1：单台非局麻手术 + 有效麻醉记录单 -> compliant。"""
    reduced, facts = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-1",
                    "anesthesia_method": method,
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 10:00:00+08:00",
                    "record_content": "手术顺利。",
                }
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-1",
                    "anesthesia_method": method,
                    "surgery_begin_datetime": "2026-12-01 09:00:00+08:00",
                    "surgery_end_datetime": "2026-12-01 10:00:00+08:00",
                    "record_content": "麻醉过程顺利。",
                }
            ],
        }
    )
    assert reduced.final_state.value == "compliant"
    assert reduced.reason_code == "requirement_satisfied"
    assert facts is not None and facts["verification_kind"] == "anesthesia_record_present"


@pytest.mark.asyncio
@pytest.mark.parametrize("local_method", ("局麻", "局部麻醉", "表面麻醉", "浸润麻醉"))
async def test_040403_scenario_2_single_local_anesthesia_is_not_applicable(
    local_method: str,
) -> None:
    """场景 2：单台单纯局麻（含 局麻/局部麻醉/表面麻醉/浸润麻醉）-> not_applicable。"""
    import json

    class _LocalConfirmClient:
        async def generate(self, prompt: str, **_kwargs):
            payload = {
                "schema_version": "lx0609-anesthesia-method-semantics-v1",
                "events": [{"event": "S1", "method_category": "local_only", "quote": "局麻下手术完成"}],
            }
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
                "_api_time": 0.01,
            }

    reduced, _ = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-LOC",
                    "anesthesia_method": local_method,
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 09:30:00+08:00",
                    "record_content": "局麻下手术完成。",
                }
            ],
            "anesthesia_record": [],
        },
        llm_client=_LocalConfirmClient(),
    )
    assert reduced.final_state.value == "not_applicable"


@pytest.mark.asyncio
async def test_040403_scenario_3_multi_surgery_per_session_never_masks_missing_general() -> None:
    """场景 3：多台手术（1 局麻 + 1 全麻缺麻醉单；2 全麻缺 1 份麻醉单）逐台精确评估。"""
    # 1 台局麻 + 1 台全麻，仅缺全麻麻醉单 -> non_compliant（局麻绝不掩盖全麻缺单）
    reduced_mixed_missing, _ = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-L",
                    "anesthesia_method": "局麻",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 09:30:00+08:00",
                },
                {
                    "document_id": "SRG-G",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-12-03 10:00:00+08:00",
                    "surgery_end_time": "2026-12-03 11:30:00+08:00",
                },
            ],
            "anesthesia_record": [],
        }
    )
    assert reduced_mixed_missing.final_state.value == "non_compliant"

    # 2 台全麻仅 1 份麻醉单 -> non_compliant
    reduced_two_gen_one_missing, _ = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-G1",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 10:00:00+08:00",
                },
                {
                    "document_id": "SRG-G2",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-12-04 14:00:00+08:00",
                    "surgery_end_time": "2026-12-04 15:30:00+08:00",
                },
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-G1",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_datetime": "2026-12-01 09:00:00+08:00",
                    "surgery_end_datetime": "2026-12-01 10:00:00+08:00",
                    "record_content": "第一台全麻记录。",
                }
            ],
        }
    )
    assert reduced_two_gen_one_missing.final_state.value == "non_compliant"

    # 1 台局麻 + 1 台全麻且全麻已有对应麻醉单 -> compliant
    reduced_mixed_ok, _ = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-L",
                    "anesthesia_method": "浸润麻醉",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 09:30:00+08:00",
                },
                {
                    "document_id": "SRG-G",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-12-03 10:00:00+08:00",
                    "surgery_end_time": "2026-12-03 11:30:00+08:00",
                },
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-G",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_datetime": "2026-12-03 10:00:00+08:00",
                    "surgery_end_datetime": "2026-12-03 11:30:00+08:00",
                    "record_content": "全麻记录已完成。",
                }
            ],
        }
    )
    assert reduced_mixed_ok.final_state.value == "compliant"


@pytest.mark.asyncio
async def test_040403_scenario_4_orphan_or_ambiguous_anesthesia_fails_closed() -> None:
    """场景 4：孤立/时间错配/歧义麻醉记录单不崩溃、绝不误判 compliant。"""
    # 单台手术 12-01，麻醉单时间却是 12-06（孤立错配）-> data_gap
    reduced_mismatch, _ = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-1",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 10:00:00+08:00",
                }
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-ORPHAN",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_datetime": "2026-12-06 14:00:00+08:00",
                    "surgery_end_datetime": "2026-12-06 15:00:00+08:00",
                    "record_content": "孤立麻醉记录。",
                }
            ],
        }
    )
    assert reduced_mismatch.final_state.value == "data_gap"
    assert reduced_mismatch.reason_code == "association_failed"

    # 无手术记录且存在 2 份无共同业务键的孤立麻醉记录 -> data_gap
    reduced_multi_orphan, _ = await _run_040403(
        {
            "surgery_record": [],
            "anesthesia_record": [
                {"document_id": "ANE-O1", "anesthesia_method": "全身麻醉", "record_content": "麻醉记录一。"},
                {"document_id": "ANE-O2", "anesthesia_method": "全身麻醉", "record_content": "麻醉记录二。"},
            ],
        }
    )
    assert reduced_multi_orphan.final_state.value == "data_gap"
    assert reduced_multi_orphan.reason_code == "association_failed"


@pytest.mark.asyncio
async def test_040403_scenario_5_conflicting_anesthesia_methods_fail_closed() -> None:
    """场景 5：手术记录与麻醉单麻醉方式冲突（或同单结构化/正文冲突）-> data_gap，绝不误判 not_applicable。"""
    # 5a: 单台手术说全麻，麻醉单说局麻
    r1, _ = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-1",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                }
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-1",
                    "anesthesia_method": "局麻",
                    "surgery_begin_datetime": "2026-12-01 09:00:00+08:00",
                    "record_content": "麻醉记录单。",
                }
            ],
        }
    )
    assert r1.final_state.value == "data_gap"

    # 5b: 多台手术均声明局麻，但同期麻醉单声明全身麻醉 -> 绝不误判 not_applicable
    r2, _ = await _run_040403(
        {
            "surgery_record": [
                {"document_id": "SRG-1", "anesthesia_method": "局麻", "surgery_begin_time": "2026-12-01 09:00:00+08:00"},
                {"document_id": "SRG-2", "anesthesia_method": "局部麻醉", "surgery_begin_time": "2026-12-03 09:00:00+08:00"},
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-1",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_datetime": "2026-12-01 09:00:00+08:00",
                    "record_content": "麻醉记录单。",
                }
            ],
        }
    )
    assert r2.final_state.value == "data_gap"

    # 5c: 麻醉单内部结构化列说全身麻醉，正文“麻醉方式：局麻”冲突 -> data_gap
    r3, _ = await _run_040403(
        {
            "surgery_record": [],
            "anesthesia_record": [
                {
                    "document_id": "ANE-CONF",
                    "anesthesia_method": "全身麻醉",
                    "record_content": "麻醉方式：局麻；记录正文。",
                }
            ],
        }
    )
    assert r3.final_state.value == "data_gap"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_value", (None, "", "-", "未知"))
async def test_040403_scenario_6_missing_or_placeholder_anesthesia_method_fails_closed(
    missing_value: str | None,
) -> None:
    """场景 6：anesthesia_method 缺失或占位符 -> data_gap，绝不默认按局麻跳过。"""
    reduced, _ = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-NULL",
                    "anesthesia_method": missing_value,
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                }
            ],
            "anesthesia_record": [],
        }
    )
    assert reduced.final_state.value == "data_gap"


# ===========================================================================
# 4. P1 全部 7 项（含抢救医嘱“执行”/“核实”/“大抢救”/“撤销”临床边界）
# ===========================================================================


@pytest.mark.asyncio
async def test_p1_rescue_order_clinical_boundary_executed_vs_verified_vs_large_vs_revoked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """抢救医嘱：“执行”+“大抢救”视为已执行触发；“核实”绝不机械等同已执行；“撤销”排除；含 canceled_datetime 失败关闭。"""
    engine = _create_sqlite_cdm(
        tmp_path,
        db_name="rescue_orders.db",
        candidate_cdm=True,
        rows_by_table={
            "inpat_nondrug_order": [
                {"visit_id": "V-EXEC", "order_id": "R-EXEC", "order_name": "大抢救", "order_status": "执行", "canceled_datetime": None},
                {"visit_id": "V-VERIFIED", "order_id": "R-VER", "order_name": "大抢救", "order_status": "核实", "canceled_datetime": None},
                {"visit_id": "V-REVOKED", "order_id": "R-REV", "order_name": "大抢救", "order_status": "撤销", "canceled_datetime": "2026-12-01 09:00:00"},
                {"visit_id": "V-CONFLICT", "order_id": "R-CONF", "order_name": "中抢救", "order_status": "执行", "canceled_datetime": "2026-12-01 09:05:00"},
            ],
            "rescue_record": [],
        },
    )
    try:
        _bind_sqlite_reader(monkeypatch, engine)

        # 1. SQL 读取层状态桶验证
        exec_snap = reader.read_luxian_0609_rescue_order_rows(
            institute_id=INST, patient_id=PAT, visit_id="V-EXEC", source_schema="main",
        )
        assert exec_snap.rows == ({"order_id": "R-EXEC", "status_state": "effective"},)

        ver_snap = reader.read_luxian_0609_rescue_order_rows(
            institute_id=INST, patient_id=PAT, visit_id="V-VERIFIED", source_schema="main",
        )
        assert ver_snap.rows == ({"order_id": "R-VER", "status_state": "verified_unconfirmed"},)

        rev_snap = reader.read_luxian_0609_rescue_order_rows(
            institute_id=INST, patient_id=PAT, visit_id="V-REVOKED", source_schema="main",
        )
        assert rev_snap.rows == ()

        conf_snap = reader.read_luxian_0609_rescue_order_rows(
            institute_id=INST, patient_id=PAT, visit_id="V-CONFLICT", source_schema="main",
        )
        assert conf_snap.rows == ({"order_id": "R-CONF", "status_state": "unresolved"},)

        # 2. 规则层验证（09-01-01 & 09-01-02）：“核实”绝不误判为缺抢救记录违规或 rescue_record_missing_after_trigger
        for visit_id, expected_090101, expected_090102_reason in (
            ("V-EXEC", ("data_gap", "rescue_record_missing_after_trigger"), "rescue_record_missing_after_trigger"),
            ("V-VERIFIED", ("data_gap", "required_field_missing"), "applicability_source_gap"),
            ("V-REVOKED", ("not_applicable", "trigger_absent_complete"), None),
        ):
            session = build_luxian_0609_evidence_read_session(
                selected_rule_ids=("LX0609-09-01-01", "LX0609-09-01-02"),
                institute_id=INST, patient_id=PAT, visit_id=visit_id, source_schema="main",
                created_at="2026-12-10T12:00:00+08:00",
            )
            basic_res = basic_timeliness.execute_luxian_0609_native_basic_timeliness(
                rule_ids=("LX0609-09-01-01",),
                evidence_payload=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                decision_rule_ids=("LX0609-09-01-01",),
            )
            d_090101 = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=basic_res.decisions,
                expected_rule_ids=("LX0609-09-01-01",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )[0]
            assert d_090101.final_state.value != "non_compliant"
            assert (d_090101.final_state.value, d_090101.reason_code) == expected_090101

            comp_res = rescue_comp.execute_rescue_record_completeness(
                snapshot=session.snapshot,
                materials=session.materials,
                llm_client=None,
            )
            d_090102 = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=comp_res.decisions,
                expected_rule_ids=("LX0609-09-01-02",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )[0]
            assert d_090102.final_state.value != "non_compliant"
            if expected_090102_reason is None:
                assert d_090102.final_state.value == "not_applicable"
            else:
                assert d_090102.final_state.value == "data_gap"
                assert d_090102.reason_code == expected_090102_reason
    finally:
        engine.dispose()


def test_p1_culture_order_linkage_receives_carried_datetime_and_pathology_negative_case() -> None:
    """P1 正反例：culture_order_linkage 实际读取 carried_datetime；病理“待审核”仍被拦截。"""
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-06-03-02",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(
                (
                    {
                        "order_id": "CUL-ORD-1",
                        "order_name": "血细菌培养+药敏",
                        "order_status": "执行",
                        "prescribed_datetime": "2026-12-01 08:00:00",
                        "carried_datetime": "2026-12-01 08:25:00",
                    },
                )
                if source_key == reader.CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY
                else (
                    {
                        "test_id": "T-CUL-1",
                        "order_id": "",
                        "labtest_subject": "血培养",
                        "specimen": "静脉血",
                        "request_datetime": "2026-12-01 08:30:00",
                        "report_datetime": "2026-12-03 10:00:00",
                    },
                )
                if source_key == "labtest_master"
                else (
                    {
                        "document_id": "D-CUL-1",
                        "test_id": "T-CUL-1",
                        "item_name": "需氧培养",
                        "result": "阴性",
                        "report_datetime": "2026-12-03 10:00:00",
                        "report_status": "已审核",
                    },
                )
                if source_key == "labtest_item_report"
                else ()
            ),
            truncated=False,
            limit_rows=200,
        ),
    )
    ledger = build_handbook_ledger(
        rule_ids=("LX0609-06-03-02",),
        snapshot=session.snapshot,
        materials=session.materials,
    )
    plan = build_culture_linkage_plan(ledger)
    assert plan.needs_model is True
    assert plan.orders[0].carried_time == datetime(2026, 12, 1, 8, 25, 0)

    # 反例：病理状态“待审核”即使带 review_datetime/reviewer 也必须拦截
    pending_path = {
        "report_status": "待审核",
        "review_datetime": "2026-12-03 15:00:00",
        "reviewer": "李病理主任",
    }
    assert is_formal_audited_report_status(pending_path, key="report_status") is False
    with material_review():
        assert pathology_report_blocked(pending_path) is True


# ===========================================================================
# 5. 第 6 节：7 个结构化文书字段冲突保护与防静默拼接
# ===========================================================================


@pytest.mark.asyncio
async def test_section6_structured_vs_narrative_conflict_protection_never_silently_concatenates() -> None:
    """结构化字段与正文显式栏目一致时兼容通过，实质冲突时失败关闭、绝不静默拼接。"""
    # 5.1 chief_complaint（01-01-02）：一致通过，冲突返回空串触发 data_gap
    consistent_adm = {
        "document_id": "ADM-OK",
        "chief_complaint": "反复咳嗽、咳痰3天",
        "record_content": "主  诉：反复咳嗽、咳痰3天。\n现病史：3天前受凉后出现咳嗽。",
    }
    conflicting_adm = {
        "document_id": "ADM-CONF",
        "chief_complaint": "反复咳嗽、咳痰3天",
        "record_content": "主诉：突发胸痛伴呼吸困难2小时。\n现病史：2小时前突发胸痛。",
    }
    assert _lx018_complaint_text({"admission_record": [consistent_adm]}) == "反复咳嗽、咳痰3天"
    assert _lx018_complaint_text({"admission_record": [conflicting_adm]}) == ""

    session_018 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-01-01-02",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(conflicting_adm,) if source_key == "admission_record" else (
                ({"diagnosis_name": "社区获得性肺炎", "diagnosis_type": "入院诊断", "diagnosis_no": "1"},)
                if source_key == "admission_record_diagnosis"
                else ()
            ),
            truncated=False,
            limit_rows=50,
        ),
    )
    exec_018 = await execute_luxian_0609_native_course_quality_rules(
        rule_ids=("LX0609-01-01-02",),
        wrapper_rules=[],
        evidence_payload=None,
        llm_client=None,
        evidence_snapshot=session_018.snapshot,
        evidence_materials=session_018.materials,
        decision_rule_ids=("LX0609-01-01-02",),
    )
    reduced_018 = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_018.decisions,
        expected_rule_ids=("LX0609-01-01-02",),
        snapshot=session_018.snapshot,
        evidence_materials=session_018.materials,
    )[0]
    assert reduced_018.final_state.value == "data_gap"
    assert reduced_018.reason_code == "required_field_missing"

    # 5.2 first_course_record（case_characteristic / differential_diagnosis / treatment_plan）：
    # 实质冲突时 course_text 绝不把结构化与正文静默拼在一起
    fc_conflict = {
        "case_characteristic": "青年男性，外伤致右股骨骨折。",
        "differential_diagnosis": "需与病理性骨折鉴别。",
        "treatment_plan": "拟行切开复位内固定手术治疗。",
        "record_content": (
            "病例特点：青年男性，外伤致右股骨骨折。\n"
            "鉴别诊断：需与病理性骨折鉴别。\n"
            "诊疗计划：严格保守石膏外固定观察，暂不手术。"
        ),
    }
    assert detect_document_structured_conflicts("first_course_record", fc_conflict) == ("treatment_plan",)
    assert course_text(fc_conflict) == ""

    fc_ok = {
        "case_characteristic": "青年男性，外伤致右股骨骨折。",
        "differential_diagnosis": "需与病理性骨折鉴别。",
        "treatment_plan": "拟行切开复位内固定手术治疗。",
        "record_content": (
            "病例特点：青年男性，外伤致右股骨骨折。\n"
            "鉴别诊断：需与病理性骨折鉴别。\n"
            "诊疗计划：拟行切开复位内固定手术治疗。"
        ),
    }
    assert detect_document_structured_conflicts("first_course_record", fc_ok) == ()
    assert "内固定手术治疗" in course_text(fc_ok)

    # 5.3 admission_record history_of_present_illness / past_history 冲突检测
    assert detect_document_structured_conflicts(
        "admission_record",
        {
            "history_of_present_illness": "3天前无明显诱因出现发热。",
            "past_history": "既往否认高血压、糖尿病。",
            "record_content": "现病史：3天前无明显诱因出现发热。\n既往史：既往糖尿病史15年，规律胰岛素治疗。",
        },
    ) == ("past_history",)

    # 5.4 discharge_order（08-01-02）：结构化说无带药，正文出院带药开具具体药物 -> data_gap
    dis_conflict = {
        "document_id": "DIS-CONF",
        "record_time": "2026-12-05 10:00:00",
        "admission_date": "2026-12-01",
        "discharge_date": "2026-12-05",
        "discharge_order": "出院后规律门诊随访，无需带药。",
        "discharge_condition": "好转出院。",
        "record_content": "出院情况：好转出院。\n出院带药：阿司匹林肠溶片 100mg 口服 每日一次。",
    }
    assert structured_narrative_conflict(
        dis_conflict,
        field_name="discharge_order",
        section_labels=("出院医嘱", "出院带药", "出院用药"),
        skip_if_source_field="discharge_order_source",
    ) is True
    session_080102 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-08-01-02",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(dis_conflict,) if source_key == "discharge_record" else (
                ({"discharge_datetime": "2026-12-05 10:00:00"},)
                if source_key == "inpat_registration"
                else ()
            ),
            truncated=False,
            limit_rows=50,
        ),
    )
    exec_080102 = await extended_doc_exec.execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-08-01-02",),
        decision_rule_ids=("LX0609-08-01-02",),
        evidence_snapshot=session_080102.snapshot,
        evidence_materials=session_080102.materials,
        llm_client=None,
    )
    reduced_080102 = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_080102.decisions,
        expected_rule_ids=("LX0609-08-01-02",),
        snapshot=session_080102.snapshot,
        evidence_materials=session_080102.materials,
    )[0]
    assert reduced_080102.final_state.value == "data_gap"


# ===========================================================================
# 6. 隔离文件型 SQLite 持久化 -> dispose/重开（重启）-> 隔离 FastAPI TestClient 双角色读回
# ===========================================================================


@pytest.mark.asyncio
async def test_isolated_sqlite_restart_and_fastapi_admin_vs_doctor_dual_role_readback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """独立文件型 SQLite 落库 -> dispose 重开模拟进程重启 -> FastAPI TestClient Admin/Doctor 双角色 API 读回。"""
    db_file = tmp_path / "fix04_dual_role_restart.db"
    ref = CaseRef(INST, PAT, VIS)
    job_id = "job-fix04-dual-role"
    selected_rules = ["LX0609-04-04-03", "LX0609-06-01-03"]

    # 阶段 A：通过真实引擎生成 04-04-03（compliant）与 06-01-03（data_gap，保留报告事实）规范化结果
    reduced_040403, facts_040403 = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "SRG-API-1",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 10:30:00+08:00",
                }
            ],
            "anesthesia_record": [
                {
                    "document_id": "ANE-API-1",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_datetime": "2026-12-01 09:00:00+08:00",
                    "surgery_end_datetime": "2026-12-01 10:30:00+08:00",
                    "record_content": "全身麻醉过程顺利。",
                }
            ],
        }
    )
    session_040403 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-04-04-03",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(
                ({"document_id": "SRG-API-1", "anesthesia_method": "全身麻醉", "surgery_begin_time": "2026-12-01 09:00:00+08:00", "surgery_end_time": "2026-12-01 10:30:00+08:00"},)
                if source_key == "surgery_record"
                else ({"document_id": "ANE-API-1", "anesthesia_method": "全身麻醉", "surgery_begin_datetime": "2026-12-01 09:00:00+08:00", "surgery_end_datetime": "2026-12-01 10:30:00+08:00", "record_content": "全身麻醉过程顺利。"},)
                if source_key == "anesthesia_record"
                else ()
            ),
            truncated=False, limit_rows=50,
        ),
    )
    exec_040403 = await surgery_doc.execute_luxian_0609_native_surgery_document_rules(
        rule_ids=("LX0609-04-04-03",), wrapper_rules=[], evidence_payload=None, llm_client=None,
        evidence_snapshot=session_040403.snapshot, evidence_materials=session_040403.materials,
        decision_rule_ids=("LX0609-04-04-03",),
    )
    red_040403 = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_040403.decisions, expected_rule_ids=("LX0609-04-04-03",),
        snapshot=session_040403.snapshot, evidence_materials=session_040403.materials,
    )
    can_040403 = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": "LX0609-04-04-03"}],
        execution_results=[], reduced_decisions=red_040403,
        delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        customer_display_facts=exec_040403.customer_display_facts,
        audit_context={"evidence_snapshot": session_040403.snapshot, "evidence_materials": session_040403.materials},
    )[0]
    assert reduced_040403.final_state.value == "compliant"
    assert facts_040403 is not None

    session_060103 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-06-01-03",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(
                ({"order_id": "ORD-CT-1", "order_name": "胸部CT平扫", "order_status": "执行"},)
                if source_key == reader.CURRENT_VISIT_EXAM_LAB_ORDER_SOURCE_KEY
                else ({"document_id": "RPT-CT-1", "exam_id": "EX-1", "order_id": "ORD-CT-1", "modality": "CT", "exam_name": "胸部CT平扫", "report_time": "2026-12-01 10:00:00", "exam_impression": "右肺小结节。", "report_status": "已审核"},)
                if source_key == "exam_item_report"
                else ()
            ),
            truncated=False, limit_rows=200,
        ),
    )
    exec_060103 = await exam_lab_exec.execute_luxian_0609_native_exam_lab_rules(
        rule_ids=("LX0609-06-01-03",), decision_rule_ids=("LX0609-06-01-03",),
        wrapper_rules=[{"rule_id": "LX0609-06-01-03", "rule_code": "LX0609-06-01-03", "name": "CT/MRI报告完整性"}],
        evidence_payload={}, llm_client=None,
        evidence_snapshot=session_060103.snapshot, evidence_materials=session_060103.materials,
    )
    red_060103 = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_060103.decisions, expected_rule_ids=("LX0609-06-01-03",),
        snapshot=session_060103.snapshot, evidence_materials=session_060103.materials,
    )
    can_060103 = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": "LX0609-06-01-03"}],
        execution_results=[], reduced_decisions=red_060103,
        delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        customer_display_facts=exec_060103.customer_display_facts,
        audit_context={"evidence_snapshot": session_060103.snapshot, "evidence_materials": session_060103.materials},
    )[0]

    item_040403 = {**can_040403, **ref.as_dict(), "record_id": ref.visit_id}
    item_060103 = {**can_060103, **ref.as_dict(), "record_id": ref.visit_id}

    def _wire_workspace(db_path: Path):
        eng = create_engine(f"sqlite:///{db_path}")
        monkeypatch.setattr(workspace_mod, "engine", eng)
        workspace_mod._batch_jobs_table.cache_clear()
        workspace_mod._record_result_envelopes_table.cache_clear()
        md = sa.MetaData()
        bt = workspace_mod._batch_jobs_table(readonly=True).to_metadata(md, schema=None)
        et = workspace_mod._record_result_envelopes_table().to_metadata(md, schema=None)
        md.create_all(eng)
        session_cls = sessionmaker(bind=eng)
        svc = workspace_mod.CustomQCWorkspaceService.__new__(workspace_mod.CustomQCWorkspaceService)
        svc._batch_job_table = bt
        svc._record_result_envelope_table = et
        svc.collect_records = lambda **kwargs: [
            {**row, "mr_no": f"MR-{row['visit_id']}", "department": "普外科"}
            for row in kwargs.get("record_refs") or []
        ]
        monkeypatch.setattr(workspace_mod, "_session", session_cls)
        monkeypatch.setattr(workspace_mod, "customer_safe_projection_key", lambda: SYNTHETIC_HMAC_KEY)
        monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: SYNTHETIC_HMAC_KEY)
        monkeypatch.setattr(batch_record_identity, "customer_safe_projection_key", lambda: SYNTHETIC_HMAC_KEY)
        monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: svc)
        monkeypatch.setattr(qc_sichuan, "_batch_job_owner_filter", lambda _u: None)
        monkeypatch.setattr(
            qc_sichuan,
            "_resolve_shared_sample_pool_latest_job",
            lambda **kwargs: svc.get_batch_job(job_id=kwargs["job_id"]),
        )
        return eng, svc, bt

    # 阶段 B：落库到独立文件型 SQLite 并 dispose 关闭引擎
    engine_write, svc_write, batch_table_write = _wire_workspace(db_file)
    try:
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        filters = {
            "rule_set_key": workspace_mod.LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": workspace_mod.RULE_SET_VERSION,
            "rule_ids": selected_rules,
            "selected_rule_ids": selected_rules,
            "scoped_customer_rule_ids": selected_rules,
            "customer_rule_ids": selected_rules,
            "execution_rule_ids": selected_rules,
            "paused_customer_rule_ids": [],
            "gate_only_customer_rule_ids": [],
            "record_refs": [ref.as_dict()],
        }
        with engine_write.begin() as conn:
            conn.execute(
                batch_table_write.insert().values(
                    id=job_id,
                    draft_id="sichuan-rule-library",
                    created_by="admin-fix04",
                    status="queued",
                    rule_code="LX0609",
                    rule_name="MEDQC-BIZ-FIX-04 双角色重启验证",
                    scope="final",
                    total_records=1,
                    filters_json=json.dumps(filters, ensure_ascii=False),
                    created_at=now,
                    updated_at=now,
                )
            )
        claim = svc_write.mark_batch_job_running(job_id=job_id)
        assert svc_write.complete_batch_job(
            job_id=job_id,
            attempt_filters_json=claim,
            summary={
                "execution_status": "completed",
                "total_records": 1,
                "success_count": 1,
                "failed_count": 0,
                "completed_rule_count": 2,
                "failed_rule_count": 0,
                "failed_rule_ids": [],
                "rule_results": [
                    {"rule_code": "LX0609-04-04-03", "items": [item_040403]},
                    {"rule_code": "LX0609-06-01-03", "items": [item_060103]},
                ],
            },
            items=[item_040403, item_060103],
            failed_records=[],
        )
    finally:
        engine_write.dispose()

    # 阶段 C：重新打开同一 SQLite 文件（模拟进程重启），通过真实 FastAPI TestClient 进行 Admin vs Doctor 双角色读回
    engine_read, _, _ = _wire_workspace(db_file)
    try:
        active_user: dict[str, Any] = {"id": "admin-fix04", "roles": ["admin"], "is_demo_account": False}
        active_scope: list[Any] = [None]

        app = FastAPI()

        @app.middleware("http")
        async def _inject_scope(request, call_next):
            request.state.trace_id = f"trace-{active_user['id']}"
            if active_scope[0] is not None:
                request.state.doctor_case_scope = active_scope[0]
            return await call_next(request)

        app.dependency_overrides[qc_sichuan.get_current_user] = lambda: dict(active_user)
        app.include_router(qc_sichuan.router)

        rec_ref = keyed_ref("rec", ref.as_key(), hmac_key=SYNTHETIC_HMAC_KEY)
        with TestClient(app) as client:
            # Admin 读回：从重启后的隔离 SQLite 规范化信封完整读回 compliant 与 data_gap（含 CT 报告级事实）
            admin_job = client.get(f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}")
            assert admin_job.status_code == 200, admin_job.text
            admin_rec = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{rec_ref}/result"
            )
            assert admin_rec.status_code == 200, admin_rec.text
            admin_data = admin_rec.json()["data"]
            assert admin_data["data_origin"] == "canonical_result_envelope"
            assert admin_data["completed_rule_count"] == 2
            admin_rules = {item["rule_id"]: item for item in admin_data["items"]}
            assert admin_rules["LX0609-04-04-03"]["status"] == "compliant"
            assert admin_rules["LX0609-06-01-03"]["status"] == "data_gap"
            ct_facts = admin_rules["LX0609-06-01-03"]["customer_display_facts"]
            assert ct_facts["review_scope_complete"] is False
            assert ct_facts["scope_gap_kind"] == "exam_master_unconfirmed"

            # Doctor 读回（带医生病例范围约束）：遵循双角色隔离，不暴露 data_gap 待核细节与原始患者键
            active_user.clear()
            active_user.update({"id": "doc-fix04", "roles": ["doctor"], "is_demo_account": False})
            active_scope[0] = SimpleNamespace(case_refs={(INST, PAT, VIS)})

            doc_job = client.get(f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}")
            assert doc_job.status_code == 200, doc_job.text
            doc_rec = client.get(
                f"/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}/records/{rec_ref}/result"
            )
            assert doc_rec.status_code == 200, doc_rec.text
            doc_data = doc_rec.json()["data"]
            assert doc_data["data_origin"] == "canonical_result_envelope"
            assert doc_data["confirmed_issue_count"] == 0
            assert doc_data["items"] == []
            assert doc_data["failed_rules"] == []
            assert "patient_id" not in doc_data
    finally:
        engine_read.dispose()


# ===========================================================================
# 7. R2 回归：P1-1 麻醉方式冲突拦截（绝不误判 not_applicable）与 P1-2 结构化/正文极性及数值冲突保护
# ===========================================================================


@pytest.mark.asyncio
async def test_r2_p1_1_anesthesia_method_conflict_blocks_local_exemption_across_all_paths() -> None:
    """P1-1：多台全声明局麻、单台手术、同台多记录任一存在麻醉方式冲突时严格返回 data_gap，同时保留无冲突局麻豁免。"""
    # 1. Codex 探针：多台手术均声明“局麻”，但麻醉记录单内部结构化“局麻”与正文“麻醉方式：全身麻醉。”冲突
    multi_local_rows = [
        {
            "document_id": "S1",
            "anesthesia_method": "局麻",
            "surgery_begin_time": "2026-12-01 09:00:00+08:00",
            "surgery_end_time": "2026-12-01 10:00:00+08:00",
        },
        {
            "document_id": "S2",
            "anesthesia_method": "局麻",
            "surgery_begin_time": "2026-12-02 09:00:00+08:00",
            "surgery_end_time": "2026-12-02 10:00:00+08:00",
        },
    ]
    conflicting_ane = {
        "document_id": "A1",
        "anesthesia_method": "局麻",
        "record_content": "麻醉方式：全身麻醉。",
        "surgery_begin_time": multi_local_rows[0]["surgery_begin_time"],
    }
    assert not surgery_doc._single_anesthesia_record_method(conflicting_ane)
    assert surgery_doc._anesthesia_record_method_has_conflict(conflicting_ane) is True
    r_multi_conflict, _ = await _run_040403(
        {"surgery_record": multi_local_rows, "anesthesia_record": [conflicting_ane]}
    )
    assert r_multi_conflict.final_state.value == "data_gap"

    # 2. 多台全声明局麻，但麻醉单无结构化字段且正文含互相矛盾的双标签 -> data_gap
    r_multi_narrative_conflict, _ = await _run_040403(
        {
            "surgery_record": multi_local_rows,
            "anesthesia_record": [
                {
                    "document_id": "A-NAR",
                    "record_content": "麻醉方式：局麻；后转为麻醉方式：全身麻醉。",
                    "surgery_begin_time": multi_local_rows[0]["surgery_begin_time"],
                }
            ],
        }
    )
    assert r_multi_narrative_conflict.final_state.value == "data_gap"

    # 3. 单台手术记录自身结构化“局麻”与正文“麻醉方式：全身麻醉。”冲突 -> data_gap
    r_single_srg_conflict, _ = await _run_040403(
        {
            "surgery_record": [
                {
                    "document_id": "S-CONF",
                    "anesthesia_method": "局麻",
                    "record_content": "手术记录\n麻醉方式：全身麻醉。",
                    "surgery_begin_time": "2026-12-01 09:00:00+08:00",
                    "surgery_end_time": "2026-12-01 10:00:00+08:00",
                }
            ],
            "anesthesia_record": [],
        }
    )
    assert r_single_srg_conflict.final_state.value == "data_gap"

    # 4. 单台手术“局麻” + 内部冲突麻醉记录单 -> data_gap
    r_single_ane_conflict, _ = await _run_040403(
        {"surgery_record": [multi_local_rows[0]], "anesthesia_record": [conflicting_ane]}
    )
    assert r_single_ane_conflict.final_state.value == "data_gap"

    # 5. 同一台次存在两份麻醉单且局麻/全麻冲突 -> data_gap
    r_same_session_ane_conflict, _ = await _run_040403(
        {
            "surgery_record": [multi_local_rows[0]],
            "anesthesia_record": [
                {
                    "document_id": "A-LOC",
                    "anesthesia_method": "局麻",
                    "surgery_begin_datetime": multi_local_rows[0]["surgery_begin_time"],
                    "record_content": "麻醉方式：局麻。",
                },
                {
                    "document_id": "A-GEN",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_datetime": multi_local_rows[0]["surgery_begin_time"],
                    "record_content": "麻醉方式：全身麻醉。",
                },
            ],
        }
    )
    assert r_same_session_ane_conflict.final_state.value == "data_gap"

    # 6. 同一台次存在两份手术记录且局麻/全麻冲突 -> data_gap
    r_same_session_srg_conflict, _ = await _run_040403(
        {
            "surgery_record": [
                multi_local_rows[0],
                {
                    "document_id": "S1-GEN",
                    "anesthesia_method": "全身麻醉",
                    "surgery_begin_time": multi_local_rows[0]["surgery_begin_time"],
                    "surgery_end_time": multi_local_rows[0]["surgery_end_time"],
                },
            ],
            "anesthesia_record": [],
        }
    )
    assert r_same_session_srg_conflict.final_state.value == "data_gap"

    # 7. 无冲突多台单纯局麻（无麻醉单或附一致局麻麻醉单）仍保留 not_applicable 豁免
    r_multi_clean_empty, _ = await _run_040403(
        {"surgery_record": multi_local_rows, "anesthesia_record": []}
    )
    assert r_multi_clean_empty.final_state.value == "not_applicable"

    import json

    class _LocalPairedConfirmClient:
        async def generate(self, prompt: str, **_kwargs):
            payload = {
                "schema_version": "lx0609-anesthesia-method-semantics-v1",
                "events": [{"event": "S1", "method_category": "local_only", "quote": "麻醉方式：局部麻醉"}],
            }
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
                "_api_time": 0.01,
            }

    r_multi_clean_paired, _ = await _run_040403(
        {
            "surgery_record": multi_local_rows,
            "anesthesia_record": [
                {
                    "document_id": "A-LOC-OK",
                    "anesthesia_method": "局麻",
                    "record_content": "麻醉方式：局部麻醉。",
                    "surgery_begin_time": multi_local_rows[0]["surgery_begin_time"],
                }
            ],
        },
        llm_client=_LocalPairedConfirmClient(),
    )
    assert r_multi_clean_paired.final_state.value == "not_applicable"


@pytest.mark.parametrize(
    ("source_key", "field_name", "structured", "narrative"),
    [
        # Codex 3 个核心反例
        ("first_course_record", "treatment_plan", "手术", "诊疗计划：暂不手术"),
        ("admission_record", "past_history", "糖尿病", "既往史：否认糖尿病"),
        ("discharge_record", "discharge_order", "阿司匹林100mg", "出院医嘱：阿司匹林200mg"),
        # 扩展极性/处置/剂量/单位/频次/病程冲突
        ("admission_record", "chief_complaint", "咳嗽", "主诉：无咳嗽"),
        ("admission_record", "chief_complaint", "右下腹痛3天", "主诉：右下腹痛10天"),
        ("first_course_record", "treatment_plan", "继续服用阿司匹林", "诊疗计划：停用阿司匹林"),
        ("first_course_record", "treatment_plan", "行手术治疗", "诊疗计划：保守治疗"),
        ("discharge_record", "discharge_order", "阿司匹林100mg", "出院医嘱：阿司匹林100g"),
        ("discharge_record", "discharge_order", "阿司匹林100mg", "出院医嘱：阿司匹林100ml"),
        ("discharge_record", "discharge_order", "阿司匹林100mg 每次1片", "出院医嘱：阿司匹林100mg 每次2片"),
        ("discharge_record", "discharge_order", "阿司匹林100mg 每日1次", "出院医嘱：阿司匹林100mg bid"),
        ("admission_record", "past_history", "肺结核", "既往史：急性阑尾炎"),
    ],
)
def test_r2_p1_2_structured_narrative_conflicts_detected(
    source_key: str,
    field_name: str,
    structured: str,
    narrative: str,
) -> None:
    """P1-2：否定极性反转、剂量/单位/频次/病程矛盾及实质不相关均必须检出冲突。"""
    row = {field_name: structured, "record_content": narrative}
    assert field_name in detect_document_structured_conflicts(source_key, row)


@pytest.mark.parametrize(
    ("source_key", "field_name", "structured", "narrative"),
    [
        # 双侧共同否定保持兼容
        ("admission_record", "past_history", "否认高血压、糖尿病", "既往史：否认高血压及糖尿病"),
        # 完整正文补充无关阴性症状/病史/处置保持兼容（否定作用域不越界）
        ("admission_record", "chief_complaint", "右下腹痛3天", "主诉：右下腹痛3天，无发热寒战"),
        ("admission_record", "past_history", "高血压病史10年", "既往史：高血压病史10年，否认糖尿病病史"),
        ("first_course_record", "treatment_plan", "继续抗感染治疗", "诊疗计划：继续抗感染治疗，不予手术治疗"),
        # 精简摘要 vs 完整展开（已有数值一致、新增不同量纲细节不矛盾）
        (
            "admission_record",
            "chief_complaint",
            "右下腹痛3天",
            "主诉：患者3天前无明显诱因出现右下腹持续性隐痛，伴恶心纳差，体温38.2℃",
        ),
        # 等效剂量与等效频次归一化兼容
        ("discharge_record", "discharge_order", "阿司匹林0.1g", "出院医嘱：阿司匹林100mg 口服 每日一次"),
        ("discharge_record", "discharge_order", "头孢呋辛酯片 0.25g 每日二次", "出院医嘱：头孢呋辛酯片 250mg bid"),
    ],
)
def test_r2_p1_2_compatible_structured_narrative_no_false_positives(
    source_key: str,
    field_name: str,
    structured: str,
    narrative: str,
) -> None:
    """P1-2：共同否定、无关阴性补充、精简摘要展开及等效单位换算不得误报冲突。"""
    row = {field_name: structured, "record_content": narrative}
    assert detect_document_structured_conflicts(source_key, row) == ()


@pytest.mark.asyncio
async def test_r2_p1_2_real_business_consumers_fail_closed_on_conflicts() -> None:
    """P1-2：通过真实业务消费者 rule_018 / discharge_family / handbook_exam_lab::course_text 端到端验证。"""
    # 1. handbook_exam_lab.course_text：treatment_plan="手术" vs "诊疗计划：暂不手术" 拒绝静默拼接
    fc_row = {"treatment_plan": "手术", "record_content": "诊疗计划：暂不手术"}
    assert course_text(fc_row) == ""

    # 2. course_quality/rule_018 (LX0609-01-01-02)：病程天数冲突与否定极性冲突均触发 data_gap
    for structured_cc, narrative_cc in (
        ("右下腹痛3天", "主诉：右下腹痛10天。"),
        ("咳嗽", "主诉：无咳嗽。"),
    ):
        adm_row = {
            "document_id": "ADM-R2-CONF",
            "chief_complaint": structured_cc,
            "record_content": narrative_cc,
        }
        assert _lx018_complaint_text({"admission_record": [adm_row]}) == ""
        session_018 = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-01-01-02",),
            institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
            created_at="2026-12-10T12:00:00+08:00",
            row_reader=lambda *, source_key, _adm=adm_row, **_kw: SnapshotSourceRows.create(
                source_key=source_key,
                rows=(_adm,) if source_key == "admission_record" else (
                    ({"diagnosis_name": "急性阑尾炎", "diagnosis_type": "入院诊断", "diagnosis_no": "1"},)
                    if source_key == "admission_record_diagnosis"
                    else ()
                ),
                truncated=False,
                limit_rows=50,
            ),
        )
        exec_018 = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=("LX0609-01-01-02",),
            wrapper_rules=[],
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=session_018.snapshot,
            evidence_materials=session_018.materials,
            decision_rule_ids=("LX0609-01-01-02",),
        )
        reduced_018 = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_018.decisions,
            expected_rule_ids=("LX0609-01-01-02",),
            snapshot=session_018.snapshot,
            evidence_materials=session_018.materials,
        )[0]
        assert reduced_018.final_state.value == "data_gap"
        assert reduced_018.reason_code == "required_field_missing"

    # 兼容对照：主诉正文补充无关阴性症状时 rule_018 正常提取主诉
    compatible_adm = {
        "document_id": "ADM-R2-OK",
        "chief_complaint": "右下腹痛3天",
        "record_content": "主诉：右下腹痛3天，无发热寒战。",
    }
    assert _lx018_complaint_text({"admission_record": [compatible_adm]}) == "右下腹痛3天"

    # 3. extended_document/discharge_family (LX0609-08-01-02)：阿司匹林100mg vs 阿司匹林200mg -> data_gap
    dis_dose_conflict = {
        "document_id": "DIS-R2-DOSE",
        "record_time": "2026-12-05 10:00:00",
        "admission_date": "2026-12-01",
        "discharge_date": "2026-12-05",
        "discharge_order": "阿司匹林100mg",
        "discharge_condition": "好转出院。",
        "record_content": "出院情况：好转出院。\n出院医嘱：阿司匹林200mg",
    }
    session_080102 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-08-01-02",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(dis_dose_conflict,) if source_key == "discharge_record" else (
                ({"discharge_datetime": "2026-12-05 10:00:00"},)
                if source_key == "inpat_registration"
                else ()
            ),
            truncated=False,
            limit_rows=50,
        ),
    )
    exec_080102 = await extended_doc_exec.execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-08-01-02",),
        decision_rule_ids=("LX0609-08-01-02",),
        evidence_snapshot=session_080102.snapshot,
        evidence_materials=session_080102.materials,
        llm_client=None,
    )
    reduced_080102 = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_080102.decisions,
        expected_rule_ids=("LX0609-08-01-02",),
        snapshot=session_080102.snapshot,
        evidence_materials=session_080102.materials,
    )[0]
    assert reduced_080102.final_state.value == "data_gap"
    assert reduced_080102.reason_code == "required_field_missing"


@pytest.mark.parametrize(
    ("a", "b", "expected_conflict"),
    [
        ("1.5mg", "15mg", True),
        ("1.5mg", "1500ug", False),
        ("100mg", "200mg", True),
        ("1.0mg", "10mg", True),
    ],
)
def test_r2_p1_2_decimal_dose_conflict_not_masked_by_punct_strip(
    a: str, b: str, expected_conflict: bool
) -> None:
    """Codex R2 复审反例：保留小数点进入数值比对，防止 1.5mg/15mg、1.0mg/10mg 被去标点误判相同。"""
    row = {
        "discharge_order": f"阿司匹林{a}",
        "record_content": f"出院医嘱：阿司匹林{b}",
    }
    assert bool(detect_document_structured_conflicts("discharge_record", row)) is expected_conflict


@pytest.mark.asyncio
async def test_r2_p1_2_decimal_dose_conflict_blocks_080102_before_llm() -> None:
    """Codex R2 真实消费者反例：阿司匹林1.5mg vs 15mg 在 llm_client=None 时即由冲突护栏拦为 data_gap。"""
    dis_decimal_conflict = {
        "document_id": "DIS-R2-DECIMAL",
        "record_time": "2026-12-05 10:00:00",
        "admission_date": "2026-12-01",
        "discharge_date": "2026-12-05",
        "discharge_order": "阿司匹林1.5mg",
        "discharge_condition": "好转出院。",
        "record_content": "出院情况：好转出院。\n出院医嘱：阿司匹林15mg",
    }
    session_080102 = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-08-01-02",),
        institute_id=INST, patient_id=PAT, visit_id=VIS, source_schema=None,
        created_at="2026-12-10T12:00:00+08:00",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=(dis_decimal_conflict,) if source_key == "discharge_record" else (
                ({"discharge_datetime": "2026-12-05 10:00:00"},)
                if source_key == "inpat_registration"
                else ()
            ),
            truncated=False,
            limit_rows=50,
        ),
    )
    exec_080102 = await extended_doc_exec.execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-08-01-02",),
        decision_rule_ids=("LX0609-08-01-02",),
        evidence_snapshot=session_080102.snapshot,
        evidence_materials=session_080102.materials,
        llm_client=None,
    )
    reduced_080102 = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_080102.decisions,
        expected_rule_ids=("LX0609-08-01-02",),
        snapshot=session_080102.snapshot,
        evidence_materials=session_080102.materials,
    )[0]
    assert reduced_080102.final_state.value == "data_gap"
    assert reduced_080102.reason_code == "required_field_missing"

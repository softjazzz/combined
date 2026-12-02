"""Unit & service integration tests for Full-Table CDM Deep-Clone + Surgical Diff Override."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import MetaData, Table, Column, String, Text, Integer, Boolean, Date, DateTime, create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import clinical_connection
from app.routers import emr_render, qc_sample_pools
from app.services import custom_qc_sample_pool_service as pool_service_mod
from app.services import customer_record_deep_clone as deep_clone
from app.services.bundles import emr_view
from app.services.clinical_sources import legacy_snapshot
from app.services.customer_record_deep_clone import (
    BUSINESS_IDS,
    CUSTOMER_TEST_INSTITUTE_ID,
    CaseIdentity,
    CloneResult,
    apply_diff_ops,
    build_clone_identity_map,
    cleanup_cloned_case,
    clone_and_remap_rows,
    resolve_source_engine,
    resolve_source_schema,
    validate_column_lengths,
)


def _sample_catalog() -> dict[str, dict[str, Any]]:
    def col(dtype: str, *, nullable: bool = True, length: int | None = None, generated: bool = False, default: Any = None):
        return {
            "type": dtype,
            "nullable": nullable,
            "length": length,
            "generated": generated,
            "default": default,
        }

    return {
        "patient_information": {
            "columns": {
                "institute_id": col("character varying", nullable=False, length=100),
                "patient_id": col("character varying", nullable=False, length=100),
                "name": col("character varying", length=20),
                "contact_name": col("character varying", length=12),
                "id_card_no": col("character varying", length=20),
                "contact_number": col("character varying", length=15),
                "currentaddress": col("character varying", length=100),
                "record_content": col("text"),
            },
            "target_columns": {},
            "primary_key": ["institute_id", "patient_id"],
        },
        "inpat_registration": {
            "columns": {
                "institute_id": col("character varying", nullable=False, length=100),
                "patient_id": col("character varying", nullable=False, length=100),
                "visit_id": col("character varying", nullable=False, length=100),
                "name": col("character varying", length=50),
                "mr_no": col("character varying", length=50),
                "dept_name": col("character varying", length=50),
                "sex": col("character varying", length=10),
                "age": col("character varying", length=20),
            },
            "target_columns": {},
            "primary_key": ["institute_id", "patient_id", "visit_id"],
        },
        "admission_record": {
            "columns": {
                "institute_id": col("character varying", nullable=False, length=100),
                "patient_id": col("character varying", nullable=False, length=100),
                "visit_id": col("character varying", nullable=False, length=100),
                "document_id": col("character varying", nullable=False, length=100),
                "document_title": col("character varying", length=100),
                "document_status": col("character varying", nullable=False, length=50),
                "record_datetime": col("timestamp without time zone"),
                "submit_datetime": col("timestamp without time zone"),
                "update_time": col("timestamp without time zone"),
                "submitter": col("character varying", length=50),
                "name": col("character varying", length=50),
                "mr_no": col("character varying", length=50),
                "dept_name": col("character varying", length=50),
                "record_content": col("text"),
                "v2_schema": col("text"),
                "extra_json": col("jsonb"),
            },
            "target_columns": {},
            "primary_key": ["institute_id", "patient_id", "visit_id", "document_id"],
        },
        "consultation_record": {
            "columns": {
                "institute_id": col("character varying", nullable=False, length=100),
                "patient_id": col("character varying", nullable=False, length=100),
                "visit_id": col("character varying", nullable=False, length=100),
                "document_id": col("character varying", nullable=False, length=100),
                "document_title": col("character varying", length=100),
                "document_status": col("character varying", nullable=False, length=50),
                "record_time": col("timestamp with time zone"),
                "submit_datetime": col("timestamp without time zone"),
                "update_time": col("timestamp without time zone"),
                "submitter": col("character varying", length=50),
                "record_content": col("text"),
            },
            "target_columns": {},
            "primary_key": ["institute_id", "patient_id", "visit_id", "document_id"],
        },
        "daily_course_record": {
            "columns": {
                "institute_id": col("character varying", nullable=False, length=100),
                "patient_id": col("character varying", nullable=False, length=100),
                "visit_id": col("character varying", nullable=False, length=100),
                "document_id": col("character varying", nullable=False, length=100),
                "document_title": col("character varying", length=100),
                "document_status": col("character varying", nullable=False, length=50),
                "record_time": col("character varying", length=50),
                "record_datetime": col("timestamp without time zone"),
                "submitter": col("character varying", length=50),
                "record_content": col("text"),
                "seq_no": col("integer", nullable=False),
            },
            "target_columns": {},
            "primary_key": ["institute_id", "patient_id", "visit_id", "document_id", "seq_no"],
        },
        "inpat_nondrug_order": {
            "columns": {
                "institute_id": col("character varying", nullable=False, length=100),
                "patient_id": col("character varying", nullable=False, length=100),
                "visit_id": col("character varying", nullable=False, length=100),
                "order_id": col("character varying", nullable=False, length=100),
                "group_id": col("character varying", length=100),
                "document_title": col("character varying", length=100),
                "order_datetime": col("timestamp without time zone"),
                "record_content": col("text"),
                "required_flag": col("boolean", nullable=False),
            },
            "target_columns": {},
            "primary_key": ["institute_id", "patient_id", "visit_id", "order_id"],
        },
        "blood_application": {
            "columns": {
                "institute_id": col("character varying", nullable=False, length=100),
                "patient_id": col("character varying", nullable=False, length=100),
                "visit_id": col("character varying", nullable=False, length=100),
                "application_id": col("character varying", nullable=False, length=100),
                "document_title": col("character varying", length=100),
                "record_time": col("character varying", length=50),
                "record_content": col("text"),
            },
            "target_columns": {},
            "primary_key": ["institute_id", "patient_id", "visit_id", "application_id"],
        },
    }


def _sample_source_rows(src: CaseIdentity) -> dict[str, list[dict[str, Any]]]:
    return {
        "patient_information": [
            {
                "institute_id": src.institute_id,
                "patient_id": src.patient_id,
                "name": "张伟明",
                "contact_name": "张伟明家属王芳",
                "id_card_no": "510521197805123456",
                "contact_number": "13812345678",
                "currentaddress": "四川省泸州市泸县玉蟾街道12号",
                "record_content": "患者张伟明，身份证510521197805123456，电话13812345678，住址四川省泸州市泸县玉蟾街道12号。",
            }
        ],
        "inpat_registration": [
            {
                "institute_id": src.institute_id,
                "patient_id": src.patient_id,
                "visit_id": src.visit_id,
                "name": "张伟明",
                "mr_no": "ZY20268888",
                "dept_name": "普外科",
                "sex": "男",
                "age": "48岁",
            }
        ],
        "admission_record": [
            {
                "institute_id": src.institute_id,
                "patient_id": src.patient_id,
                "visit_id": src.visit_id,
                "document_id": "DOC-ADM-0001",
                "document_title": "入院记录",
                "document_status": "已提交",
                "record_datetime": "2026-07-01T08:00:00",
                "submit_datetime": "2026-07-01T08:30:00",
                "update_time": "2026-07-01T08:30:00",
                "submitter": "李医生",
                "name": "张伟明",
                "mr_no": "ZY20268888",
                "dept_name": "普外科",
                "record_content": "患者张伟明（住院号ZY20268888），因腹痛入院。联系电话13812345678。",
                "v2_schema": json.dumps(
                    {
                        "patientId": src.patient_id,
                        "visitId": src.visit_id,
                        "documentId": "DOC-ADM-0001",
                        "linkedOrderIds": ["ORD-00000001"],
                        "DOC-ADM-0001": {"note": "张伟明主诉腹痛"},
                        "1": "keep-short-key",
                    },
                    ensure_ascii=False,
                ),
                "extra_json": {
                    "institute_id": src.institute_id,
                    "order_ids": ["ORD-00000001"],
                    "ORD-00000001": {"patient_desc": "张伟明"},
                },
            }
        ],
        "consultation_record": [
            {
                "institute_id": src.institute_id,
                "patient_id": src.patient_id,
                "visit_id": src.visit_id,
                "document_id": "DOC-CONS-0001",
                "document_title": "普通会诊记录",
                "document_status": "已提交",
                "record_time": "2026-07-02T10:00:00+08:00",
                "submit_datetime": "2026-07-02T10:05:00",
                "update_time": "2026-07-02T10:05:00",
                "submitter": "赵医生",
                "record_content": "建议抗感染治疗。",
            }
        ],
        "daily_course_record": [
            {
                "institute_id": src.institute_id,
                "patient_id": src.patient_id,
                "visit_id": src.visit_id,
                "document_id": "DOC-DAILY-0001",
                "document_title": "日常病程记录",
                "document_status": "已提交",
                "record_time": "2026-07-02 09:00:00",
                "record_datetime": "2026-07-02T09:00:00",
                "submitter": "李医生",
                "record_content": "今日一般情况可。",
                "seq_no": 1,
            }
        ],
        "inpat_nondrug_order": [
            {
                "institute_id": src.institute_id,
                "patient_id": src.patient_id,
                "visit_id": src.visit_id,
                "order_id": "ORD-00000001",
                "group_id": "GRP-00000001",
                "document_title": "腹部CT平扫",
                "order_datetime": "2026-07-01T09:00:00",
                "record_content": "腹部CT平扫",
                "required_flag": True,
            }
        ],
    }


# ---------------------------------------------------------------------------
# 1. Identity mapping, JSON/v2_schema remapping, and consistent PII masking
# ---------------------------------------------------------------------------


def test_clone_and_remap_rows_remaps_ids_json_v2_schema_and_masks_pii():
    src = CaseIdentity(institute_id="HOSP_01", patient_id="PAT_SRC_1", visit_id="VIS_SRC_1")
    tgt = CaseIdentity(
        institute_id=CUSTOMER_TEST_INSTITUTE_ID,
        patient_id="CUSTOMER_PATIENT_20261201A1B2",
        visit_id="CUSTOMER_TEST_20261201A1B2",
    )
    catalog = _sample_catalog()
    source_rows = _sample_source_rows(src)
    clone_uuid = uuid.UUID("11111111-2222-3333-4444-555555555555")

    id_map = build_clone_identity_map(
        clone_uuid=clone_uuid,
        source_identity=src,
        target_identity=tgt,
        source_rows=source_rows,
        catalog=catalog,
    )
    # 20 business IDs are tracked, numeric PK seq_no is NOT coerced into id_fields
    assert BUSINESS_IDS.issubset(set(id_map["id_fields"]))
    assert "seq_no" not in id_map["id_fields"]
    assert "DOC-ADM-0001" in id_map["entities"]
    assert "ORD-00000001" in id_map["entities"]

    cloned = clone_and_remap_rows(
        source_rows,
        source_identity=src,
        mapping=id_map,
        catalog=catalog,
        desensitize=True,
    )

    adm = cloned["admission_record"][0]
    order = cloned["inpat_nondrug_order"][0]
    pat = cloned["patient_information"][0]
    daily = cloned["daily_course_record"][0]

    # Coordinates remapped to CUSTOMER_TEST
    assert adm["institute_id"] == CUSTOMER_TEST_INSTITUTE_ID
    assert adm["patient_id"] == tgt.patient_id
    assert adm["visit_id"] == tgt.visit_id
    # Cross-table business IDs remapped identically across table columns, jsonb, and v2_schema
    assert adm["document_id"] == id_map["entities"]["DOC-ADM-0001"]
    assert order["order_id"] == id_map["entities"]["ORD-00000001"]
    assert daily["seq_no"] == 1  # numeric PK preserved as int

    v2 = json.loads(adm["v2_schema"])
    assert v2["patientId"] == tgt.patient_id
    assert v2["visitId"] == tgt.visit_id
    assert v2["documentId"] == adm["document_id"]
    assert v2["linkedOrderIds"] == [order["order_id"]]
    assert adm["document_id"] in v2
    assert v2["1"] == "keep-short-key"
    assert "张伟明" not in v2[adm["document_id"]]["note"]

    extra = adm["extra_json"]
    assert extra["institute_id"] == CUSTOMER_TEST_INSTITUTE_ID
    assert extra["order_ids"] == [order["order_id"]]
    assert order["order_id"] in extra
    assert "张伟明" not in extra[order["order_id"]]["patient_desc"]

    # Consistent PII desensitization + varchar length respect
    assert pat["name"] == "脱敏患者"
    assert pat["contact_name"] == "脱敏患者家属"
    assert len(pat["contact_name"]) <= 12  # truncated to column length
    assert pat["id_card_no"] == "******************"
    assert pat["contact_number"] == "***********"
    assert pat["currentaddress"] == "[脱敏住址]"
    for secret in ("张伟明", "ZY20268888", "510521197805123456", "13812345678", "四川省泸州市泸县玉蟾街道12号"):
        assert secret not in pat["record_content"]
        assert secret not in adm["record_content"]
    # Free-text uses LX0609 canonical redaction placeholders orthogonal to direct PII columns
    assert "[患者姓名已脱敏]" in adm["record_content"]
    assert "脱敏患者" not in adm["record_content"]
    assert tgt.visit_id not in adm["record_content"]

    # Verify LX0609 outbound LLM privacy guard passes cleanly with zero self-collision
    from app.services.luxian_0609.llm_prompt_privacy import (
        assert_no_known_identity_in_model_request,
        redact_luxian_0609_patient_privacy,
    )

    identities = (
        pat["name"],
        pat["contact_name"],
        tgt.visit_id,
        tgt.patient_id,
        pat["id_card_no"],
        pat["contact_number"],
        pat["currentaddress"],
    )
    prompt = f"{adm['record_content']}\n患者高热，因咳嗽加重入院。"
    redacted_prompt = redact_luxian_0609_patient_privacy(prompt, identity_values=identities)
    assert_no_known_identity_in_model_request(
        {"messages": [{"role": "user", "content": redacted_prompt}]},
        identities,
    )

    validate_column_lengths(cloned, catalog)


def test_clone_and_remap_rows_rejects_foreign_coordinate_in_source():
    src = CaseIdentity(institute_id="HOSP_01", patient_id="PAT_1", visit_id="VIS_1")
    tgt = CaseIdentity(institute_id=CUSTOMER_TEST_INSTITUTE_ID, patient_id="CP1", visit_id="CV1")
    catalog = _sample_catalog()
    rows = _sample_source_rows(src)
    rows["admission_record"][0]["patient_id"] = "OTHER_PATIENT"
    id_map = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=src,
        target_identity=tgt,
        source_rows=rows,
        catalog=catalog,
    )
    with pytest.raises(ValueError, match="Coordinate mismatch"):
        clone_and_remap_rows(rows, source_identity=src, mapping=id_map, catalog=catalog)


# ---------------------------------------------------------------------------
# 2. Surgical apply_diff_ops: delete / update / insert & strict errors
# ---------------------------------------------------------------------------


def test_apply_diff_ops_delete_update_insert_and_time_column_mapping():
    src = CaseIdentity(institute_id="HOSP_01", patient_id="PAT_1", visit_id="VIS_1")
    tgt = CaseIdentity(institute_id=CUSTOMER_TEST_INSTITUTE_ID, patient_id="CP1", visit_id="CUSTOMER_TEST_9999")
    catalog = _sample_catalog()
    source_rows = _sample_source_rows(src)
    id_map = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=src,
        target_identity=tgt,
        source_rows=source_rows,
        catalog=catalog,
    )
    cloned = clone_and_remap_rows(
        source_rows,
        source_identity=src,
        mapping=id_map,
        catalog=catalog,
        desensitize=True,
    )

    diff_ops = [
        # Update admission_record: maps record_time -> record_datetime (timestamp without tz)
        {
            "op": "update",
            "table": "admission_record",
            "source_document_id": "DOC-ADM-0001",
            "document_title": "入院记录",
            "patch": {
                "record_content": "修改后的入院记录正文",
                "record_time": "2026-07-02T14:30:00+08:00",
            },
        },
        # Update consultation_record: maps record_time -> record_time (timestamptz)
        {
            "op": "update",
            "table": "consultation_record",
            "source_document_id": "DOC-CONS-0001",
            "patch": {
                "document_title": "急会诊记录",
                "record_time": "2026-07-02 18:15:00",
            },
        },
        # Update daily_course_record: has BOTH text record_time and timestamp record_datetime
        {
            "op": "update",
            "table": "daily_course_record",
            "source_document_id": "DOC-DAILY-0001",
            "patch": {
                "record_time": "2026-07-03T09:45:00+08:00",
            },
        },
        # Delete inpat_nondrug_order via order_id (no document_id column)
        {
            "op": "delete",
            "table": "inpat_nondrug_order",
            "source_document_id": "ORD-00000001",
            "document_title": "腹部CT平扫",
        },
        # Insert into blood_application (auto-populates coordinates, application_id, text record_time)
        {
            "op": "insert",
            "table": "blood_application",
            "row": {
                "document_title": "临床用血申请单",
                "record_content": "申请红细胞悬液2U",
                "record_time": "2026-07-03T11:00:00+08:00",
            },
        },
        # Insert into inpat_nondrug_order (auto-populates order_id + NOT NULL boolean required_flag)
        {
            "op": "insert",
            "table": "inpat_nondrug_order",
            "row": {
                "document_title": "新增临时医嘱",
                "record_content": "心电监护",
                "record_time": "2026-07-03T12:00:00+08:00",
            },
        },
    ]

    receipt = apply_diff_ops(cloned, catalog=catalog, mapping=id_map, diff_ops=diff_ops)
    assert len(receipt) == 6

    # Check admission_record update
    adm = cloned["admission_record"][0]
    assert adm["record_content"] == "修改后的入院记录正文"
    assert adm["record_datetime"] == "2026-07-02T14:30:00"
    assert receipt[0]["op"] == "update"
    assert receipt[0]["patched_fields"] == ["record_content", "record_datetime"]

    # Check consultation_record update (timestamptz)
    cons = cloned["consultation_record"][0]
    assert cons["document_title"] == "急会诊记录"
    assert cons["record_time"] == "2026-07-02T18:15:00+08:00"
    assert receipt[1]["document_title"] == "急会诊记录"

    # Check daily_course_record dual time column sync
    daily = cloned["daily_course_record"][0]
    assert daily["record_time"] == "2026-07-03 09:45:00"
    assert daily["record_datetime"] == "2026-07-03T09:45:00"

    # Check delete + insert on inpat_nondrug_order
    assert receipt[3]["op"] == "delete"
    assert receipt[3]["affected_rows"] == 1
    assert len(cloned["inpat_nondrug_order"]) == 1
    new_order = cloned["inpat_nondrug_order"][0]
    assert new_order["institute_id"] == CUSTOMER_TEST_INSTITUTE_ID
    assert new_order["order_id"]
    assert new_order["order_datetime"] == "2026-07-03T12:00:00"
    assert new_order["required_flag"] is False

    # Check insert on blood_application
    assert len(cloned["blood_application"]) == 1
    blood_app = cloned["blood_application"][0]
    assert blood_app["application_id"]
    assert blood_app["record_time"] == "2026-07-03 11:00:00"
    assert receipt[4]["op"] == "insert"
    assert receipt[4]["document_title"] == "临床用血申请单"

    validate_column_lengths(cloned, catalog)


@pytest.mark.parametrize(
    "bad_op, expected_match",
    [
        ({"op": "delete", "table": "unknown_table", "source_document_id": "DOC-ADM-0001"}, "unknown CDM table"),
        ({"op": "truncate", "table": "admission_record", "source_document_id": "DOC-ADM-0001"}, "unsupported op"),
        (
            {
                "op": "update",
                "table": "admission_record",
                "source_document_id": "DOC-ADM-0001",
                "patch": {"institute_id": "HACKED"},
            },
            "patching coordinate 'institute_id' is forbidden",
        ),
        (
            {
                "op": "update",
                "table": "admission_record",
                "source_document_id": "DOC-ADM-0001",
                "patch": {"patient_id": "HACKED"},
            },
            "patching coordinate 'patient_id' is forbidden",
        ),
        (
            {
                "op": "update",
                "table": "admission_record",
                "source_document_id": "DOC-ADM-0001",
                "patch": {"visit_id": "HACKED"},
            },
            "patching coordinate 'visit_id' is forbidden",
        ),
        (
            {
                "op": "delete",
                "table": "admission_record",
                "source_document_id": "DOES-NOT-EXIST",
            },
            "not found in identity map",
        ),
        (
            {
                "op": "update",
                "table": "admission_record",
                "source_document_id": "DOC-ADM-0001",
                "patch": {"nonexistent_col": "x"},
            },
            "unknown column",
        ),
        (
            {
                "op": "insert",
                "table": "admission_record",
                "row": {"institute_id": "OTHER_HOSP", "document_title": "t", "record_content": "c"},
            },
            "foreign coordinate",
        ),
    ],
)
def test_apply_diff_ops_strict_validation_errors(bad_op, expected_match):
    src = CaseIdentity(institute_id="HOSP_01", patient_id="PAT_1", visit_id="VIS_1")
    tgt = CaseIdentity(institute_id=CUSTOMER_TEST_INSTITUTE_ID, patient_id="CP1", visit_id="CV1")
    catalog = _sample_catalog()
    source_rows = _sample_source_rows(src)
    id_map = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=src,
        target_identity=tgt,
        source_rows=source_rows,
        catalog=catalog,
    )
    cloned = clone_and_remap_rows(source_rows, source_identity=src, mapping=id_map, catalog=catalog)
    with pytest.raises(ValueError, match=expected_match):
        apply_diff_ops(cloned, catalog=catalog, mapping=id_map, diff_ops=[bad_op])


def test_validate_column_lengths_rejects_overflow():
    catalog = _sample_catalog()
    rows = {"patient_information": [{"name": "超长姓名" * 10}]}
    with pytest.raises(ValueError, match="Column length exceeded"):
        validate_column_lengths(rows, catalog)


# ---------------------------------------------------------------------------
# 3. Source schema & engine resolution + cleanup safety
# ---------------------------------------------------------------------------


def test_resolve_source_schema_and_engine_routing(monkeypatch):
    fake_business = object()
    fake_readonly_cdm = object()
    monkeypatch.setattr(deep_clone, "business_engine", fake_business)
    monkeypatch.setattr(deep_clone, "default_source_schema", lambda: "cdm")
    monkeypatch.setattr(
        deep_clone.bundle_assembly,
        "resolve_source_engine",
        lambda schema: fake_readonly_cdm if schema == "cdm" else fake_business,
    )

    class _FakeConn:
        def __init__(self, row):
            self._row = row

        def execute(self, *_args, **_kwargs):
            return SimpleNamespace(first=lambda: self._row)

    # Regular CDM case -> cdm -> independent read-only CDM engine
    regular_id = CaseIdentity(institute_id="H1", patient_id="P1", visit_id="V1")
    schema = resolve_source_schema(_FakeConn(None), regular_id)
    assert schema == "cdm"
    assert resolve_source_engine(schema) is fake_readonly_cdm

    # PDF material copy -> pdfmat_* -> always business_engine
    pdf_id = CaseIdentity(institute_id="H1", patient_id="pdfp_abc123", visit_id="pdfv_xyz789")
    pdf_schema = resolve_source_schema(_FakeConn(("pdfmat_abcdef012345",)), pdf_id)
    assert pdf_schema == "pdfmat_abcdef012345"
    assert resolve_source_engine(pdf_schema) is fake_business

    # Unregistered PDF copy -> raises ValueError
    with pytest.raises(ValueError, match="PDF material copy not registered"):
        resolve_source_schema(_FakeConn(None), pdf_id)

    # Fixed / configured independent CDM failure MUST abort (never silently fall back to business_engine)
    from app.database.clinical_connection import ClinicalSourceConfigurationError
    from app.services.data_pipeline_settings import PipelineError

    monkeypatch.setattr(
        deep_clone.bundle_assembly,
        "resolve_source_engine",
        lambda _schema: (_ for _ in ()).throw(PipelineError("clinical_source_disabled", 409)),
    )
    with pytest.raises(PipelineError, match="clinical_source_disabled"):
        resolve_source_engine("cdm")

    monkeypatch.setattr(
        deep_clone.bundle_assembly,
        "resolve_source_engine",
        lambda _schema: (_ for _ in ()).throw(ClinicalSourceConfigurationError()),
    )
    with pytest.raises(ClinicalSourceConfigurationError):
        resolve_source_engine("cdm")

    # Even when independent CDM resolution fails, registered PDF material schema still uses business_engine
    assert resolve_source_engine("pdfmat_abcdef012345") is fake_business

    # Explicit independent_cdm selection failure also aborts
    with clinical_connection.selected({"id": "independent_cdm", "binding": "b"}):
        with pytest.raises(ClinicalSourceConfigurationError):
            resolve_source_engine("cdm")


def test_cleanup_cloned_case_refuses_non_customer_test():
    with pytest.raises(ValueError, match="Refusing to clean up non-CUSTOMER_TEST"):
        cleanup_cloned_case(
            identity=CaseIdentity(institute_id="REAL_HOSP", patient_id="P1", visit_id="V1"),
        )


# ---------------------------------------------------------------------------
# 4. EMR endpoints expose exact source_table & source_document_id
# ---------------------------------------------------------------------------


def test_emr_view_and_projection_expose_source_table_and_source_document_id(monkeypatch):
    monkeypatch.setattr(emr_render, "customer_safe_projection_key", lambda: "test-hmac-secret-key")
    raw_doc = {
        "source_table": "consultation_record",
        "document_type": "consultation_record",
        "document_id": "CONS-RAW-88",
        "document_title": "呼吸科会诊记录",
        "content": "会诊意见：继续观察。",
        "record_time": "2026-07-02 10:00:00",
    }
    full_doc = emr_view._normalize_source_document(
        raw_doc=raw_doc, index=0, execution_domain="consult_discussion"
    )
    assert full_doc["source_table"] == "consultation_record"
    assert full_doc["source_document_id"] == "CONS-RAW-88"

    summary_doc = emr_view._normalize_source_document_summary(
        raw_doc=raw_doc, index=0, execution_domain="consult_discussion"
    )
    assert summary_doc["source_table"] == "consultation_record"
    assert summary_doc["source_document_id"] == "CONS-RAW-88"

    render_view = emr_view.build_render_view(full_doc)
    assert render_view["document_meta"]["source_table"] == "consultation_record"
    assert render_view["document_meta"]["source_document_id"] == "CONS-RAW-88"

    # Also verify _project_customer_safe_source_refs backfills missing source_table/source_document_id
    projected = emr_render._project_customer_safe_source_refs(
        {"documents": [{"doc_type": "surgery_record", "document_id": "SURG-1"}]}
    )
    assert projected["documents"][0]["source_table"] == "surgery_record"
    assert projected["documents"][0]["source_document_id"] == "SURG-1"


# ---------------------------------------------------------------------------
# 5. Router Pydantic schema & CustomQCSamplePoolService deep_clone_diff flow
# ---------------------------------------------------------------------------


def test_request_model_allows_empty_documents_for_deep_clone_diff_only():
    basic = qc_sample_pools.TestRecordBasicInfo(
        patient_name="王某某",
        department="普外科",
        admission_time="2026-07-01T08:00:00",
    )
    # deep_clone_diff allows empty documents (0-diff or diff_ops driven)
    req = qc_sample_pools.TestRecordCreateRequest(
        case_title="整表深拷贝副本",
        basic_info=basic,
        documents=[],
        clone_mode="deep_clone_diff",
        diff_ops=[
            qc_sample_pools.TestRecordDiffOp(
                op="delete",
                table="surgery_record",
                source_document_id="SURG-01",
                document_title="手术记录",
            )
        ],
    )
    assert req.clone_mode == "deep_clone_diff"
    assert req.documents == []
    assert len(req.diff_ops or []) == 1

    # legacy_flat / default still requires at least 1 document
    with pytest.raises(ValueError, match="至少需要填写一份病历文书"):
        qc_sample_pools.TestRecordCreateRequest(
            case_title="传统自建",
            basic_info=basic,
            documents=[],
        )


def _make_sqlite_sample_pool_service(monkeypatch):
    sqlite_engine = create_engine("sqlite:///:memory:", future=True)
    metadata = MetaData()
    pool_table = Table(
        "manual_problem_sample_pools",
        metadata,
        Column("id", String(64), primary_key=True),
        Column("name", String(200)),
        Column("source_file", String(200)),
        Column("source_sheet", String(100)),
        Column("scene", String(50)),
        Column("description", Text),
        Column("created_by", String(100)),
        Column("created_at", DateTime),
        Column("updated_at", DateTime),
        Column("total_items", Integer),
        Column("llm_intrinsic_items", Integer),
        Column("programmatic_items", Integer),
        Column("unsupported_items", Integer),
        Column("matched_items", Integer),
        Column("ambiguous_items", Integer),
        Column("unmatched_items", Integer),
        Column("ready_items", Integer),
        Column("latest_job_id", String(100), default=""),
    )
    item_table = Table(
        "manual_problem_sample_pool_items",
        metadata,
        Column("id", String(36), primary_key=True),
        Column("pool_id", String(64)),
        Column("row_no", Integer),
        Column("department", String(100)),
        Column("patient_name", String(100)),
        Column("mr_no", String(100)),
        Column("manual_issue_text", Text),
        Column("normalized_issue_text", Text),
        Column("doctor_name", String(100)),
        Column("qc_date", Date),
        Column("qc_user", String(100)),
        Column("coverage_type", String(50)),
        Column("issue_category", String(100)),
        Column("expected_scene", String(50)),
        Column("candidate_rule_ids_json", Text),
        Column("include_in_batch_1", Boolean),
        Column("exclude_reason", Text),
        Column("matched_institute_id", String(100)),
        Column("matched_patient_id", String(100)),
        Column("matched_visit_id", String(100)),
        Column("match_status", String(50)),
        Column("sync_status", String(50)),
        Column("bundle_status", String(50)),
        Column("latest_job_id", String(100)),
        Column("latest_match_status", String(50)),
        Column("raw_payload_json", Text),
        Column("created_at", DateTime),
        Column("updated_at", DateTime),
    )
    batch_job_table = Table(
        "custom_qc_batch_jobs",
        metadata,
        Column("id", String(64), primary_key=True),
        Column("status", String(50)),
    )
    metadata.create_all(sqlite_engine)
    session_factory = sessionmaker(bind=sqlite_engine, future=True)

    with session_factory() as session:
        now = datetime(2026, 7, 1, 8, 0, 0)
        session.execute(
            pool_table.insert().values(
                id="real-pool-01",
                name="真实样本池",
                source_file="real.xlsx",
                source_sheet="Sheet1",
                scene="running",
                description="",
                created_by="admin",
                created_at=now,
                updated_at=now,
                total_items=1,
                llm_intrinsic_items=1,
                programmatic_items=0,
                unsupported_items=0,
                matched_items=1,
                ambiguous_items=0,
                unmatched_items=0,
                ready_items=1,
            )
        )
        session.execute(
            item_table.insert().values(
                id="real-item-01",
                pool_id="real-pool-01",
                row_no=1,
                department="普外科",
                patient_name="张伟明",
                mr_no="ZY20268888",
                manual_issue_text="测试样本",
                normalized_issue_text="测试样本",
                doctor_name="李医生",
                qc_date=now.date(),
                qc_user="admin",
                coverage_type="llm_intrinsic",
                issue_category="测试",
                expected_scene="running",
                candidate_rule_ids_json="[]",
                include_in_batch_1=True,
                exclude_reason="",
                matched_institute_id="HOSP_01",
                matched_patient_id="PAT_REAL_01",
                matched_visit_id="VIS_REAL_01",
                match_status="matched",
                sync_status="synced",
                bundle_status="ready",
                latest_job_id="",
                latest_match_status="matched",
                raw_payload_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()

    monkeypatch.setattr(pool_service_mod, "engine", sqlite_engine)
    monkeypatch.setattr(pool_service_mod, "_session", lambda: session_factory())

    service = object.__new__(pool_service_mod.CustomQCSamplePoolService)
    service._pool_table = pool_table
    service._item_table = item_table
    service._batch_job_status_table = batch_job_table
    return service, session_factory, item_table


def test_service_deep_clone_diff_requires_verified_real_source(monkeypatch):
    service, _sf, _item_table = _make_sqlite_sample_pool_service(monkeypatch)
    payload = {
        "case_title": "伪造深拷贝",
        "clone_mode": "deep_clone_diff",
        "basic_info": {
            "patient_name": "张三",
            "department": "普外科",
            "admission_time": "2026-07-01T08:00:00",
        },
        "documents": [],
        "source": {
            "type": "customer_source_editable_copy",
            "source_pool_id": "fake-pool",
            "source_item_ids": ["fake-item"],
            "source_visit_id": "FAKE-VIS",
        },
        "diff_ops": [],
    }
    with pytest.raises(ValueError, match="服务端已核验的真实来源样本"):
        service.create_customer_test_record(payload=payload, created_by="tester")


def test_service_deep_clone_diff_end_to_end_metadata_and_source_context(monkeypatch):
    service, _sf, _item_table = _make_sqlite_sample_pool_service(monkeypatch)

    observed_contexts: dict[str, Any] = {}
    outer_selection = {"id": "independent_cdm", "binding": "cdm-read-v1:test", "url": "postgresql://u@h/db"}

    def fake_deep_clone(
        *,
        source_identity,
        target_identity,
        diff_ops,
        desensitize,
        pii_values,
    ):
        # Must NOT have switched into legacy_snapshot yet when reading source!
        observed_contexts["clone_selection"] = clinical_connection.current_selection()
        observed_contexts["source_identity"] = source_identity
        observed_contexts["diff_ops"] = list(diff_ops)
        observed_contexts["desensitize"] = desensitize
        receipt = [
            {
                "op": "delete",
                "table": "surgery_record",
                "affected_rows": 1,
                "source_document_id": "SURG-1",
                "target_document_id": "NEW-SURG-1",
                "document_title": "手术记录",
            }
        ]
        result = CloneResult(
            target_identity=target_identity,
            source_schema="cdm",
            target_schema="cdm",
            tables_copied={"patient_information": 1, "inpat_registration": 1, "mr": 1, "admission_record": 1},
            total_rows_copied=4,
            entity_map_count=12,
            diff_receipt=receipt,
            timings_ms={"total_ms": 42.0},
        )
        return result, {}, {"mr": [{"institute_id": target_identity.institute_id, "patient_id": target_identity.patient_id, "visit_id": target_identity.visit_id}], "admission_record": [{}]}

    refreshed_scenes: list[str] = []
    refreshed_domains: list[bool] = []

    def fake_refresh_scene(*, scene, **kwargs):
        observed_contexts[f"bundle_{scene}_selection"] = clinical_connection.current_selection()
        refreshed_scenes.append(scene)

    def fake_refresh_domain(**kwargs):
        observed_contexts["bundle_domain_selection"] = clinical_connection.current_selection()
        refreshed_domains.append(True)

    monkeypatch.setattr(pool_service_mod, "deep_clone_case_with_diff", fake_deep_clone)
    monkeypatch.setattr(pool_service_mod, "ingest_sync_rows", lambda **kwargs: None)
    monkeypatch.setattr(pool_service_mod, "refresh_scene_bundles_for_rows", fake_refresh_scene)
    monkeypatch.setattr(pool_service_mod, "refresh_domain_bundles_for_rows", fake_refresh_domain)
    monkeypatch.setattr(service, "_wait_running_bundle_ready", lambda **kwargs: "ready")

    payload = {
        "case_title": "张伟明手术缺失验证副本",
        "clone_mode": "deep_clone_diff",
        "evaluation_as_of_date": "2026-07-10",
        "basic_info": {
            "patient_name": "张伟明",
            "mr_no": "ZY20268888",
            "department": "普外科",
            "admission_time": "2026-07-01T08:00:00",
        },
        "documents": [],
        "selected_rule_ids": ["LX0609-05-01-01"],
        "source": {
            "type": "customer_source_editable_copy",
            "source_pool_id": "real-pool-01",
            "source_pool_name": "真实样本池",
            "source_item_ids": ["real-item-01"],
            "source_visit_id": "VIS_REAL_01",
            "source_mr_no": "ZY20268888",
            "source_patient_name": "张伟明",
            "source_department": "普外科",
        },
        "diff_ops": [
            {
                "op": "delete",
                "table": "surgery_record",
                "source_document_id": "SURG-1",
                "document_title": "手术记录",
            }
        ],
    }

    with clinical_connection.selected(outer_selection):
        res = service.create_customer_test_record(payload=payload, created_by="tester")
        # Outer clinical_connection selection restored cleanly
        assert clinical_connection.current_selection() == outer_selection

    # Deep clone ran under outer independent_cdm context; bundle rebuild ran under legacy_snapshot
    assert observed_contexts["clone_selection"] == outer_selection
    assert observed_contexts["source_identity"] == CaseIdentity("HOSP_01", "PAT_REAL_01", "VIS_REAL_01")
    assert observed_contexts["bundle_running_selection"] == legacy_snapshot()
    assert observed_contexts["bundle_final_selection"] == legacy_snapshot()
    assert observed_contexts["bundle_domain_selection"] == legacy_snapshot()
    assert refreshed_scenes == ["running", "final"]
    assert refreshed_domains == [True]

    # Response fields
    assert res["clone_mode"] == "deep_clone_diff"
    assert res["tables_copied_count"] == 4
    assert res["rows_copied_count"] == 4
    assert len(res["diff_receipt"]) == 1
    assert res["diff_receipt"][0]["op"] == "delete"
    assert res["bundle_status"] == "ready"
    assert res["bundle_error"] == ""

    # Persisted raw_payload metadata & PII masking
    raw_payload = res["item"]["raw_payload"]
    assert raw_payload["clone_mode"] == "deep_clone_diff"
    assert raw_payload["tables_copied_count"] == 4
    assert raw_payload["rows_copied_count"] == 4
    assert raw_payload["diff_receipt"] == res["diff_receipt"]
    assert raw_payload["evaluation_as_of_date"] == "2026-07-10"
    assert raw_payload["source_record"]["server_verified"] is True
    assert raw_payload["source_record"]["source_visit_id"] == "VIS_REAL_01"
    assert "张伟明" not in raw_payload["case_title"]
    assert "张伟明" not in res["item"]["patient_name"]
    assert "ZY20268888" not in res["item"]["mr_no"]


@pytest.mark.asyncio
async def test_router_create_test_record_forwards_clone_mode_and_diff_ops(monkeypatch):
    captured: dict[str, Any] = {}

    class _Stub:
        def create_customer_test_record(self, *, payload: dict, created_by: str):
            captured["payload"] = payload
            captured["created_by"] = created_by
            return {
                "visit_id": "CUSTOMER_TEST_DEEP_01",
                "mr_no": "CUSTOMER_TEST_DEEP_01",
                "patient_id": "CUSTOMER_PATIENT_DEEP_01",
                "inserted_tables": {"admission_record": 1, "mr": 1},
                "bundle_status": "ready",
                "bundle_error": "",
                "clone_mode": "deep_clone_diff",
                "tables_copied_count": 2,
                "rows_copied_count": 2,
                "diff_receipt": [{"op": "delete", "table": "surgery_record", "affected_rows": 1}],
            }

    monkeypatch.setattr(qc_sample_pools, "_service", lambda: _Stub())
    req_payload = qc_sample_pools.TestRecordCreateRequest(
        case_title="路由转发测试",
        basic_info=qc_sample_pools.TestRecordBasicInfo(
            patient_name="王某某",
            department="普外科",
            admission_time="2026-07-01T08:00:00",
        ),
        documents=[],
        clone_mode="deep_clone_diff",
        diff_ops=[
            qc_sample_pools.TestRecordDiffOp(
                op="delete",
                table="surgery_record",
                source_document_id="SURG-99",
                document_title="手术记录",
            )
        ],
        source=qc_sample_pools.TestRecordSourceMeta(
            source_pool_id="real-pool-01",
            source_item_ids=["real-item-01"],
            source_visit_id="VIS_REAL_01",
        ),
    )
    resp = await qc_sample_pools.create_test_record(
        request=SimpleNamespace(state=SimpleNamespace(trace_id="trace-deep-clone")),
        payload=req_payload,
        current_user={"id": "tester", "roles": ["super_admin"]},
    )
    assert resp["success"] is True
    assert resp["data"]["clone_mode"] == "deep_clone_diff"
    assert resp["data"]["tables_copied_count"] == 2
    assert resp["data"]["rows_copied_count"] == 2
    assert captured["payload"]["clone_mode"] == "deep_clone_diff"
    assert captured["payload"]["diff_ops"][0]["source_document_id"] == "SURG-99"


def test_service_deep_clone_diff_rolls_back_cloned_rows_on_item_persist_failure(monkeypatch):
    service, _sf, _item_table = _make_sqlite_sample_pool_service(monkeypatch)
    cleaned: list[CaseIdentity] = []

    def fake_deep_clone(*, source_identity, target_identity, diff_ops, desensitize, pii_values):
        return (
            CloneResult(
                target_identity=target_identity,
                source_schema="cdm",
                target_schema="cdm",
                tables_copied={"admission_record": 1},
                total_rows_copied=1,
                entity_map_count=1,
                diff_receipt=[],
                timings_ms={},
            ),
            {"admission_record": {"columns": {"institute_id": {}, "patient_id": {}, "visit_id": {}}}},
            {"admission_record": [{}]},
        )

    monkeypatch.setattr(pool_service_mod, "deep_clone_case_with_diff", fake_deep_clone)
    monkeypatch.setattr(
        pool_service_mod,
        "cleanup_cloned_case",
        lambda *, identity, target_schema=None, catalog=None, target_engine=None: cleaned.append(identity) or {},
    )
    # Break _update_pool_counters to force transaction rollback
    monkeypatch.setattr(
        service,
        "_update_pool_counters",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("simulated persist error")),
    )

    payload = {
        "case_title": "事务回滚测试",
        "clone_mode": "deep_clone_diff",
        "basic_info": {
            "patient_name": "张伟明",
            "department": "普外科",
            "admission_time": "2026-07-01T08:00:00",
        },
        "documents": [],
        "source": {
            "source_pool_id": "real-pool-01",
            "source_item_ids": ["real-item-01"],
            "source_visit_id": "VIS_REAL_01",
        },
        "diff_ops": [],
    }
    with pytest.raises(pool_service_mod.CustomerTestStorageError, match="customer_material_transaction_failed"):
        service.create_customer_test_record(payload=payload, created_by="tester")
    assert len(cleaned) == 1
    assert cleaned[0].institute_id == CUSTOMER_TEST_INSTITUTE_ID


@pytest.mark.asyncio
async def test_router_deep_clone_diff_blocks_cross_institute_and_allows_same_or_global(monkeypatch):
    service, session_factory, item_table = _make_sqlite_sample_pool_service(monkeypatch)
    # Seed a second real sample belonging to HOSP_B (existing real-item-01 belongs to HOSP_01)
    now = datetime(2026, 7, 1, 8, 0, 0)
    with session_factory() as session:
        session.execute(
            item_table.insert().values(
                id="real-item-hosp-b",
                pool_id="real-pool-01",
                row_no=2,
                department="心内科",
                patient_name="李四",
                mr_no="ZY20269999",
                manual_issue_text="他院样本",
                normalized_issue_text="他院样本",
                doctor_name="陈医生",
                qc_date=now.date(),
                qc_user="admin",
                coverage_type="llm_intrinsic",
                issue_category="测试",
                expected_scene="running",
                candidate_rule_ids_json="[]",
                include_in_batch_1=True,
                exclude_reason="",
                matched_institute_id="HOSP_B",
                matched_patient_id="PAT_B_01",
                matched_visit_id="VIS_B_01",
                match_status="matched",
                sync_status="synced",
                bundle_status="ready",
                latest_job_id="",
                latest_match_status="matched",
                raw_payload_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()

    clone_calls: list[CaseIdentity] = []

    def fake_deep_clone(*, source_identity, target_identity, diff_ops, desensitize, pii_values):
        clone_calls.append(source_identity)
        return (
            CloneResult(
                target_identity=target_identity,
                source_schema="cdm",
                target_schema="cdm",
                tables_copied={"admission_record": 1},
                total_rows_copied=1,
                entity_map_count=1,
                diff_receipt=[],
                timings_ms={},
            ),
            {},
            {"admission_record": [{}]},
        )

    monkeypatch.setattr(qc_sample_pools, "_service", lambda: service)
    monkeypatch.setattr(pool_service_mod, "deep_clone_case_with_diff", fake_deep_clone)
    monkeypatch.setattr(pool_service_mod, "ingest_sync_rows", lambda **kwargs: None)
    monkeypatch.setattr(pool_service_mod, "refresh_scene_bundles_for_rows", lambda **kwargs: None)
    monkeypatch.setattr(pool_service_mod, "refresh_domain_bundles_for_rows", lambda **kwargs: None)
    monkeypatch.setattr(service, "_wait_running_bundle_ready", lambda **kwargs: "ready")

    def _build_req(source: qc_sample_pools.TestRecordSourceMeta):
        return qc_sample_pools.TestRecordCreateRequest(
            case_title="机构隔离测试",
            basic_info=qc_sample_pools.TestRecordBasicInfo(
                patient_name="测试患者",
                department="普外科",
                admission_time="2026-07-01T08:00:00",
            ),
            documents=[],
            clone_mode="deep_clone_diff",
            diff_ops=[],
            source=source,
        )

    scoped_hosp_a_user = {"id": "scoped-a", "roles": ["qc_manager"], "institute_id": "HOSP_01"}
    global_admin_user = {"id": "global-admin", "roles": ["super_admin"]}
    req_ctx = SimpleNamespace(state=SimpleNamespace(trace_id="trace-inst-isolation"))

    # 1. Scoped HOSP_01 user attempting HOSP_B via source_visit_id -> HTTP 403, deep_clone NOT called
    with pytest.raises(HTTPException) as exc_visit:
        await qc_sample_pools.create_test_record(
            request=req_ctx,
            payload=_build_req(qc_sample_pools.TestRecordSourceMeta(source_visit_id="VIS_B_01")),
            current_user=scoped_hosp_a_user,
        )
    assert exc_visit.value.status_code == 403
    assert clone_calls == []

    # 2. Scoped HOSP_01 user attempting HOSP_B via source_item_ids -> HTTP 403, deep_clone NOT called
    with pytest.raises(HTTPException) as exc_item:
        await qc_sample_pools.create_test_record(
            request=req_ctx,
            payload=_build_req(
                qc_sample_pools.TestRecordSourceMeta(
                    source_pool_id="real-pool-01",
                    source_item_ids=["real-item-hosp-b"],
                )
            ),
            current_user=scoped_hosp_a_user,
        )
    assert exc_item.value.status_code == 403
    assert clone_calls == []

    # 3. Scoped HOSP_01 user cloning same-institute HOSP_01 sample -> succeeds
    ok_same = await qc_sample_pools.create_test_record(
        request=req_ctx,
        payload=_build_req(
            qc_sample_pools.TestRecordSourceMeta(
                source_pool_id="real-pool-01",
                source_item_ids=["real-item-01"],
                source_visit_id="VIS_REAL_01",
            )
        ),
        current_user=scoped_hosp_a_user,
    )
    assert ok_same["success"] is True
    assert ok_same["data"]["clone_mode"] == "deep_clone_diff"
    assert clone_calls[-1].institute_id == "HOSP_01"

    # 4. Global admin cloning HOSP_B sample -> succeeds
    ok_global = await qc_sample_pools.create_test_record(
        request=req_ctx,
        payload=_build_req(
            qc_sample_pools.TestRecordSourceMeta(
                source_pool_id="real-pool-01",
                source_item_ids=["real-item-hosp-b"],
                source_visit_id="VIS_B_01",
            )
        ),
        current_user=global_admin_user,
    )
    assert ok_global["success"] is True
    assert clone_calls[-1].institute_id == "HOSP_B"


@pytest.mark.asyncio
async def test_customer_test_pool_scoped_access_filters_by_owner_institute(monkeypatch):
    """单机构账号可访问 CUSTOMER_TEST 共享沙箱池，但仅可见并仅能操作本机构归属的副本。"""
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.routers import qc_sample_pools
    from app.services.medical_records import detail_service

    pool = {"id": qc_sample_pools.CUSTOMER_TEST_POOL_ID, "name": "客户自建测试病历", "created_by": "system"}
    own_copy = {
        "matched_institute_id": "CUSTOMER_TEST",
        "matched_patient_id": "CUSTOMER_PATIENT_A",
        "matched_visit_id": "CUSTOMER_VISIT_A",
        "sample_items": [
            {
                "id": "ct-a",
                "qc_user": "user-a",
                "raw_payload": {
                    "owner_institute_id": "HOSP_01",
                    "source_record": {"source_institute_id": "HOSP_01"},
                },
            }
        ],
    }
    other_copy = {
        "matched_institute_id": "CUSTOMER_TEST",
        "matched_patient_id": "CUSTOMER_PATIENT_B",
        "matched_visit_id": "CUSTOMER_VISIT_B",
        "sample_items": [
            {
                "id": "ct-b",
                "qc_user": "user-b",
                "raw_payload": {
                    "owner_institute_id": "HOSP_02",
                    "source_record": {"source_institute_id": "HOSP_02"},
                },
            }
        ],
    }

    class _FakeService:
        def get_pool(self, *, pool_id: str):
            return pool if pool_id == qc_sample_pools.CUSTOMER_TEST_POOL_ID else None

        def list_pool_items(self, *, pool_id: str, **kwargs):
            return SimpleNamespace(items=[own_copy, other_copy], total=2, page=1, page_size=20)

        def list_pool_records(self, *, pool_id: str, **kwargs):
            return SimpleNamespace(items=[own_copy, other_copy], total=2, page=1, page_size=20)

    monkeypatch.setattr(qc_sample_pools, "_service", lambda: _FakeService())
    monkeypatch.setattr(qc_sample_pools, "resolve_non_global_institute_scope", lambda user: "HOSP_01")

    req_ctx = SimpleNamespace(state=SimpleNamespace(trace_id="trace-ct-scope"))
    resp = await qc_sample_pools.list_sample_pool_records(
        request=req_ctx,
        pool_id=qc_sample_pools.CUSTOMER_TEST_POOL_ID,
        include_in_batch_1=True,
        page=1,
        page_size=20,
        current_user={"id": "user-a", "role": "admin", "institute_id": "HOSP_01"},
    )
    assert resp["success"] is True
    returned_visits = [r["matched_visit_id"] for r in resp["data"]["items"]]
    assert returned_visits == ["CUSTOMER_VISIT_A"]
    assert resp["data"]["total"] == 1

    # Direct enforce_institute_access check on CUSTOMER_TEST visit_id
    monkeypatch.setattr(
        detail_service,
        "resolve_customer_test_owner_institute",
        lambda **kw: "HOSP_01" if kw.get("visit_id") == "CUSTOMER_VISIT_A" else "HOSP_02",
    )
    detail_service.enforce_institute_access("HOSP_01", "CUSTOMER_TEST", visit_id="CUSTOMER_VISIT_A")
    with pytest.raises(HTTPException) as exc:
        detail_service.enforce_institute_access("HOSP_01", "CUSTOMER_TEST", visit_id="CUSTOMER_VISIT_B")
    assert exc.value.status_code == 403


def test_clone_and_remap_rows_desensitizes_contact_address_household_work_unit_in_columns_and_text():
    """官方 CDM 联系地址、户籍地址、工作单位与单位电话须在结构化字段与正文/JSON 中全部一致脱敏。"""
    catalog = _sample_catalog()
    pi_cols = catalog["patient_information"]["columns"]
    pi_cols["contact_address"] = {"type": "character varying", "nullable": True, "length": 100, "generated": False, "default": None}
    pi_cols["household_address"] = {"type": "text", "nullable": True, "length": None, "generated": False, "default": None}
    pi_cols["work_unit"] = {"type": "character varying", "nullable": True, "length": 100, "generated": False, "default": None}
    pi_cols["work_unit_phone"] = {"type": "character varying", "nullable": True, "length": 50, "generated": False, "default": None}
    pi_cols["nativeplace"] = {"type": "text", "nullable": True, "length": None, "generated": False, "default": None}
    pi_cols["currentaddress_zip"] = {"type": "character varying", "nullable": True, "length": 20, "generated": False, "default": None}

    fake_contact_addr = "测试省安康市幸福路88号3栋2单元"
    fake_household_addr = "测试省安康市和平镇东风村5组"
    fake_work_unit = "安康市宏远机械制造有限公司"
    fake_work_phone = "0830-8877665"

    source_identity = CaseIdentity(institute_id="H1", patient_id="P-ADDR", visit_id="V-ADDR")
    target_identity = CaseIdentity(
        institute_id=CUSTOMER_TEST_INSTITUTE_ID,
        patient_id="CUSTOMER_PATIENT_ADDR",
        visit_id="CUSTOMER_TEST_ADDR",
    )
    source_rows = {
        "patient_information": [
            {
                "institute_id": "H1",
                "patient_id": "P-ADDR",
                "name": "赵测试",
                "contact_name": "赵家属",
                "id_card_no": "510521198001011234",
                "contact_number": "13800138000",
                "currentaddress": "测试省安康市城南街道12号",
                "contact_address": fake_contact_addr,
                "household_address": fake_household_addr,
                "work_unit": fake_work_unit,
                "work_unit_phone": fake_work_phone,
                "nativeplace": "四川",
                "currentaddress_zip": "646100",
                "record_content": f"联系地址：{fake_contact_addr}；工作单位：{fake_work_unit}",
            }
        ],
        "admission_record": [
            {
                "institute_id": "H1",
                "patient_id": "P-ADDR",
                "visit_id": "V-ADDR",
                "document_id": "DOC-ADDR-1",
                "document_title": "入院记录",
                "document_status": "已提交",
                "name": "赵测试",
                "mr_no": "MR-ADDR-01",
                "record_content": (
                    f"患者赵测试系{fake_work_unit}员工，居住于{fake_contact_addr}，"
                    f"户籍地{fake_household_addr}，单位电话{fake_work_phone}。"
                    "曾于四川省人民医院就诊。"
                ),
                "v2_schema": json.dumps(
                    {"contact_note": f"家属住址{fake_contact_addr}", "document_id": "DOC-ADDR-1"},
                    ensure_ascii=False,
                ),
                "extra_json": {"note": f"寄送地址：{fake_contact_addr}"},
            }
        ],
    }

    mapping = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=source_identity,
        target_identity=target_identity,
        source_rows=source_rows,
        catalog=catalog,
    )
    cloned = clone_and_remap_rows(
        source_rows,
        source_identity=source_identity,
        mapping=mapping,
        catalog=catalog,
        desensitize=True,
    )

    pi_row = cloned["patient_information"][0]
    assert pi_row["contact_address"] == "[脱敏住址]"
    assert pi_row["household_address"] == "[脱敏住址]"
    assert pi_row["work_unit"] == "[脱敏单位]"
    assert pi_row["work_unit_phone"] == "***********"
    assert pi_row["nativeplace"] == "[脱敏住址]"
    assert pi_row["currentaddress_zip"] == "******"

    adm_row = cloned["admission_record"][0]
    serialized_all = json.dumps(cloned, ensure_ascii=False)
    for raw_pii in (fake_contact_addr, fake_household_addr, fake_work_unit, fake_work_phone, "赵测试"):
        assert raw_pii not in serialized_all
    assert "[地址已脱敏]" in adm_row["record_content"]
    assert "[工作单位已脱敏]" in adm_row["record_content"]
    assert "[电话号码已脱敏]" in adm_row["record_content"]
    # 2 字籍贯“四川”仅脱敏结构化列，不得破坏正文医院名称“四川省人民医院”
    assert "四川省人民医院" in adm_row["record_content"]


@pytest.mark.parametrize("same_engine", [True, False])
def test_deep_clone_source_reads_use_repeatable_read_read_only_snapshot(monkeypatch, same_engine: bool):
    """整表读取必须在显式 REPEATABLE READ READ ONLY 事务快照内执行，且在任何 SELECT 之前声明。"""
    source_statements: list[str] = []
    target_statements: list[str] = []
    source_rollbacks = 0
    target_commits = 0

    class _FakeCursor:
        def __init__(self, log: list[str], role: str):
            self._log = log
            self._role = role
            self._last_sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql_obj, _params=None):
            text_sql = str(sql_obj)
            self._last_sql = text_sql
            self._log.append(text_sql)

        def fetchall(self):
            if "information_schema.columns" in self._last_sql:
                return [
                    ("patient_information", "institute_id", "character varying", "NO", 100, "NEVER", None),
                    ("patient_information", "patient_id", "character varying", "NO", 100, "NEVER", None),
                    ("patient_information", "name", "character varying", "YES", 50, "NEVER", None),
                ]
            if "pg_index" in self._last_sql:
                return [
                    ("patient_information", "institute_id"),
                    ("patient_information", "patient_id"),
                ]
            if "SELECT to_jsonb" in self._last_sql:
                return [({"institute_id": "H1", "patient_id": "P1", "name": "王测试"},)]
            return []

    class _FakeRawConn:
        def __init__(self, log: list[str], role: str):
            self._log = log
            self._role = role

        def cursor(self):
            return _FakeCursor(self._log, self._role)

        def commit(self):
            nonlocal target_commits
            if self._role == "target":
                target_commits += 1

        def rollback(self):
            nonlocal source_rollbacks
            if self._role == "source":
                source_rollbacks += 1

        def close(self):
            return None

    class _FakeConnectCtx:
        def __enter__(self):
            return SimpleNamespace(execute=lambda *_a, **_kw: SimpleNamespace(first=lambda: None))

        def __exit__(self, *_a):
            return False

    class _FakeEngine:
        def __init__(self, role: str):
            self._role = role
            self._calls = 0

        def connect(self):
            return _FakeConnectCtx()

        def raw_connection(self):
            self._calls += 1
            if self._role == "shared":
                # call 1 = target meta, call 2 = repeatable-read source snapshot, call 3 = target write
                if self._calls == 2:
                    return _FakeRawConn(source_statements, "source")
                return _FakeRawConn(target_statements, "target")
            if self._role == "source":
                return _FakeRawConn(source_statements, "source")
            return _FakeRawConn(target_statements, "target")

    if same_engine:
        shared = _FakeEngine("shared")
        src_eng = shared
        biz_eng = shared
    else:
        src_eng = _FakeEngine("source")
        biz_eng = _FakeEngine("target")

    monkeypatch.setattr(deep_clone, "business_engine", biz_eng)
    monkeypatch.setattr(deep_clone, "resolve_source_schema", lambda _conn, _id: "cdm")
    monkeypatch.setattr(deep_clone, "resolve_source_engine", lambda _schema: src_eng)
    monkeypatch.setattr(deep_clone, "local_schema", lambda: "cdm")

    result, _cat, _rows = deep_clone.deep_clone_case_with_diff(
        source_identity=CaseIdentity(institute_id="H1", patient_id="P1", visit_id="V1"),
        desensitize=True,
    )

    assert result.total_rows_copied == 1
    assert source_statements, "expected source read statements"
    assert source_statements[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    assert any("SELECT to_jsonb" in s for s in source_statements[1:])
    assert source_rollbacks >= 1
    assert target_commits == 1


def test_list_pool_items_exact_item_id_lookup_includes_batch_1_and_isolates_duplicate_visit_ids(monkeypatch):
    """按保存的来源样本行 ID 精确查找时，包含首批样本且在同住院号多患者场景下唯一命中原样本行。"""
    sqlite_engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    pool_table = Table(
        "manual_problem_sample_pools",
        metadata,
        Column("id", String(64), primary_key=True),
        Column("name", String(128)),
    )
    item_table = Table(
        "manual_problem_sample_pool_items",
        metadata,
        Column("id", String(64), primary_key=True),
        Column("pool_id", String(64), nullable=False),
        Column("row_no", Integer, default=1),
        Column("department", String(64), default="普外科"),
        Column("patient_name", String(64), default=""),
        Column("mr_no", String(64), default=""),
        Column("manual_issue_text", Text, default=""),
        Column("normalized_issue_text", Text, default=""),
        Column("doctor_name", String(64), default=""),
        Column("qc_date", Date, nullable=True),
        Column("qc_user", String(64), default=""),
        Column("coverage_type", String(32), default="llm_intrinsic"),
        Column("issue_category", String(64), default=""),
        Column("expected_scene", String(32), default="running"),
        Column("candidate_rule_ids_json", Text, default="[]"),
        Column("include_in_batch_1", Boolean, default=True),
        Column("exclude_reason", Text, default=""),
        Column("matched_institute_id", String(64), default=""),
        Column("matched_patient_id", String(64), default=""),
        Column("matched_visit_id", String(64), default=""),
        Column("match_status", String(32), default="matched"),
        Column("sync_status", String(32), default="synced"),
        Column("bundle_status", String(32), default="ready"),
        Column("latest_job_id", String(64), default=""),
        Column("latest_match_status", String(32), default="matched"),
        Column("raw_payload_json", Text, default="{}"),
        Column("created_at", DateTime, nullable=True),
        Column("updated_at", DateTime, nullable=True),
    )
    metadata.create_all(sqlite_engine)
    SessionMaker = sessionmaker(bind=sqlite_engine)
    with SessionMaker() as sess:
        sess.execute(pool_table.insert().values(id="pool-dup", name="同住院号验证池"))
        # 两名不同患者恰好拥有相同住院号 V-DUP-001，且目标行属于首批样本 include_in_batch_1=True
        sess.execute(
            item_table.insert().values(
                id="row-patient-a",
                pool_id="pool-dup",
                row_no=1,
                patient_name="患者甲",
                mr_no="V-DUP-001",
                include_in_batch_1=False,
                matched_institute_id="H1",
                matched_patient_id="PAT-A",
                matched_visit_id="V-DUP-001",
            )
        )
        sess.execute(
            item_table.insert().values(
                id="row-patient-b",
                pool_id="pool-dup",
                row_no=2,
                patient_name="患者乙",
                mr_no="V-DUP-001",
                include_in_batch_1=True,
                matched_institute_id="H1",
                matched_patient_id="PAT-B",
                matched_visit_id="V-DUP-001",
            )
        )
        sess.commit()

    monkeypatch.setattr(pool_service_mod, "_session", SessionMaker)
    svc = object.__new__(pool_service_mod.CustomQCSamplePoolService)
    svc._pool_table = pool_table
    svc._item_table = item_table
    svc._heal_customer_test_bundle_statuses = lambda *, session, rows: rows

    res = svc.list_pool_items(pool_id="pool-dup", item_id="row-patient-b", page=1, page_size=2)
    assert res.total == 1
    assert len(res.items) == 1
    assert res.items[0]["id"] == "row-patient-b"
    assert res.items[0]["matched_patient_id"] == "PAT-B"
    assert res.items[0]["include_in_batch_1"] is True


@pytest.mark.asyncio
async def test_fixed_cdm_overrides_route_legacy_snapshot_and_aborts_on_failure(monkeypatch):
    """生产 HTTP 路由全局绑定 legacy_snapshot() 时，fixed_cdm 模式仍须走独立 CDM 且失败即中止。"""
    from app.database.clinical_connection import ClinicalSourceConfigurationError
    from app.services.data_pipeline_settings import PipelineError

    fake_business = object()
    fake_readonly_cdm = object()
    monkeypatch.setattr(deep_clone, "business_engine", fake_business)
    monkeypatch.setattr(deep_clone, "fixed_cdm", lambda: True)

    seen_selections: list[dict | None] = []

    def fake_bundle_resolve(schema: str):
        sel = clinical_connection.current_selection()
        seen_selections.append(sel)
        if sel is not None and sel.get("id") == "independent_cdm":
            return fake_readonly_cdm
        return fake_business

    monkeypatch.setattr(deep_clone.bundle_assembly, "resolve_source_engine", fake_bundle_resolve)

    # 1) 在 bind_request 绑定的 legacy_snapshot() 上下文中，fixed_cdm 必须切入 ordinary_snapshot() 拿到独立 CDM
    monkeypatch.setattr(
        deep_clone,
        "ordinary_snapshot",
        lambda: {"id": "independent_cdm", "binding": "b-fixed", "url": "postgresql+psycopg2://u@h/d"},
    )
    with clinical_connection.selected(legacy_snapshot()):
        assert resolve_source_schema(SimpleNamespace(), CaseIdentity("H1", "P1", "V1")) == "cdm"
        assert resolve_source_engine("cdm") is fake_readonly_cdm
        assert seen_selections[-1]["id"] == "independent_cdm"
        # 已登记 PDF 材料副本始终走业务库
        assert resolve_source_engine("pdfmat_abcdef012345") is fake_business

    # 2) fixed_cdm 下独立 CDM 解析失败时，即使处于 legacy_snapshot() 路由上下文也必须中止，绝不回退业务库
    monkeypatch.setattr(
        deep_clone,
        "ordinary_snapshot",
        lambda: (_ for _ in ()).throw(PipelineError("clinical_source_disabled", 409)),
    )
    with clinical_connection.selected(legacy_snapshot()):
        with pytest.raises(PipelineError, match="clinical_source_disabled"):
            resolve_source_engine("cdm")
        # PDF 材料副本仍不受影响
        assert resolve_source_engine("pdfmat_abcdef012345") is fake_business

    # 3) 路由层将 PipelineError -> 409、ClinicalSourceConfigurationError -> 503
    class _FailingService:
        def __init__(self, exc):
            self._exc = exc

        def create_customer_test_record(self, **_kwargs):
            raise self._exc

    req_ctx = SimpleNamespace(state=SimpleNamespace(trace_id="trace-cdm-fail"))
    payload = qc_sample_pools.TestRecordCreateRequest(
        case_title="测试副本",
        basic_info=qc_sample_pools.TestRecordBasicInfo(
            patient_name="测试患者", department="普外科", admission_time="2026-06-01 08:00:00"
        ),
        clone_mode="deep_clone_diff",
        source=qc_sample_pools.TestRecordSourceMeta(
            source_pool_id="pool-1",
            source_visit_id="V1",
            source_item_ids=["item-1"],
        ),
        diff_ops=[],
    )
    monkeypatch.setattr(
        qc_sample_pools, "_service", lambda: _FailingService(PipelineError("clinical_source_disabled", 409))
    )
    with pytest.raises(HTTPException) as exc409:
        await qc_sample_pools.create_test_record(
            request=req_ctx,
            payload=payload,
            current_user={"id": "u1", "role": "super_admin"},
        )
    assert exc409.value.status_code == 409

    monkeypatch.setattr(
        qc_sample_pools, "_service", lambda: _FailingService(ClinicalSourceConfigurationError())
    )
    with pytest.raises(HTTPException) as exc503:
        await qc_sample_pools.create_test_record(
            request=req_ctx,
            payload=payload,
            current_user={"id": "u1", "role": "super_admin"},
        )
    assert exc503.value.status_code == 503


def test_insurance_no_registeredaddress_and_diff_ops_json_truncation_desensitization():
    """补充校验医保号、registeredaddress、省市简称不破坏医院名，以及 apply_diff_ops 截断与 JSONB 脱敏。"""
    catalog = _sample_catalog()
    pi_cols = catalog["patient_information"]["columns"]
    pi_cols["insurance_no"] = {"type": "character varying", "nullable": True, "length": 50, "generated": False, "default": None}
    pi_cols["registeredaddress"] = {"type": "text", "nullable": True, "length": None, "generated": False, "default": None}
    pi_cols["currentaddress_postcode"] = {"type": "character varying", "nullable": True, "length": 20, "generated": False, "default": None}

    source_identity = CaseIdentity(institute_id="H1", patient_id="P-INS", visit_id="V-INS")
    target_identity = CaseIdentity(
        institute_id=CUSTOMER_TEST_INSTITUTE_ID,
        patient_id="CUSTOMER_PATIENT_INS",
        visit_id="CUSTOMER_TEST_INS",
    )
    source_rows = {
        "patient_information": [
            {
                "institute_id": "H1",
                "patient_id": "P-INS",
                "name": "李明",
                "insurance_no": "YB510521998877",
                "currentaddress": "四川省泸县",
                "registeredaddress": "四川省泸州市泸县福集镇花园街99号",
                "currentaddress_postcode": "646100",
                "record_content": "医保号YB510521998877，户籍四川省泸州市泸县福集镇花园街99号",
            }
        ],
        "admission_record": [
            {
                "institute_id": "H1",
                "patient_id": "P-INS",
                "visit_id": "V-INS",
                "document_id": "DOC-INS-1",
                "document_title": "入院记录",
                "document_status": "已提交",
                "name": "李明",
                "mr_no": "MR-INS-1",
                "record_content": "曾于四川省泸县人民医院就诊，持医保YB510521998877，家住四川省泸州市泸县福集镇花园街99号。",
                "extra_json": {"note": "原始备注"},
            }
        ],
    }
    mapping = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=source_identity,
        target_identity=target_identity,
        source_rows=source_rows,
        catalog=catalog,
    )
    pii_masked, text_replacements = deep_clone._build_desensitization_plan(
        source_rows=source_rows, mapping=mapping
    )
    cloned = clone_and_remap_rows(
        source_rows,
        source_identity=source_identity,
        mapping=mapping,
        catalog=catalog,
        desensitize=True,
        _desensitization_plan=(pii_masked, text_replacements),
    )

    assert cloned["patient_information"][0]["insurance_no"] == "************"
    assert cloned["patient_information"][0]["registeredaddress"] == "[脱敏住址]"
    assert cloned["patient_information"][0]["currentaddress_postcode"] == "******"
    assert "YB510521998877" not in json.dumps(cloned, ensure_ascii=False)
    assert "福集镇花园街99号" not in json.dumps(cloned, ensure_ascii=False)
    # 仅省市县简称“四川省泸县”不得破坏医院名称“四川省泸县人民医院”
    assert "四川省泸县人民医院" in cloned["admission_record"][0]["record_content"]

    # apply_diff_ops：扩展占位后不超过 varchar(100) 上限，且递归脱敏 JSONB 字典
    long_title_with_name = "李明" * 40  # 80 chars -> expanded to 320 chars without truncation!
    apply_diff_ops(
        cloned,
        catalog=catalog,
        mapping=mapping,
        diff_ops=[
            {
                "op": "update",
                "table": "admission_record",
                "source_document_id": "DOC-INS-1",
                "patch": {
                    "document_title": long_title_with_name,
                    "extra_json": {"nested": "李明住福集镇花园街99号 YB510521998877"},
                },
            }
        ],
        text_replacements=text_replacements,
        desensitize=True,
        pii_masked=pii_masked,
    )
    validate_column_lengths(cloned, catalog)
    assert len(cloned["admission_record"][0]["document_title"]) <= 100
    assert "李明" not in cloned["admission_record"][0]["extra_json"]["nested"]
    assert "YB510521998877" not in cloned["admission_record"][0]["extra_json"]["nested"]


def _catalog_from_real_cdm_models(table_names: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """从真实 SQLAlchemy models/cdm.py 导出表目录，避免手写假列掩盖真实表结构失配。"""
    from app.database.models import cdm as cdm_models

    sa_tables = cdm_models.Base.metadata.tables
    catalog: dict[str, dict[str, Any]] = {}
    for tbl_name in table_names:
        sa_table = sa_tables.get(tbl_name)
        if sa_table is None:
            sa_table = sa_tables.get(f"cdm.{tbl_name}")
        assert sa_table is not None, f"CDM model table not found: {tbl_name}"
        columns: dict[str, dict[str, Any]] = {}
        pk_cols: list[str] = []
        for col in sa_table.columns:
            col_type_str = str(col.type).lower()
            if "timestamp" in col_type_str:
                dtype = "timestamp with time zone" if "timezone" in col_type_str else "timestamp without time zone"
            elif col_type_str.startswith("date"):
                dtype = "date"
            elif "jsonb" in col_type_str:
                dtype = "jsonb"
            elif "json" in col_type_str:
                dtype = "json"
            elif "int" in col_type_str:
                dtype = "integer"
            elif "numeric" in col_type_str or "decimal" in col_type_str or "float" in col_type_str:
                dtype = "numeric"
            elif "bool" in col_type_str:
                dtype = "boolean"
            elif "varchar" in col_type_str or "character varying" in col_type_str:
                dtype = "character varying"
            else:
                dtype = "text"
            max_len = getattr(col.type, "length", None)
            default_expr = None
            if col.primary_key and dtype == "integer":
                default_expr = f"nextval('{tbl_name}_{col.name}_seq'::regclass)"
            columns[col.name] = {
                "type": dtype,
                "nullable": bool(col.nullable),
                "length": max_len,
                "generated": False,
                "default": default_expr,
            }
            if col.primary_key:
                pk_cols.append(col.name)
        catalog[tbl_name] = {
            "columns": columns,
            "target_columns": columns,
            "primary_key": pk_cols,
        }
    return catalog


def test_real_cdm_grouped_lab_test_no_delete_cascades_orphan_master_and_keeps_other_master():
    """真实 CDM 目录：按 test_no 删除分组血常规检验报告，联动清理孤儿 labtest_master 并保留其他报告。"""
    catalog = _catalog_from_real_cdm_models(("labtest_master", "labtest_item_report"))
    src = CaseIdentity("H1", "P1", "V1")
    tgt = CaseIdentity(CUSTOMER_TEST_INSTITUTE_ID, "CP1", "CUSTOMER_TEST_V1")
    source_rows = {
        "labtest_master": [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "test_id": "TID-CBC",
                "test_no": "TNO-CBC",
                "labtest_subject": "血常规五分类",
            },
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "test_id": "TID-CHEM",
                "test_no": "TNO-CHEM",
                "labtest_subject": "肝功生化",
            },
        ],
        "labtest_item_report": [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "document_id": "DOC-CBC-1",
                "test_id": "TID-CBC",
                "test_no": "TNO-CBC",
                "item_name": "白细胞计数",
            },
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "document_id": "DOC-CBC-2",
                "test_id": "TID-CBC",
                "test_no": "TNO-CBC",
                "item_name": "血红蛋白",
            },
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "document_id": "DOC-CHEM-1",
                "test_id": "TID-CHEM",
                "test_no": "TNO-CHEM",
                "item_name": "丙氨酸氨基转移酶",
            },
        ],
    }
    mapping = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=src,
        target_identity=tgt,
        source_rows=source_rows,
        catalog=catalog,
    )
    cloned = clone_and_remap_rows(
        source_rows, source_identity=src, mapping=mapping, catalog=catalog, desensitize=True
    )
    receipt = apply_diff_ops(
        cloned,
        catalog=catalog,
        mapping=mapping,
        diff_ops=[
            {
                "op": "delete",
                "table": "labtest_item_report",
                "source_document_id": "TNO-CBC",
                "document_title": "血常规五分类",
            }
        ],
        desensitize=True,
    )
    assert receipt[0]["affected_rows"] == 2
    assert len(cloned["labtest_item_report"]) == 1
    assert cloned["labtest_item_report"][0]["item_name"] == "丙氨酸氨基转移酶"
    assert len(cloned["labtest_master"]) == 1
    assert cloned["labtest_master"][0]["labtest_subject"] == "肝功生化"


def test_real_cdm_structured_doc_update_clears_conflicting_fields_and_assembler_uses_new_content():
    """真实 CDM 目录：更新 admission_record / surgery_record 正文时清除旧结构化正文列与 v2_schema，重建 Bundle 严格渲染新正文。"""
    from app.services.document_assembly.assembler import assemble_document

    catalog = _catalog_from_real_cdm_models(("admission_record", "surgery_record"))
    # 模拟线上独立 CDM 表额外具备 v2_schema 列
    for tbl in ("admission_record", "surgery_record"):
        catalog[tbl]["columns"]["v2_schema"] = {
            "type": "text",
            "nullable": True,
            "length": None,
            "generated": False,
            "default": None,
        }
    src = CaseIdentity("H1", "P1", "V1")
    tgt = CaseIdentity(CUSTOMER_TEST_INSTITUTE_ID, "CP1", "CUSTOMER_TEST_V1")
    source_rows = {
        "admission_record": [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "document_id": "ADM-1",
                "document_title": "入院记录",
                "chief_complaint": "旧主诉：反复腹痛3天",
                "history_of_present_illness": "旧现病史：餐后加重",
                "checkup": "旧体格检查：腹软",
                "record_content": "旧全文",
                "v2_schema": json.dumps({"chief_complaint": "旧v2主诉"}, ensure_ascii=False),
            }
        ],
        "surgery_record": [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "document_id": "SURG-1",
                "document_title": "手术记录",
                "surgery_name": "腹腔镜胆囊切除术",
                "anesthesia_method": "气管插管全麻",
                "surgery_process": "旧手术经过：顺利切除胆囊。",
                "presurg_summary": "旧术前小结",
                "record_content": "旧手术正文",
                "v2_schema": json.dumps({"surgery_process": "旧v2手术经过"}, ensure_ascii=False),
            }
        ],
    }
    mapping = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=src,
        target_identity=tgt,
        source_rows=source_rows,
        catalog=catalog,
    )
    cloned = clone_and_remap_rows(
        source_rows, source_identity=src, mapping=mapping, catalog=catalog, desensitize=True
    )
    apply_diff_ops(
        cloned,
        catalog=catalog,
        mapping=mapping,
        diff_ops=[
            {
                "op": "update",
                "table": "admission_record",
                "source_document_id": "ADM-1",
                "patch": {
                    "record_content": "新入院正文：咳嗽咳痰5天。",
                    "submit_time": "2026-07-02T10:30:00+08:00",
                },
            },
            {
                "op": "update",
                "table": "surgery_record",
                "source_document_id": "SURG-1",
                "patch": {"record_content": "新手术正文：仅记录切口缝合。"},
            },
        ],
        desensitize=True,
    )
    adm_row = cloned["admission_record"][0]
    assert adm_row["chief_complaint"] is None
    assert adm_row["history_of_present_illness"] is None
    assert adm_row["checkup"] is None
    assert adm_row["v2_schema"] is None
    assert adm_row["submit_datetime"] is not None
    assembled_adm = assemble_document("admission_record", adm_row)
    assert "新入院正文：咳嗽咳痰5天。" in assembled_adm.assembled_text
    assert "旧主诉" not in assembled_adm.assembled_text

    surg_row = cloned["surgery_record"][0]
    assert surg_row["surgery_process"] is None
    assert surg_row["presurg_summary"] is None
    assert surg_row["v2_schema"] is None
    # 保留非叙事结构化元数据（术式/麻醉方式）
    assert surg_row["surgery_name"] == "腹腔镜胆囊切除术"
    assert surg_row["anesthesia_method"] == "气管插管全麻"
    assembled_surg = assemble_document("surgery_record", surg_row)
    assert "新手术正文：仅记录切口缝合。" in assembled_surg.assembled_text
    assert "旧手术经过" not in assembled_surg.assembled_text


def test_real_cdm_blood_application_and_order_alias_mapping_and_strict_insert():
    """真实 CDM 目录：blood_application.request_datetime 与 inpat_nondrug_order.order_name/prescribed_doctor 正确映射，非法列严格报错。"""
    catalog = _catalog_from_real_cdm_models(("blood_application", "inpat_nondrug_order"))
    src = CaseIdentity("H1", "P1", "V1")
    tgt = CaseIdentity(CUSTOMER_TEST_INSTITUTE_ID, "CP1", "CUSTOMER_TEST_V1")
    source_rows = {
        "blood_application": [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "application_id": "BLOOD-1",
                "request_datetime": datetime(2026, 7, 1, 9, 0, 0),
            }
        ],
        "inpat_nondrug_order": [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "order_id": "ORD-1",
                "order_name": "吸氧",
                "prescribed_doctor": "王医生",
                "prescribed_datetime": datetime(2026, 7, 1, 10, 0, 0),
            }
        ],
    }
    mapping = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=src,
        target_identity=tgt,
        source_rows=source_rows,
        catalog=catalog,
    )
    cloned = clone_and_remap_rows(
        source_rows, source_identity=src, mapping=mapping, catalog=catalog, desensitize=True
    )
    apply_diff_ops(
        cloned,
        catalog=catalog,
        mapping=mapping,
        diff_ops=[
            {
                "op": "update",
                "table": "blood_application",
                "source_document_id": "BLOOD-1",
                "patch": {"record_time": "2026-07-02T11:00:00+08:00"},
            },
            {
                "op": "update",
                "table": "inpat_nondrug_order",
                "source_document_id": "ORD-1",
                "patch": {"document_title": "心电监护", "submitter": "陈医生"},
            },
            {
                "op": "insert",
                "table": "inpat_nondrug_order",
                "row": {
                    "document_title": "雾化吸入",
                    "submitter": "赵医生",
                    "record_time": "2026-07-02T14:00:00+08:00",
                },
            },
        ],
        desensitize=True,
    )
    assert "2026-07-02" in str(cloned["blood_application"][0]["request_datetime"])
    assert cloned["inpat_nondrug_order"][0]["order_name"] == "心电监护"
    assert cloned["inpat_nondrug_order"][0]["prescribed_doctor"] == "陈医生"
    assert cloned["inpat_nondrug_order"][1]["order_name"] == "雾化吸入"
    assert cloned["inpat_nondrug_order"][1]["prescribed_doctor"] == "赵医生"

    with pytest.raises(ValueError, match="unknown column"):
        apply_diff_ops(
            cloned,
            catalog=catalog,
            mapping=mapping,
            diff_ops=[
                {
                    "op": "insert",
                    "table": "inpat_nondrug_order",
                    "row": {"bogus_nonexistent_col": "x"},
                }
            ],
            desensitize=True,
        )


def test_load_schema_catalog_excludes_non_cdm_tables_and_write_skips_serial_pk():
    """split 模式下排除 cdm.ai_frontpage_draft / qc_result，single(public) 模式下排除业务表；写入跳过 nextval 自增主键。"""
    fake_cols = [
        ("admission_record", "institute_id", "character varying", "NO", 64, "NEVER", None),
        ("admission_record", "patient_id", "character varying", "NO", 64, "NEVER", None),
        ("admission_record", "visit_id", "character varying", "NO", 64, "NEVER", None),
        ("admission_record", "serial_id", "integer", "NO", None, "NEVER", "nextval('admission_serial_seq'::regclass)"),
        ("ai_frontpage_draft", "id", "integer", "NO", None, "NEVER", "nextval('ai_frontpage_draft_id_seq'::regclass)"),
        ("ai_frontpage_draft", "institute_id", "character varying", "NO", 64, "NEVER", None),
        ("ai_frontpage_draft", "patient_id", "character varying", "NO", 64, "NEVER", None),
        ("qc_result", "institute_id", "character varying", "NO", 64, "NEVER", None),
        ("qc_result", "patient_id", "character varying", "NO", 64, "NEVER", None),
        ("visit_index", "institute_id", "character varying", "NO", 64, "NEVER", None),
        ("visit_index", "patient_id", "character varying", "NO", 64, "NEVER", None),
        ("custom_unknown_biz_table", "institute_id", "character varying", "NO", 64, "NEVER", None),
        ("custom_unknown_biz_table", "patient_id", "character varying", "NO", 64, "NEVER", None),
    ]

    class _FakeCur:
        def __init__(self):
            self.executed: list[tuple[Any, Any]] = []
            self._call = 0

        def execute(self, sql_stmt, params=None):
            self.executed.append((sql_stmt, params))
            self._call += 1

        def fetchall(self):
            return fake_cols if self._call == 1 else [("admission_record", "serial_id")]

    cur_cdm = _FakeCur()
    cat_cdm = deep_clone.load_schema_catalog(cur_cdm, "cdm")
    assert "admission_record" in cat_cdm
    assert "ai_frontpage_draft" not in cat_cdm
    assert "qc_result" not in cat_cdm
    assert "visit_index" not in cat_cdm

    cur_public = _FakeCur()
    cat_public = deep_clone.load_schema_catalog(cur_public, "public")
    assert set(cat_public.keys()) == {"admission_record"}

    # write_cloned_case_rows 必须跳过 nextval(...) 自增主键列
    cur_write = _FakeCur()
    deep_clone.write_cloned_case_rows(
        cur_write,
        target_schema="cdm",
        catalog=cat_cdm,
        rows_by_table={
            "admission_record": [
                {"institute_id": CUSTOMER_TEST_INSTITUTE_ID, "patient_id": "P1", "visit_id": "V1", "serial_id": 99}
            ]
        },
    )
    assert cur_write.executed
    rendered_sql = str(cur_write.executed[0][0])
    assert "serial_id" not in rendered_sql


def test_short_varchar_id_remapping_and_v2_schema_overflow_and_receipt_title_desensitization():
    """varchar(32) 业务 ID 自适应 32 位 hex；v2_schema 超长显式报错不破坏 JSON；diff_receipt.document_title 强制脱敏。"""
    catalog = {
        "admission_record": {
            "columns": {
                "institute_id": {"type": "character varying", "nullable": False, "length": 64, "generated": False, "default": None},
                "patient_id": {"type": "character varying", "nullable": False, "length": 64, "generated": False, "default": None},
                "visit_id": {"type": "character varying", "nullable": False, "length": 64, "generated": False, "default": None},
                "document_id": {"type": "character varying", "nullable": False, "length": 32, "generated": False, "default": None},
                "document_title": {"type": "character varying", "nullable": True, "length": 120, "generated": False, "default": None},
                "record_content": {"type": "text", "nullable": True, "length": None, "generated": False, "default": None},
                "v2_schema": {"type": "character varying", "nullable": True, "length": 30, "generated": False, "default": None},
            },
            "primary_key": ["institute_id", "patient_id", "visit_id", "document_id"],
        },
    }
    src = CaseIdentity("H1", "P1", "V1")
    tgt = CaseIdentity(CUSTOMER_TEST_INSTITUTE_ID, "CP1", "CUSTOMER_TEST_V1")
    rows_ok = {
        "admission_record": [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "document_id": "SHORT-ID-1",
                "document_title": "张三丰的入院记录 13800138000",
                "record_content": "患者张三丰",
                "v2_schema": json.dumps({"a": 1}),
            }
        ]
    }
    mapping = build_clone_identity_map(
        clone_uuid=uuid.uuid4(),
        source_identity=src,
        target_identity=tgt,
        source_rows=rows_ok,
        catalog=catalog,
    )
    assert len(mapping["entities"]["SHORT-ID-1"]) == 32
    pii_masked, text_repl = deep_clone._build_desensitization_plan(
        source_rows=rows_ok, mapping=mapping, pii_values={"patient_name": ["张三丰"]}
    )
    cloned = clone_and_remap_rows(
        rows_ok,
        source_identity=src,
        mapping=mapping,
        catalog=catalog,
        desensitize=True,
        _desensitization_plan=(pii_masked, text_repl),
    )
    validate_column_lengths(cloned, catalog)

    receipt = apply_diff_ops(
        cloned,
        catalog=catalog,
        mapping=mapping,
        diff_ops=[
            {
                "op": "delete",
                "table": "admission_record",
                "source_document_id": "SHORT-ID-1",
                "document_title": "张三丰入院记录 13800138000",
            }
        ],
        text_replacements=text_repl,
        desensitize=True,
        pii_masked=pii_masked,
    )
    assert "张三丰" not in receipt[0]["document_title"]
    assert "13800138000" not in receipt[0]["document_title"]

    # v2_schema 序列化超长时必须显式报错，而不是截断破坏 JSON
    rows_overflow = {
        "admission_record": [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "document_id": "SHORT-ID-1",
                "v2_schema": json.dumps({"note": "张三丰" * 5}, ensure_ascii=False),
            }
        ]
    }
    with pytest.raises(ValueError, match="v2_schema length overflow"):
        clone_and_remap_rows(
            rows_overflow,
            source_identity=src,
            mapping=mapping,
            catalog=catalog,
            desensitize=True,
            _desensitization_plan=(pii_masked, text_repl),
        )


def test_security_spoofed_source_record_id_cannot_inject_owner_and_multitenant_pagination_and_results(monkeypatch):
    """P0 安全与多机构闭环：禁止伪造 source_record_id 注入他院沙箱、分页过滤下推准确、saved_result_access/qc_sichuan 放行本院 CUSTOMER_TEST 且拦截他院。"""
    from fastapi import HTTPException
    from app.routers import qc_sichuan
    from app.services import saved_result_access
    from app.services.medical_records import detail_service

    # 1. 客户端伪造 source_record_id（server_verified=False）不得被识别为 INST_B 归属
    spoofed_payload = {
        "builder_version": "v2-derived",
        "source_record": {
            "type": "synthetic",
            "server_verified": False,
            "source_record_id": '["INST_B", "PAT_1", "VIS_1"]',
        },
    }
    assert detail_service._extract_owner_institute_from_payload(spoofed_payload) is None

    verified_payload = {
        "builder_version": "v3-deep-clone-diff",
        "owner_institute_id": "INST_A",
        "source_record": {
            "server_verified": True,
            "source_institute_id": "INST_A",
        },
    }
    assert detail_service._extract_owner_institute_from_payload(verified_payload) == "INST_A"

    # 2. 多机构共享 CUSTOMER_TEST_POOL_ID 时：INST_B 占满前 2 条，INST_A 在第 1 页仍能看到自己的副本且 total 准确
    service, session_factory, item_table = _make_sqlite_sample_pool_service(monkeypatch)
    now = datetime(2026, 7, 1, 9, 0, 0)
    with session_factory() as session:
        for idx, (inst_owner, visit_id) in enumerate(
            [
                ("INST_B", "CUSTOMER_TEST_B1"),
                ("INST_B", "CUSTOMER_TEST_B2"),
                ("INST_A", "CUSTOMER_TEST_A1"),
            ],
            start=1,
        ):
            session.execute(
                item_table.insert().values(
                    id=f"ct-iso-{idx}",
                    pool_id=pool_service_mod.CUSTOMER_TEST_POOL_ID,
                    row_no=idx,
                    department="普外科",
                    patient_name=f"脱敏患者_{idx}",
                    mr_no=visit_id,
                    manual_issue_text="隔离测试",
                    normalized_issue_text="隔离测试",
                    doctor_name="测试医师",
                    qc_date=now.date(),
                    qc_user=f"user_{inst_owner.lower()}",
                    coverage_type="llm_intrinsic",
                    issue_category="客户自建测试病历",
                    expected_scene="running",
                    candidate_rule_ids_json="[]",
                    include_in_batch_1=True,
                    exclude_reason="",
                    matched_institute_id=CUSTOMER_TEST_INSTITUTE_ID,
                    matched_patient_id=f"CP_{idx}",
                    matched_visit_id=visit_id,
                    match_status="matched",
                    sync_status="synced",
                    bundle_status="ready",
                    latest_job_id="",
                    latest_match_status="matched",
                    raw_payload_json=json.dumps({"owner_institute_id": inst_owner}),
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()

    page1_items = service.list_pool_items(
        pool_id=pool_service_mod.CUSTOMER_TEST_POOL_ID,
        page=1,
        page_size=2,
        allowed_institute_id="INST_A",
    )
    assert page1_items.total == 1
    assert [it["matched_visit_id"] for it in page1_items.items] == ["CUSTOMER_TEST_A1"]

    runnable_a = service.get_runnable_items(
        pool_id=pool_service_mod.CUSTOMER_TEST_POOL_ID,
        validation_mode="customer",
        allowed_institute_id="INST_A",
    )
    assert [it["matched_visit_id"] for it in runnable_a] == ["CUSTOMER_TEST_A1"]

    # 3. saved_result_access 与 qc_sichuan._job_belongs_to_institute_scope 放行本院 CUSTOMER_TEST 副本、拦截他院副本
    monkeypatch.setattr(
        detail_service,
        "resolve_customer_test_owner_institute",
        lambda *, visit_id=None, patient_id=None, raw_payload=None, qc_user=None: (
            "INST_A" if visit_id == "CUSTOMER_TEST_A1" else ("INST_B" if visit_id == "CUSTOMER_TEST_B1" else None)
        ),
    )
    saved_result_access.check_saved_result_institute(
        "INST_A", CUSTOMER_TEST_INSTITUTE_ID, visit_id="CUSTOMER_TEST_A1", patient_id="CP_3"
    )
    with pytest.raises(HTTPException) as exc_info:
        saved_result_access.check_saved_result_institute(
            "INST_A", CUSTOMER_TEST_INSTITUTE_ID, visit_id="CUSTOMER_TEST_B1", patient_id="CP_1"
        )
    assert exc_info.value.status_code == 403

    job_a = {
        "filters": {
            "record_refs": [
                {"institute_id": CUSTOMER_TEST_INSTITUTE_ID, "patient_id": "CP_3", "visit_id": "CUSTOMER_TEST_A1"}
            ]
        },
        "items": [
            {"institute_id": CUSTOMER_TEST_INSTITUTE_ID, "patient_id": "CP_3", "visit_id": "CUSTOMER_TEST_A1"}
        ],
    }
    job_b = {
        "filters": {
            "record_refs": [
                {"institute_id": CUSTOMER_TEST_INSTITUTE_ID, "patient_id": "CP_1", "visit_id": "CUSTOMER_TEST_B1"}
            ]
        },
        "items": [],
    }
    assert qc_sichuan._job_belongs_to_institute_scope(job_a, "INST_A") is True
    assert qc_sichuan._job_belongs_to_institute_scope(job_b, "INST_A") is False







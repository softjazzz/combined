"""结果页病历身份回查：引用算法与正式结果信封一致，不返回姓名，只按任务范围回查。"""

from app.services.case_identity import CaseRef
from app.services.qc_workspace.batch_record_identity import build_batch_job_record_identities
from app.services.qc_workspace.canonical_result_store import keyed_ref

KEY = "synthetic-identity-key"


def _job(*refs):
    return {"filters": {"record_refs": [
        {"institute_id": inst, "patient_id": pat, "visit_id": visit} for inst, pat, visit in refs
    ]}}


def test_identity_matches_envelope_record_ref_and_omits_patient_name():
    calls = []

    def collect_records(**kwargs):
        calls.append(kwargs)
        return [{"institute_id": "院A", "patient_id": "P1", "visit_id": "V1", "patient_name": "合成姓名",
                 "mr_no": "0001", "department": "骨科", "doctor": "合成医生",
                 "admission_date": "2026-06-01", "discharge_date": "2026-06-10"}]

    items = build_batch_job_record_identities(
        job=_job(("院A", "P1", "V1"), ("院A", "P2", "V2")), collect_records=collect_records, hmac_key=KEY)

    assert items[0]["record_ref"] == keyed_ref("rec", CaseRef("院A", "P1", "V1").as_key(), hmac_key=KEY)
    assert items[0] == {**items[0], "sequence": 1, "inpatient_no": "0001", "department": "骨科",
                        "doctor": "合成医生", "admission_date": "2026-06-01", "discharge_date": "2026-06-10"}
    assert "合成姓名" not in str(items)
    # 病历池查不到的病历仍返回引用与序号，前端按序号展示。
    assert items[1]["sequence"] == 2 and items[1]["inpatient_no"] == "" and items[1]["department"] == ""
    assert calls[0]["record_refs"] == [
        {"institute_id": "院A", "patient_id": "P1", "visit_id": "V1"},
        {"institute_id": "院A", "patient_id": "P2", "visit_id": "V2"},
    ]


def test_job_without_record_scope_does_not_query_records():
    def collect_records(**kwargs):
        raise AssertionError("不应查询病历")

    assert build_batch_job_record_identities(job={"filters": {}}, collect_records=collect_records, hmac_key=KEY) == []
    duplicate = _job(("院A", "P1", "V1"), ("院A", "P1", "V1"), ("", "P2", "V2"))
    seen = []
    build_batch_job_record_identities(job=duplicate, collect_records=lambda **kw: seen.append(kw) or [], hmac_key=KEY)
    assert len(seen[0]["record_refs"]) == 1


def test_partial_failed_job_merges_envelope_refs_and_frozen_job_refs_without_dropping_partial_cases():
    """部分完成任务：74 份有 Envelope、20 份无 Envelope 时必须合并返回全部 94 份病例身份。"""

    envelope_refs = [CaseRef("院A", f"P{i}", f"V{i}") for i in range(1, 75)]
    all_refs = [(f"院A", f"P{i}", f"V{i}") for i in range(1, 95)]
    captured = []

    def collect_records(**kwargs):
        captured.append(kwargs["record_refs"])
        return [
            {
                "institute_id": row["institute_id"],
                "patient_id": row["patient_id"],
                "visit_id": row["visit_id"],
                "mr_no": f"MR{idx:03d}",
                "department": "合成科室",
            }
            for idx, row in enumerate(kwargs["record_refs"], start=1)
        ]

    items = build_batch_job_record_identities(
        job=_job(*all_refs),
        collect_records=collect_records,
        case_refs=envelope_refs,
        hmac_key=KEY,
    )

    assert len(items) == 94
    assert len(captured[0]) == 94
    assert items[0]["record_ref"] == keyed_ref("rec", CaseRef("院A", "P1", "V1").as_key(), hmac_key=KEY)
    assert items[93]["record_ref"] == keyed_ref("rec", CaseRef("院A", "P94", "V94").as_key(), hmac_key=KEY)
    assert items[93]["sequence"] == 94


def test_identity_scope_preserves_valid_resume_cases_and_ignores_unverified_result_record_refs() -> None:
    """合法断点续跑保留前序病例，无有效续跑合同的 result_record_refs 不得扩大临床身份查询范围。"""
    ref_prior = {"institute_id": "院A", "patient_id": "P1", "visit_id": "V1"}
    ref_exec = {"institute_id": "院A", "patient_id": "P2", "visit_id": "V2"}
    ref_outsider = {"institute_id": "院A", "patient_id": "P99", "visit_id": "V99"}

    captured: list[list[dict]] = []

    def collect_records(**kwargs):
        captured.append(kwargs["record_refs"])
        return [
            {**row, "mr_no": f"MR-{row['visit_id']}", "department": "合成科室"}
            for row in kwargs["record_refs"]
        ]

    # 1. 合法 unprocessed-record-retry-v1 续跑合同：保留前序 P1 + 本次执行 P2
    valid_resume_job = {
        "filters": {
            "record_refs": [ref_exec],
            "result_record_refs": [ref_prior, ref_exec],
            "unprocessed_record_retry": {
                "schema_version": "unprocessed-record-retry-v1",
                "original_record_refs": [ref_prior, ref_exec],
            },
        }
    }
    valid_items = build_batch_job_record_identities(
        job=valid_resume_job,
        collect_records=collect_records,
        hmac_key=KEY,
    )
    assert [row["visit_id"] for row in captured[-1]] == ["V1", "V2"]
    assert len(valid_items) == 2

    # 2. 普通任务（无续跑合同）携带多余 result_record_refs：不得查询 P99
    spoofed_ordinary_job = {
        "filters": {
            "record_refs": [ref_exec],
            "result_record_refs": [ref_exec, ref_outsider],
        }
    }
    spoofed_items = build_batch_job_record_identities(
        job=spoofed_ordinary_job,
        collect_records=collect_records,
        hmac_key=KEY,
    )
    assert [row["visit_id"] for row in captured[-1]] == ["V2"]
    assert len(spoofed_items) == 1

    # 3. 续跑元数据不一致（original_record_refs 与 result_record_refs 不匹配）：不得扩大范围
    mismatched_resume_job = {
        "filters": {
            "record_refs": [ref_exec],
            "result_record_refs": [ref_exec, ref_outsider],
            "unprocessed_record_retry": {
                "schema_version": "unprocessed-record-retry-v1",
                "original_record_refs": [ref_exec],
            },
        }
    }
    mismatched_items = build_batch_job_record_identities(
        job=mismatched_resume_job,
        collect_records=collect_records,
        hmac_key=KEY,
    )
    assert [row["visit_id"] for row in captured[-1]] == ["V2"]
    assert len(mismatched_items) == 1

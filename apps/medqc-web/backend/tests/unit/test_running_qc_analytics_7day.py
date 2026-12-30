"""运行病历质控每日统计分析与整改管理（MEDQC-RUNNING-QC-BUSINESS-01-SUPPLEMENT-01）全量隔离回归测试。

覆盖：
1. Alembic 20261229_000071 upgrade / downgrade 幂等验证；
2. 连续 8 个业务日（2026-04-01 ~ 2026-04-08）纯合成数据：多科室、多医生、未核实归属、入院、
   出院、转科、新增、持续、整改、复发、4 档整改时长、技术异常/数据不足/规则暂停、同日失败重试
   + 正式批次 + 手动补充复查、推定在院试评隔离、终末质控隔离；
3. 独立复算页面/接口 KPI、昨日对比、区间四维口径、科室排名、医生统计、规则 TOP10、趋势、
   整改时长分桶、逐级下钻明细与 8-Sheet Excel 逐表一致性；
4. 全角色 RBAC（admin / qc_manager / dept_director / dept_qc / doctor）在真实中间件下的权限隔离，
   涵盖看板、下钻、任务记录及 Excel 导出。
"""

from __future__ import annotations

from io import BytesIO
import importlib.util
from pathlib import Path
from typing import Any

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from openpyxl import load_workbook
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import get_current_user
from app.database.models.cdm import MedicalRecordFrontpage
from app.database.models.v36_reports import SysUser
from app.routers import running_qc_analytics as analytics_router
from app.routers import running_qc_workspace as workspace_router
from app.services.daily_qc.store import tables as daily_qc_tables
from app.services.doctor_case_scope import enforce_doctor_case_access
from app.services.qc_workspace.evaluation_items_store import (
    create_qc_evaluation_items_table,
)
from app.services.running_qc_analytics import (
    RunningQCAnalyticsService,
    UNVERIFIED_ATTRIBUTION_KEY,
)
from app.services.running_qc_analytics_export import RUNNING_QC_EXCEL_SHEET_NAMES
from app.services.running_qc_analytics_store import (
    RunningQCAnalyticsSnapshotStore,
    create_running_qc_analytics_snapshot_tables,
)
from app.services.running_qc_tracking import (
    RunningQCTrackingService,
    create_running_qc_tracking_tables,
)


INST = "SYN_HOSP_01"
SRC = "independent_cdm"
DAYS = [f"2026-04-0{d}" for d in range(1, 9)]  # 连续 8 个业务日


def _build_env():
    engine = sa.create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    sessions = sessionmaker(bind=engine)
    daily_md, _, _ = daily_qc_tables()
    daily_md.create_all(engine)
    create_running_qc_tracking_tables(engine)
    create_running_qc_analytics_snapshot_tables(engine)
    create_qc_evaluation_items_table(engine)
    MedicalRecordFrontpage.__table__.create(engine)
    SysUser.__table__.create(engine)

    with sessions() as session, session.begin():
        session.add_all(
            [
                SysUser(
                    id="u-qcmgr",
                    username="syn_qcmgr",
                    display_name="质控主管",
                    institute_id=INST,
                    role="qc_manager",
                    roles_json='["qc_manager"]',
                    is_active=True,
                ),
                SysUser(
                    id="u-director",
                    username="syn_director",
                    display_name="心内科主任",
                    institute_id=INST,
                    department="心血管内科",
                    role="dept_director",
                    roles_json='["dept_director"]',
                    is_active=True,
                ),
                SysUser(
                    id="u-deptqc",
                    username="syn_deptqc",
                    display_name="心内科质控员",
                    institute_id=INST,
                    department="心血管内科",
                    role="dept_qc",
                    roles_json='["dept_qc"]',
                    is_active=True,
                ),
                SysUser(
                    id="u-doc-zm",
                    username="syn_doc_zm",
                    display_name="张明医生",
                    institute_id=INST,
                    department="心血管内科",
                    role="doctor",
                    roles_json='["doctor"]',
                    is_active=True,
                ),
            ]
        )
        # 写入一条终末质控评估记录，验证与运行质控统计严格隔离（口径 #13）
        session.execute(
            sa.text(
                "INSERT INTO qc_evaluation_items "
                "(id, job_id, root_job_id, institute_id, patient_id, visit_id, department, scene, rule_set_key, "
                "rule_set_version, rule_id, rule_name, status, reason_code, defect_level, score_deduct, "
                "executor_type, tokens_total, duration_seconds, evaluated_at, created_at) "
                "VALUES ('final-item-1', 'final-job-1', 'final-job-1', :inst, 'P_FINAL', 'V_FINAL', '心血管内科', 'final', "
                "'luxian_0609_qc_v1', 'v1', 'LX0609-08-01-01', '出院记录', 'non_compliant', 'missing', 'major', "
                "5.0, 'native', 0, 0.1, '2026-04-08 02:00:00', '2026-04-08 02:00:00')"
            ),
            {"inst": INST},
        )
    return engine, sessions


def _outcome(
    rule_id: str,
    rule_name: str,
    source_doc: str,
    status: str,
    bcode: str,
) -> dict[str, str]:
    return {
        "rule_id": rule_id,
        "rule_name": rule_name,
        "source_document": source_doc,
        "status": status,
        "business_status_code": bcode,
    }


def _seed_8day_synthetic_dataset(
    tracking: RunningQCTrackingService,
    snapshots: RunningQCAnalyticsSnapshotStore,
) -> None:
    """构造连续 8 天覆盖全部 13 条口径边界的纯合成运行质控冻结快照。"""
    for day_idx, d in enumerate(DAYS, 1):
        cutoff = f"{d}T00:00:00+08:00"
        data_cutoff = f"{d}T01:45:00+08:00"

        # Day 8 额外构造同日 01:30 失败重试批次（应被 02:00 正式批次替代，不重复计入统计）
        if day_idx == 8:
            failed_run = tracking.upsert_daily_run(
                run_key=f"scheduled:{SRC}:{INST}:{d}:retry-1",
                source_id=SRC,
                institute_id=INST,
                qc_date=d,
                evaluation_cutoff=cutoff,
                data_cutoff_time=data_cutoff,
                trigger_mode="scheduled",
                batch_job_id=f"job-retry-{d}",
                task_status="failed",
                summary_payload={"batch_role": "retry"},
            )
            snapshots.save_run_snapshots(
                run_id=failed_run["id"],
                source_id=SRC,
                institute_id=INST,
                qc_date=d,
                evaluation_cutoff=cutoff,
                batch_role="retry",
                is_official_batch=False,
                case_snapshots=[
                    {
                        "patient_id": "P_REC",
                        "visit_id": "V_REC",
                        "patient_name": "陈复发",
                        "department": "心血管内科",
                        "department_verified": True,
                        "attending_doctor": "张明医生",
                        "doctor_verified": True,
                        "qc_execution_status": "failed",
                    }
                ],
                issue_snapshots=[],
            )

        cases: list[dict[str, Any]] = []
        issues: list[dict[str, Any]] = []

        # 病例 1: P_REC（心血管内科 / 张明医生）
        # Day1 new -> Day2 persisting -> Day3 rectified(曾超时补写) -> Day4 clean -> Day5 recurred -> Day6-8 persisting
        rec_outcomes = [
            _outcome("LX0609-01-01-01", "24小时内完成入院记录", "入院记录", "non_compliant" if day_idx in {1, 2, 5, 6, 7, 8} else "compliant", "S02" if day_idx in {1, 2, 5, 6, 7, 8} else "S01"),
            _outcome("LX0609-02-01-01", "48小时主治医师首次查房", "首次病程记录", "compliant", "S01"),
            _outcome("LX0609-03-01-01", "会诊执行记录存在性", "会诊记录", "not_applicable", "S03"),
        ]
        rec_state = None
        if day_idx == 1:
            rec_state = ("new", "S02", "2026-04-01", False, False)
        elif day_idx == 2:
            rec_state = ("persisting", "S02", "2026-04-01", True, False)
        elif day_idx == 3:
            rec_state = ("rectified", "S01", "2026-04-01", True, True)
        elif day_idx == 5:
            rec_state = ("recurred", "S02", "2026-04-05", False, False)
        elif day_idx in {6, 7, 8}:
            rec_state = ("persisting", "S02", "2026-04-05", True, False)

        cases.append(
            {
                "patient_id": "P_REC",
                "visit_id": "V_REC",
                "patient_name": "陈复发",
                "inpat_no": "IP001",
                "bed_no": "01",
                "bed_reliable": True,
                "roster_status": "VERIFIED",
                "verified_inpatient": True,
                "is_trial": False,
                "should_qc": True,
                "qc_execution_status": "completed",
                "department": "心血管内科",
                "department_verified": True,
                "attending_doctor": "张明医生",
                "doctor_verified": True,
                "compliant_rule_count": sum(1 for o in rec_outcomes if o["business_status_code"] == "S01"),
                "confirmed_issue_rule_count": sum(1 for o in rec_outcomes if o["business_status_code"] == "S02"),
                "not_applicable_rule_count": 1,
                "confirmed_issue_count": 1 if rec_state and rec_state[1] == "S02" else 0,
                "new_issue_count": 1 if rec_state and rec_state[0] in {"new", "recurred"} else 0,
                "persisting_issue_count": 1 if rec_state and rec_state[0] == "persisting" else 0,
                "rectified_issue_count": 1 if rec_state and rec_state[0] == "rectified" else 0,
                "rule_outcomes": rec_outcomes,
            }
        )
        if rec_state is not None:
            st, bcode, first_seen, reviewable, hist_time = rec_state
            issues.append(
                {
                    "track_id": "tr-rec-01",
                    "patient_id": "P_REC",
                    "visit_id": "V_REC",
                    "patient_name": "陈复发",
                    "inpat_no": "IP001",
                    "bed_no": "01",
                    "department": "心血管内科",
                    "department_verified": True,
                    "attending_doctor": "张明医生",
                    "doctor_verified": True,
                    "rule_id": "LX0609-01-01-01",
                    "rule_name": "24小时内完成入院记录",
                    "source_document": "入院记录",
                    "issue_object_key": "admission:main",
                    "issue_state": st,
                    "business_status_code": bcode,
                    "eval_status": "compliant" if st == "rectified" else "non_compliant",
                    "is_reviewable": reviewable,
                    "first_seen_date": first_seen,
                    "rectified_at": cutoff if st == "rectified" else None,
                    "historical_timeliness_defect": hist_time,
                    "missing_doc_resolved": hist_time,
                    "summary_text": "入院记录未在24小时内完成或存在复发缺项。",
                    "evidence_excerpt": "入院时间 09:00，截至次日 09:00 未见签章入院记录。",
                    "remediation_suggestion": "请主管医师及时补齐并审核入院记录。",
                }
            )

        # 病例 2: P_TRANS（Day 1-3 心血管内科/张明医生 -> Day 4 起转科至 呼吸内科/李华医生）
        # 验证口径 #2（历史归属不被转科覆盖）与口径 #8（转科后前序缺陷标 unverifiable 而非 rectified）
        trans_dept = "心血管内科" if day_idx <= 3 else "呼吸内科"
        trans_doc = "张明医生" if day_idx <= 3 else "李华医生"
        trans_outcomes = [
            _outcome("LX0609-02-01-01", "48小时主治医师首次查房", "首次病程记录", "non_compliant" if day_idx in {1, 2, 3} else "data_gap", "S02" if day_idx in {1, 2, 3} else "S04"),
            _outcome("LX0609-01-01-01", "24小时内完成入院记录", "入院记录", "compliant", "S01"),
        ]
        cases.append(
            {
                "patient_id": "P_TRANS",
                "visit_id": "V_TRANS",
                "patient_name": "林转科",
                "inpat_no": "IP002",
                "bed_no": "02",
                "bed_reliable": True,
                "roster_status": "VERIFIED",
                "verified_inpatient": True,
                "is_trial": False,
                "should_qc": True,
                "qc_execution_status": "completed",
                "department": trans_dept,
                "department_verified": True,
                "attending_doctor": trans_doc,
                "doctor_verified": True,
                "compliant_rule_count": 1,
                "confirmed_issue_rule_count": 1 if day_idx <= 3 else 0,
                "data_gap_rule_count": 0 if day_idx <= 3 else 1,
                "confirmed_issue_count": 1 if day_idx <= 3 else 0,
                "new_issue_count": 1 if day_idx == 1 else 0,
                "persisting_issue_count": 1 if day_idx in {2, 3} else 0,
                "unverifiable_issue_count": 1 if day_idx == 4 else 0,
                "rule_outcomes": trans_outcomes,
            }
        )
        if day_idx <= 3:
            issues.append(
                {
                    "track_id": "tr-trans-01",
                    "patient_id": "P_TRANS",
                    "visit_id": "V_TRANS",
                    "patient_name": "林转科",
                    "inpat_no": "IP002",
                    "bed_no": "02",
                    "department": trans_dept,
                    "department_verified": True,
                    "attending_doctor": trans_doc,
                    "doctor_verified": True,
                    "rule_id": "LX0609-02-01-01",
                    "rule_name": "48小时主治医师首次查房",
                    "source_document": "首次病程记录",
                    "issue_object_key": "round:first",
                    "issue_state": "new" if day_idx == 1 else "persisting",
                    "business_status_code": "S02",
                    "is_reviewable": day_idx > 1,
                    "first_seen_date": "2026-04-01",
                    "summary_text": "入院超过48小时未见主治医师查房记录。",
                    "evidence_excerpt": "病程记录仅见住院医师首次病程。",
                    "remediation_suggestion": "请主治医师补充首次查房记录。",
                }
            )
        elif day_idx == 4:
            issues.append(
                {
                    "track_id": "tr-trans-01",
                    "patient_id": "P_TRANS",
                    "visit_id": "V_TRANS",
                    "patient_name": "林转科",
                    "inpat_no": "IP002",
                    "bed_no": "02",
                    "department": trans_dept,
                    "department_verified": True,
                    "attending_doctor": trans_doc,
                    "doctor_verified": True,
                    "rule_id": "LX0609-02-01-01",
                    "rule_name": "48小时主治医师首次查房",
                    "source_document": "首次病程记录",
                    "issue_object_key": "round:first",
                    "issue_state": "unverifiable",
                    "business_status_code": "S04",
                    "eval_status": "data_gap",
                    "is_reviewable": False,
                    "unverifiable_cause": "transferred",
                    "first_seen_date": "2026-04-01",
                    "summary_text": "患者已转科，原科室查房缺陷暂无法复核，不得计为已整改。",
                }
            )

        # 病例 3: P_DISCH（呼吸内科 / 李华医生，Day 1-2 在院有缺陷，Day 3 出院 -> unverifiable(discharged)）
        if day_idx <= 3:
            cases.append(
                {
                    "patient_id": "P_DISCH",
                    "visit_id": "V_DISCH",
                    "patient_name": "王出院",
                    "inpat_no": "IP003",
                    "bed_no": "03",
                    "bed_reliable": True,
                    "roster_status": "VERIFIED" if day_idx <= 2 else "OUT",
                    "verified_inpatient": day_idx <= 2,
                    "is_trial": False,
                    "should_qc": day_idx <= 2,
                    "qc_execution_status": "completed" if day_idx <= 2 else "blocked",
                    "department": "呼吸内科",
                    "department_verified": True,
                    "attending_doctor": "李华医生",
                    "doctor_verified": True,
                    "compliant_rule_count": 1 if day_idx <= 2 else 0,
                    "confirmed_issue_rule_count": 1 if day_idx <= 2 else 0,
                    "confirmed_issue_count": 1 if day_idx <= 2 else 0,
                    "new_issue_count": 1 if day_idx == 1 else 0,
                    "persisting_issue_count": 1 if day_idx == 2 else 0,
                    "unverifiable_issue_count": 1 if day_idx == 3 else 0,
                    "rule_outcomes": (
                        [
                            _outcome("LX0609-02-01-02", "72小时上级医师查房", "日常病程", "non_compliant", "S02"),
                            _outcome("LX0609-01-01-01", "24小时内完成入院记录", "入院记录", "compliant", "S01"),
                        ]
                        if day_idx <= 2
                        else []
                    ),
                }
            )
            issues.append(
                {
                    "track_id": "tr-disch-01",
                    "patient_id": "P_DISCH",
                    "visit_id": "V_DISCH",
                    "patient_name": "王出院",
                    "inpat_no": "IP003",
                    "bed_no": "03",
                    "department": "呼吸内科",
                    "department_verified": True,
                    "attending_doctor": "李华医生",
                    "doctor_verified": True,
                    "roster_status": "VERIFIED" if day_idx <= 2 else "OUT",
                    "rule_id": "LX0609-02-01-02",
                    "rule_name": "72小时上级医师查房",
                    "source_document": "日常病程",
                    "issue_object_key": "senior:72h",
                    "issue_state": "new" if day_idx == 1 else ("persisting" if day_idx == 2 else "unverifiable"),
                    "business_status_code": "S02" if day_idx <= 2 else "S04",
                    "is_reviewable": day_idx == 2,
                    "unverifiable_cause": "discharged" if day_idx == 3 else "",
                    "first_seen_date": "2026-04-01",
                    "summary_text": "患者已出院，不直接认定为已整改。" if day_idx == 3 else "72小时内缺少上级医师查房。",
                }
            )

        # 病例 4: P_AGING（骨科 / 赵强医生）—— 覆盖 4 档整改时长（over_7d / days_4_7 / days_2_3 / within_1d）
        # 以及 Day 7/8 部分完成 + 技术异常（S07）和人工复核（S05）
        aging_outcomes = [
            _outcome("LX0609-04-01-04", "术前小结内容不完整", "术前小结", "non_compliant", "S02"),
            _outcome("LX0609-04-05-01", "术后连续三天病程及术者查房", "术后首次病程", "non_compliant" if day_idx >= 3 else "evaluation_window_not_mature", "S02" if day_idx >= 3 else "S06"),
            _outcome("LX0609-06-01-03", "CT/MRI报告审核完整性", "检查报告", "technical_error" if day_idx == 8 else "uncertain", "S07" if day_idx == 8 else "S05"),
        ]
        if day_idx == 8:
            aging_outcomes.append(_outcome("LX0609-02-01-01", "48小时主治医师首次查房", "首次病程记录", "non_compliant", "S02"))
        cases.append(
            {
                "patient_id": "P_AGING",
                "visit_id": "V_AGING",
                "patient_name": "周长龄",
                "inpat_no": "IP004",
                "bed_no": "08",
                "bed_reliable": True,
                "roster_status": "VERIFIED",
                "verified_inpatient": True,
                "is_trial": False,
                "should_qc": True,
                "qc_execution_status": "partial_failed" if day_idx == 8 else "completed",
                "department": "骨科",
                "department_verified": True,
                "attending_doctor": "赵强医生",
                "doctor_verified": True,
                "confirmed_issue_rule_count": sum(1 for o in aging_outcomes if o["business_status_code"] == "S02"),
                "manual_review_rule_count": sum(1 for o in aging_outcomes if o["business_status_code"] == "S05"),
                "not_due_rule_count": sum(1 for o in aging_outcomes if o["business_status_code"] == "S06"),
                "technical_error_rule_count": sum(1 for o in aging_outcomes if o["business_status_code"] == "S07"),
                "confirmed_issue_count": 3 if day_idx == 8 else (2 if day_idx >= 3 else 1),
                "new_issue_count": 1 if day_idx in {3, 8} else 0,
                "persisting_issue_count": 2 if day_idx >= 4 else 1,
                "abnormal_reason": "检查报告规则触发技术异常" if day_idx == 8 else "",
                "rule_outcomes": aging_outcomes,
            }
        )
        # 超过 7 天（first_seen_date = 2026-03-28 -> Day 8 age_days = 11 -> over_7d）
        issues.append(
            {
                "track_id": "tr-aging-over7",
                "patient_id": "P_AGING",
                "visit_id": "V_AGING",
                "patient_name": "周长龄",
                "inpat_no": "IP004",
                "bed_no": "08",
                "department": "骨科",
                "department_verified": True,
                "attending_doctor": "赵强医生",
                "doctor_verified": True,
                "rule_id": "LX0609-04-01-04",
                "rule_name": "术前小结内容不完整",
                "source_document": "术前小结",
                "issue_object_key": "surgery:S01",
                "issue_state": "persisting",
                "business_status_code": "S02",
                "is_reviewable": True,
                "first_seen_date": "2026-03-28",
                "summary_text": "术前小结缺少麻醉风险评估及替代方案。",
                "evidence_excerpt": "术前小结仅记录拟行手术名称。",
                "remediation_suggestion": "请补充术前讨论结论与风险评估。",
            }
        )
        # 4至7天（first_seen_date = 2026-04-03 -> Day 8 age_days = 5 -> days_4_7）
        if day_idx >= 3:
            issues.append(
                {
                    "track_id": "tr-aging-4to7",
                    "patient_id": "P_AGING",
                    "visit_id": "V_AGING",
                    "patient_name": "周长龄",
                    "inpat_no": "IP004",
                    "bed_no": "08",
                    "department": "骨科",
                    "department_verified": True,
                    "attending_doctor": "赵强医生",
                    "doctor_verified": True,
                    "rule_id": "LX0609-04-05-01",
                    "rule_name": "术后连续三天病程及术者查房",
                    "source_document": "术后首次病程",
                    "issue_object_key": "surgery:S01:postop",
                    "issue_state": "new" if day_idx == 3 else "persisting",
                    "business_status_code": "S02",
                    "is_reviewable": day_idx > 3,
                    "first_seen_date": "2026-04-03",
                    "summary_text": "术后第2日缺少术者查房记录。",
                    "evidence_excerpt": "术后连续病程未见主刀医师查房签字。",
                    "remediation_suggestion": "请术者查房后补记病程。",
                }
            )
        # 1天以内（first_seen_date = 2026-04-08 -> Day 8 age_days = 0 -> within_1d）
        if day_idx == 8:
            issues.append(
                {
                    "track_id": "tr-aging-1d",
                    "patient_id": "P_AGING",
                    "visit_id": "V_AGING",
                    "patient_name": "周长龄",
                    "inpat_no": "IP004",
                    "bed_no": "08",
                    "department": "骨科",
                    "department_verified": True,
                    "attending_doctor": "赵强医生",
                    "doctor_verified": True,
                    "rule_id": "LX0609-02-01-01",
                    "rule_name": "48小时主治医师首次查房",
                    "source_document": "首次病程记录",
                    "issue_object_key": "round:aging1d",
                    "issue_state": "new",
                    "business_status_code": "S02",
                    "is_reviewable": False,
                    "first_seen_date": "2026-04-08",
                    "summary_text": "当日新增主治医师查房记录缺项。",
                    "evidence_excerpt": "未检出主治医师查房段落。",
                    "remediation_suggestion": "请当日完成查房并记录。",
                }
            )

        # 病例 5: P_NEW_ADM（Day 3 新入院 -> 心血管内科 / 王芳医生，Day 6 新增 -> Day 8 rectified；另有失败病例）
        if day_idx >= 3:
            is_rect_d8 = day_idx == 8
            cases.append(
                {
                    "patient_id": "P_NEW_ADM",
                    "visit_id": "V_NEW_ADM",
                    "patient_name": "孙新入",
                    "inpat_no": "IP005",
                    "bed_no": "05",
                    "bed_reliable": True,
                    "roster_status": "VERIFIED",
                    "verified_inpatient": True,
                    "is_trial": False,
                    "should_qc": True,
                    "qc_execution_status": "completed",
                    "department": "心血管内科",
                    "department_verified": True,
                    "attending_doctor": "王芳医生",
                    "doctor_verified": True,
                    "compliant_rule_count": 2 if day_idx not in {6, 7} else 1,
                    "confirmed_issue_rule_count": 1 if day_idx in {6, 7} else 0,
                    "confirmed_issue_count": 1 if day_idx in {6, 7} else 0,
                    "new_issue_count": 1 if day_idx == 6 else 0,
                    "persisting_issue_count": 1 if day_idx == 7 else 0,
                    "rectified_issue_count": 1 if is_rect_d8 else 0,
                    "rule_outcomes": [
                        _outcome("LX0609-01-01-01", "24小时内完成入院记录", "入院记录", "non_compliant" if day_idx in {6, 7} else "compliant", "S02" if day_idx in {6, 7} else "S01"),
                        _outcome("LX0609-02-01-01", "48小时主治医师首次查房", "首次病程记录", "compliant", "S01"),
                    ],
                }
            )
            if day_idx in {6, 7, 8}:
                issues.append(
                    {
                        "track_id": "tr-newadm-01",
                        "patient_id": "P_NEW_ADM",
                        "visit_id": "V_NEW_ADM",
                        "patient_name": "孙新入",
                        "inpat_no": "IP005",
                        "bed_no": "05",
                        "department": "心血管内科",
                        "department_verified": True,
                        "attending_doctor": "王芳医生",
                        "doctor_verified": True,
                        "rule_id": "LX0609-01-01-01",
                        "rule_name": "24小时内完成入院记录",
                        "source_document": "入院记录",
                        "issue_object_key": "admission:newadm",
                        "issue_state": "new" if day_idx == 6 else ("persisting" if day_idx == 7 else "rectified"),
                        "business_status_code": "S01" if is_rect_d8 else "S02",
                        "eval_status": "compliant" if is_rect_d8 else "non_compliant",
                        "is_reviewable": day_idx in {7, 8},
                        "first_seen_date": "2026-04-06",
                        "rectified_at": cutoff if is_rect_d8 else None,
                        "summary_text": "入院记录已按要求整改完善。" if is_rect_d8 else "入院记录现病史要点缺失。",
                    }
                )

        # 病例 6: P_FAILED（Day 8 整例执行失败，验证不虚增覆盖率且不拉低问题率）
        if day_idx == 8:
            cases.append(
                {
                    "patient_id": "P_FAILED",
                    "visit_id": "V_FAILED",
                    "patient_name": "赵失败",
                    "inpat_no": "IP006",
                    "bed_no": None,
                    "bed_reliable": False,
                    "roster_status": "VERIFIED",
                    "verified_inpatient": True,
                    "is_trial": False,
                    "should_qc": True,
                    "qc_execution_status": "failed",
                    "department": "呼吸内科",
                    "department_verified": True,
                    "attending_doctor": "李华医生",
                    "doctor_verified": True,
                    "abnormal_reason": "上游文书快照超时",
                    "rule_outcomes": [],
                }
            )

        # 病例 7: P_UNVER（未核实科室与医生归属，验证口径 #11 单列且不入正式排名）
        cases.append(
            {
                "patient_id": "P_UNVER",
                "visit_id": "V_UNVER",
                "patient_name": "钱未核实",
                "inpat_no": "IP007",
                "bed_no": None,
                "bed_reliable": False,
                "roster_status": "VERIFIED",
                "verified_inpatient": True,
                "is_trial": False,
                "should_qc": True,
                "qc_execution_status": "completed",
                "department": "",
                "department_verified": False,
                "attending_doctor": "",
                "doctor_verified": False,
                "compliant_rule_count": 1,
                "confirmed_issue_rule_count": 1 if day_idx == 8 else 0,
                "confirmed_issue_count": 1 if day_idx == 8 else 0,
                "new_issue_count": 1 if day_idx == 8 else 0,
                "rule_outcomes": [
                    _outcome("LX0609-01-01-01", "24小时内完成入院记录", "入院记录", "non_compliant" if day_idx == 8 else "compliant", "S02" if day_idx == 8 else "S01"),
                    _outcome("LX0609-02-01-01", "48小时主治医师首次查房", "首次病程记录", "compliant", "S01"),
                ],
            }
        )
        if day_idx == 8:
            issues.append(
                {
                    "track_id": "tr-unver-01",
                    "patient_id": "P_UNVER",
                    "visit_id": "V_UNVER",
                    "patient_name": "钱未核实",
                    "inpat_no": "IP007",
                    "department": "",
                    "department_verified": False,
                    "attending_doctor": "",
                    "doctor_verified": False,
                    "rule_id": "LX0609-01-01-01",
                    "rule_name": "24小时内完成入院记录",
                    "source_document": "入院记录",
                    "issue_object_key": "admission:unver",
                    "issue_state": "new",
                    "business_status_code": "S02",
                    "is_reviewable": False,
                    "first_seen_date": "2026-04-08",
                    "summary_text": "未核实科室与医生归属病例发现入院记录缺陷。",
                }
            )

        # 病例 8: P_TRIAL（推定在院试评 is_trial=True，验证口径 #12 严格隔离于正式统计与排名）
        cases.append(
            {
                "patient_id": "P_TRIAL",
                "visit_id": "V_TRIAL",
                "patient_name": "吴试评",
                "inpat_no": "IP_TRIAL",
                "bed_no": None,
                "bed_reliable": False,
                "roster_status": "HIGH",
                "verified_inpatient": False,
                "is_trial": True,
                "should_qc": True,
                "qc_execution_status": "completed",
                "department": "心血管内科",
                "department_verified": True,
                "attending_doctor": "张明医生",
                "doctor_verified": True,
                "confirmed_issue_rule_count": 1,
                "confirmed_issue_count": 1,
                "new_issue_count": 1 if day_idx == 1 else 0,
                "persisting_issue_count": 1 if day_idx > 1 else 0,
                "rule_outcomes": [
                    _outcome("LX0609-01-02-01", "8小时首次病程记录", "首次病程记录", "non_compliant", "S02"),
                ],
            }
        )
        issues.append(
            {
                "track_id": "tr-trial-01",
                "patient_id": "P_TRIAL",
                "visit_id": "V_TRIAL",
                "patient_name": "吴试评",
                "inpat_no": "IP_TRIAL",
                "department": "心血管内科",
                "department_verified": True,
                "attending_doctor": "张明医生",
                "doctor_verified": True,
                "roster_status": "HIGH",
                "is_trial": True,
                "rule_id": "LX0609-01-02-01",
                "rule_name": "8小时首次病程记录",
                "source_document": "首次病程记录",
                "issue_object_key": "first_course:trial",
                "issue_state": "new" if day_idx == 1 else "persisting",
                "business_status_code": "S02",
                "is_reviewable": day_idx > 1,
                "first_seen_date": "2026-04-01",
                "summary_text": "试评病历首次病程超8小时。",
            }
        )

        official_run = tracking.upsert_daily_run(
            run_key=f"scheduled:{SRC}:{INST}:{d}:official",
            source_id=SRC,
            institute_id=INST,
            qc_date=d,
            evaluation_cutoff=cutoff,
            data_cutoff_time=data_cutoff,
            trigger_mode="scheduled",
            batch_job_id=f"job-official-{d}",
            task_status="partial_failed" if day_idx == 8 else "completed",
            is_trial=False,
            summary_payload={"batch_role": "official"},
        )
        snapshots.save_run_snapshots(
            run_id=official_run["id"],
            source_id=SRC,
            institute_id=INST,
            qc_date=d,
            evaluation_cutoff=cutoff,
            data_cutoff_time=data_cutoff,
            batch_role="official",
            is_official_batch=True,
            case_snapshots=cases,
            issue_snapshots=issues,
        )

        # Day 8 再写入一条手动补充复查批次，验证不重复计入当日正式汇总（口径 #10）
        if day_idx == 8:
            manual_run = tracking.upsert_daily_run(
                run_key=f"manual:{SRC}:{INST}:{d}:supp-1",
                source_id=SRC,
                institute_id=INST,
                qc_date=d,
                evaluation_cutoff=f"{d}T10:30:00+08:00",
                data_cutoff_time=f"{d}T10:30:00+08:00",
                trigger_mode="manual",
                batch_job_id=f"job-manual-{d}",
                task_status="completed",
                summary_payload={"batch_role": "supplemental"},
                created_by="u-qcmgr",
            )
            snapshots.save_run_snapshots(
                run_id=manual_run["id"],
                source_id=SRC,
                institute_id=INST,
                qc_date=d,
                evaluation_cutoff=f"{d}T10:30:00+08:00",
                batch_role="supplemental",
                is_official_batch=False,
                case_snapshots=[cases[0]],
                issue_snapshots=[issues[0]],
            )


def _make_app(sessions, tracking, snapshots, current_user_box: dict[str, Any]) -> FastAPI:
    app = FastAPI()

    async def _auth_dep():
        return current_user_box["user"]

    async def _scope_guard(request: Request, user=Depends(get_current_user)):
        await enforce_doctor_case_access(request, user)

    app.dependency_overrides[get_current_user] = _auth_dep
    app.state.running_qc_tracking_service = tracking
    app.state.running_qc_snapshot_store = snapshots
    app.state.running_qc_analytics_service = RunningQCAnalyticsService(
        sessions, tracking_service=tracking, snapshot_store=snapshots
    )
    app.include_router(workspace_router.router, dependencies=[Depends(_scope_guard)])
    app.include_router(analytics_router.router, dependencies=[Depends(_scope_guard)])
    return app


def test_alembic_071_upgrade_and_downgrade_on_sqlite(monkeypatch):
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/20261229_000071_running_qc_analytics_snapshots.py"
    )
    spec = importlib.util.spec_from_file_location("migration_071_running_qc_snaps", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "20261229_000071"
    assert module.down_revision == "20261229_000070"

    monkeypatch.setenv("DB_SCHEMA_MODE", "single")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        tables = set(sa.inspect(conn).get_table_names())
        assert {
            "running_qc_daily_case_snapshots",
            "running_qc_daily_issue_snapshots",
        } <= tables
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        after = set(sa.inspect(conn).get_table_names())
        assert "running_qc_daily_case_snapshots" not in after
        assert "running_qc_daily_issue_snapshots" not in after


def test_8day_analytics_all_13_invariants_excel_and_rbac(monkeypatch):
    engine, sessions = _build_env()
    monkeypatch.setattr("app.database.connection.SessionLocal", sessions)
    monkeypatch.setattr("app.services.doctor_case_scope.SessionLocal", sessions)

    tracking = RunningQCTrackingService(sessions)
    snapshots = RunningQCAnalyticsSnapshotStore(sessions)
    _seed_8day_synthetic_dataset(tracking, snapshots)

    user_box = {
        "user": {
            "id": "u-qcmgr",
            "username": "syn_qcmgr",
            "institute_id": INST,
            "roles": ["qc_manager"],
        }
    }
    app = _make_app(sessions, tracking, snapshots, user_box)
    client = TestClient(app)

    # 1. 默认定位最近一次凌晨自动质控日 2026-04-08（不重复计入同日 retry 与 manual 批次！）
    res = client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC})
    assert res.status_code == 200
    dash = res.json()["data"]
    assert dash["scope"]["anchor_date"] == "2026-04-08"
    assert dash["scope"]["cohort_mode"] == "formal"

    # 独立复算 2026-04-08 正式队列（6 份正式病例：P_REC, P_TRANS, P_AGING, P_NEW_ADM, P_FAILED, P_UNVER；P_TRIAL 严格隔离）
    ov = dash["overview"]
    assert dash["trial_isolation"]["formal_case_count"] == 6
    assert dash["trial_isolation"]["trial_case_count"] == 1
    assert ov["inpatient_cases"] == 6
    assert ov["should_qc_cases"] == 6
    assert ov["completed_cases"] == 4  # P_REC, P_TRANS, P_NEW_ADM, P_UNVER
    assert ov["partial_completed_cases"] == 1  # P_AGING
    assert ov["failed_cases"] == 1  # P_FAILED
    assert ov["effective_evaluated_cases"] == 5  # completed + partial_failed
    assert ov["qc_coverage_rate"] == round(4 / 6, 4)  # 口径 #5：不含部分完成与失败
    assert ov["confirmed_issue_cases"] == 3  # P_REC, P_AGING, P_UNVER
    assert ov["confirmed_issue_case_rate"] == round(3 / 5, 4)  # 口径 #5：失败病历不纳入分母
    assert ov["confirmed_issue_total"] == 5  # P_REC(1) + P_AGING(3) + P_UNVER(1)
    assert ov["today_new_issues"] == 2  # P_AGING(1d) + P_UNVER
    assert ov["persisting_issues"] == 3  # P_REC(day5 ep) + P_AGING(over7) + P_AGING(4to7)
    assert ov["today_rectified_issues"] == 1  # P_NEW_ADM
    assert ov["reviewable_issues"] == 4  # 1 rectified + 3 persisting
    assert ov["rectification_rate"] == round(1 / 4, 4)  # 口径 #9：绝非 1/5
    assert ov["yesterday_comparison"]["has_baseline"] is True
    assert ov["yesterday_comparison"]["baseline_date"] == "2026-04-07"

    # 2. 整改时长 4 档分桶独立复算（Day 8 未整改 S02 = 5 项）
    buckets = {b["bucket"]: b["issue_count"] for b in dash["aging"]["buckets"]}
    assert buckets == {
        "within_1d": 2,  # P_AGING(0d) + P_UNVER(0d)
        "days_2_3": 1,   # P_REC(2026-04-05 -> 3d)
        "days_4_7": 1,   # P_AGING(2026-04-03 -> 5d)
        "over_7d": 1,    # P_AGING(2026-03-28 -> 11d)
    }

    # 3. 口径 #11：未核实科室与医生归属单列，不进入正式排名
    dept_names = [d["department"] for d in dash["departments"]]
    assert set(dept_names) == {"心血管内科", "呼吸内科", "骨科"}
    assert [d["rank"] for d in dash["departments"]] == [1, 2, 3]
    assert dash["unverified_department"] is not None
    assert dash["unverified_department"]["rank"] is None
    assert dash["unverified_department"]["qc_cases"] == 1
    assert dash["unverified_doctor"] is not None
    assert dash["unverified_doctor"]["rank"] is None

    # 4. 口径 #2：历史统计可追溯——查询 Day 2（2026-04-02），P_TRANS 仍归属 心血管内科/张明医生，不被 Day 4 转科覆盖！
    d2_res = client.get(
        "/api/v1/qc/running/analytics/dashboard",
        params={"source_id": SRC, "preset": "date", "qc_date": "2026-04-02"},
    )
    assert d2_res.status_code == 200
    d2 = d2_res.json()["data"]
    d2_depts = {r["department"]: r for r in d2["departments"]}
    assert d2_depts["心血管内科"]["qc_cases"] == 2  # P_REC + P_TRANS
    assert d2_depts["呼吸内科"]["qc_cases"] == 1    # 仅 P_DISCH
    # 口径 #6：Day 2 持续缺陷不重复计新增
    assert d2["overview"]["today_new_issues"] == 0
    assert d2["overview"]["persisting_issues"] == 4

    # 5. 口径 #8：Day 3 出院（P_DISCH）与 Day 4 转科（P_TRANS）均计入暂无法复核，绝不计为已整改
    d3_res = client.get(
        "/api/v1/qc/running/analytics/dashboard",
        params={"source_id": SRC, "preset": "date", "qc_date": "2026-04-03"},
    ).json()["data"]
    assert d3_res["overview"]["today_rectified_issues"] == 1  # 仅 P_REC 明确合规
    assert d3_res["overview"]["unverifiable_issues"] == 1
    assert d3_res["overview"]["unverifiable_by_cause"]["discharged"] == 1

    d4_res = client.get(
        "/api/v1/qc/running/analytics/dashboard",
        params={"source_id": SRC, "preset": "date", "qc_date": "2026-04-04"},
    ).json()["data"]
    assert d4_res["overview"]["today_rectified_issues"] == 0
    assert d4_res["overview"]["unverifiable_issues"] == 1
    assert d4_res["overview"]["unverifiable_by_cause"]["transferred"] == 1

    # 6. 口径 #7：近 7 天区间统计严格区分 每日存量 / 区间新增 / 区间去重问题数 / 区间整改数
    r7_res = client.get(
        "/api/v1/qc/running/analytics/dashboard",
        params={"source_id": SRC, "preset": "7d"},
    ).json()["data"]
    assert r7_res["scope"]["start_date"] == "2026-04-02"
    assert r7_res["scope"]["end_date"] == "2026-04-08"
    rs = r7_res["overview"]["range_summary"]
    assert rs["daily_stock_open_issues"] == 5
    # 区间内新增唯一期次：Day3 tr-aging-4to7, Day5 tr-rec-01(recur), Day6 tr-newadm-01, Day8 tr-aging-1d, Day8 tr-unver-01 = 5
    assert rs["range_new_issues"] == 5
    # 区间去重确定问题期次：上述 5 个 + 延续自 Day1 的 tr-rec-01(04-01), tr-trans-01, tr-disch-01, tr-aging-over7(03-28) = 9
    assert rs["range_dedup_issues"] == 9
    # 区间整改期次：tr-rec-01(04-01) + tr-newadm-01(04-06) = 2
    assert rs["range_rectified_issues"] == 2
    # 区间暂无法复核期次：tr-disch-01 + tr-trans-01 = 2
    assert rs["range_unverifiable_issues"] == 2

    # 7. 口径 #12：推定在院试评隔离视图
    trial_res = client.get(
        "/api/v1/qc/running/analytics/dashboard",
        params={"source_id": SRC, "cohort_mode": "trial"},
    ).json()["data"]
    assert trial_res["overview"]["inpatient_cases"] == 1
    assert trial_res["overview"]["confirmed_issue_total"] == 1
    assert all(r["rule_id"] != "LX0609-08-01-01" for r in dash["rules"])  # 口径 #13 终末规则零混入

    # 8. 下钻明细与 8-Sheet Excel 导出逐表一致性验证
    drill_over7 = client.get(
        "/api/v1/qc/running/analytics/drilldown",
        params={"source_id": SRC, "issue_state": "open", "aging_bucket": "over_7d"},
    ).json()["data"]
    assert drill_over7["total"] == 1
    assert drill_over7["items"][0]["visit_id"] == "V_AGING"
    assert "术前小结" in drill_over7["items"][0]["evidence_excerpt"]
    assert "风险评估" in drill_over7["items"][0]["remediation_suggestion"]

    export_resp = client.get("/api/v1/qc/running/analytics/export", params={"source_id": SRC})
    assert export_resp.status_code == 200
    assert "spreadsheetml" in export_resp.headers["content-type"]
    wb = load_workbook(BytesIO(export_resp.content))
    assert tuple(wb.sheetnames) == RUNNING_QC_EXCEL_SHEET_NAMES
    # 核对 Sheet 1 关键指标与 API 100% 一致
    s1 = {row[0]: row[1] for row in wb["全院汇总"].iter_rows(min_row=2, values_only=True) if row[0]}
    assert s1["在院病历数"] == ov["inpatient_cases"]
    assert s1["确定问题总数（锚点日存量）"] == ov["confirmed_issue_total"]
    assert s1["今日新增问题"] == ov["today_new_issues"]
    assert s1["持续未整改问题"] == ov["persisting_issues"]
    assert s1["今日已整改问题"] == ov["today_rectified_issues"]
    # 核对 Sheet 2 科室行数（3 核实 + 1 未核实）
    assert wb["科室统计"].max_row == 1 + 3 + 1
    # 核对明细 Sheet 行数与 API 精确一致
    assert wb["新增问题明细"].max_row == 1 + ov["today_new_issues"]
    assert wb["持续未整改明细"].max_row == 1 + ov["persisting_issues"]
    assert wb["已整改问题明细"].max_row == 1 + ov["today_rectified_issues"]
    # 核对 Sheet 8 包含失败病历与部分完成病历
    s8_text = "\n".join(str(row) for row in wb["质控未完成及数据异常汇总"].iter_rows(values_only=True))
    assert "IP006" in s8_text and "IP004" in s8_text

    # 9. 任务记录页签：验证 Day 8 三条运行记录明确标示版本关系与防重口径
    tasks_res = client.get("/api/v1/qc/running/tasks", params={"source_id": SRC}).json()["data"]
    d8_tasks = [t for t in tasks_res["items"] if t["qc_date"] == "2026-04-08"]
    assert len(d8_tasks) == 3
    assert sum(1 for t in d8_tasks if t["included_in_official_stats"]) == 1
    assert {t["batch_role"] for t in d8_tasks} == {"official", "supplemental", "retry"}

    # 10. RBAC 权限矩阵验证（科主任 / 科质控 / 普通医生）
    user_box["user"] = {
        "id": "u-director",
        "username": "syn_director",
        "institute_id": INST,
        "department": "心血管内科",
        "roles": ["dept_director"],
    }
    dir_dash = client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC})
    assert dir_dash.status_code == 200
    assert [d["department"] for d in dir_dash.json()["data"]["departments"]] == ["心血管内科"]
    assert dir_dash.json()["data"]["unverified_department"] is None
    # 跨科室访问 dashboard / drilldown / export 均必须 403
    assert client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC, "department": "骨科"}).status_code == 403
    assert client.get("/api/v1/qc/running/analytics/drilldown", params={"source_id": SRC, "department": "骨科"}).status_code == 403
    assert client.get("/api/v1/qc/running/analytics/export", params={"source_id": SRC, "department": "骨科"}).status_code == 403

    with sessions.begin() as sess:
        sess.add(
            MedicalRecordFrontpage(
                institute_id=INST,
                patient_id="P_REC",
                visit_id="V_REC",
                discharge_dept_name="心血管内科",
                attending_physician_sign="张明医生",
            )
        )

    user_box["user"] = {
        "id": "u-doc-zm",
        "username": "syn_doc_zm",
        "institute_id": INST,
        "department": "心血管内科",
        "display_name": "张明医生",
        "roles": ["doctor"],
    }
    doc_dash = client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC})
    assert doc_dash.status_code == 200
    doc_data = doc_dash.json()["data"]
    assert doc_data["overview"]["inpatient_cases"] == 1  # Day 8 仅本人权威授权名下 P_REC
    assert doc_data["overview"]["failed_cases"] == 0
    assert doc_data["overview"]["unverifiable_issues"] == 0
    assert client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC, "doctor": "王芳医生"}).status_code == 403
    assert client.get("/api/v1/qc/running/analytics/export", params={"source_id": SRC, "doctor": "王芳医生"}).status_code == 403
    doc_export = client.get("/api/v1/qc/running/analytics/export", params={"source_id": SRC})
    assert doc_export.status_code == 200
    doc_wb = load_workbook(BytesIO(doc_export.content))
    assert "受限视角说明" in str(list(doc_wb["质控未完成及数据异常汇总"].iter_rows(values_only=True)))

    # S1 越权回归：即便未授权病历 V_AGING 的主管医生与科室与张明医生同名同科，也绝不得出现在看板、下钻及 Excel
    with sessions.begin() as sess:
        for tbl in snapshots._tables(sess):
            sess.execute(
                tbl.update()
                .where(tbl.c.visit_id == "V_AGING")
                .values(attending_doctor="张明医生", department="心血管内科")
            )
    doc_dash_after = client.get("/api/v1/qc/running/analytics/dashboard", params={"source_id": SRC}).json()["data"]
    assert doc_dash_after["overview"]["inpatient_cases"] == 1
    doc_drill_after = client.get(
        "/api/v1/qc/running/analytics/drilldown",
        params={"source_id": SRC, "issue_state": "open"},
    ).json()["data"]
    assert all(item.get("visit_id") != "V_AGING" for item in doc_drill_after["items"])
    doc_wb_after = load_workbook(BytesIO(client.get("/api/v1/qc/running/analytics/export", params={"source_id": SRC}).content))
    for sheet in doc_wb_after:
        for row in sheet.iter_rows(values_only=True):
            assert "V_AGING" not in str(row) and "IP004" not in str(row)

"""运行病历质控每日统计冻结快照表（病例级与问题级不可变历史快照，兼容 PG qc schema 与 SQLite）。

Revision ID: 20261229_000071
Revises: 20261229_000070
Create Date: 2026-12-29
"""

import os
from alembic import op
import sqlalchemy as sa


revision = "20261229_000071"
down_revision = "20261229_000070"
branch_labels = None
depends_on = None


def _resolve_schema(bind) -> str | None:
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect != "postgresql":
        return None
    mode = os.getenv("DB_SCHEMA_MODE", "split").strip().lower()
    return "qc" if mode != "single" else None


def upgrade() -> None:
    bind = op.get_bind()
    schema = _resolve_schema(bind)
    if schema == "qc":
        op.execute(sa.schema.CreateSchema("qc", if_not_exists=True))

    op.create_table(
        "running_qc_daily_case_snapshots",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("institute_id", sa.String(128), nullable=False),
        sa.Column("qc_date", sa.String(10), nullable=False),
        sa.Column("evaluation_cutoff", sa.String(32), nullable=False),
        sa.Column("data_cutoff_time", sa.String(32), nullable=True),
        sa.Column("batch_role", sa.String(24), nullable=False, server_default="official"),
        sa.Column("is_official_batch", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("supersedes_run_id", sa.String(64), nullable=True),
        sa.Column("patient_id", sa.String(128), nullable=False),
        sa.Column("visit_id", sa.String(128), nullable=False),
        sa.Column("patient_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("inpat_no", sa.String(128), nullable=False, server_default=""),
        sa.Column("bed_no", sa.String(64), nullable=True),
        sa.Column("bed_reliable", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("roster_status", sa.String(24), nullable=False, server_default="VERIFIED"),
        sa.Column("verified_inpatient", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("is_trial", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("should_qc", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("qc_execution_status", sa.String(24), nullable=False, server_default="completed"),
        sa.Column("department", sa.String(128), nullable=False, server_default=""),
        sa.Column("department_verified", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("attending_doctor", sa.String(128), nullable=False, server_default=""),
        sa.Column("doctor_verified", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("admission_date", sa.String(10), nullable=True),
        sa.Column("los_days", sa.Integer, nullable=True),
        sa.Column("applicable_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("evaluated_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("compliant_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("confirmed_issue_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("not_applicable_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("data_gap_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("manual_review_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("not_due_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("technical_error_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("not_executed_rule_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("confirmed_issue_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("new_issue_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("persisting_issue_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("rectified_issue_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("unverifiable_issue_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("abnormal_reason", sa.String(256), nullable=False, server_default=""),
        sa.Column("rule_outcomes_json", sa.Text, nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint(
            "run_id",
            "institute_id",
            "patient_id",
            "visit_id",
            name="uq_running_qc_daily_case_snap",
        ),
        schema=schema,
    )
    op.create_index(
        "ix_running_qc_case_snaps_scope_date",
        "running_qc_daily_case_snapshots",
        ["source_id", "institute_id", "qc_date", "is_trial"],
        schema=schema,
    )
    op.create_index(
        "ix_running_qc_case_snaps_run",
        "running_qc_daily_case_snapshots",
        ["run_id"],
        schema=schema,
    )

    op.create_table(
        "running_qc_daily_issue_snapshots",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("track_id", sa.String(64), nullable=False),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("institute_id", sa.String(128), nullable=False),
        sa.Column("qc_date", sa.String(10), nullable=False),
        sa.Column("evaluation_cutoff", sa.String(32), nullable=False),
        sa.Column("is_official_batch", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("patient_id", sa.String(128), nullable=False),
        sa.Column("visit_id", sa.String(128), nullable=False),
        sa.Column("patient_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("inpat_no", sa.String(128), nullable=False, server_default=""),
        sa.Column("bed_no", sa.String(64), nullable=True),
        sa.Column("department", sa.String(128), nullable=False, server_default=""),
        sa.Column("department_verified", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("attending_doctor", sa.String(128), nullable=False, server_default=""),
        sa.Column("doctor_verified", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("roster_status", sa.String(24), nullable=False, server_default="VERIFIED"),
        sa.Column("is_trial", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("rule_id", sa.String(64), nullable=False),
        sa.Column("rule_name", sa.String(256), nullable=False, server_default=""),
        sa.Column("source_document", sa.String(128), nullable=False, server_default=""),
        sa.Column("issue_object_key", sa.String(256), nullable=False, server_default="case_singleton"),
        sa.Column("issue_state", sa.String(24), nullable=False),
        sa.Column("previous_state", sa.String(24), nullable=False, server_default=""),
        sa.Column("business_status_code", sa.String(16), nullable=False, server_default="S02"),
        sa.Column("eval_status", sa.String(32), nullable=False, server_default="non_compliant"),
        sa.Column("reason_code", sa.String(128), nullable=False, server_default=""),
        sa.Column("is_reviewable", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("unverifiable_cause", sa.String(48), nullable=False, server_default=""),
        sa.Column("first_seen_date", sa.String(10), nullable=False),
        sa.Column("first_seen_at", sa.String(32), nullable=False, server_default=""),
        sa.Column("rectified_at", sa.String(32), nullable=True),
        sa.Column("age_days", sa.Integer, nullable=False, server_default="0"),
        sa.Column("consecutive_days", sa.Integer, nullable=False, server_default="1"),
        sa.Column("historical_timeliness_defect", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("missing_doc_resolved", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("summary_text", sa.Text, nullable=False, server_default=""),
        sa.Column("evidence_excerpt", sa.Text, nullable=False, server_default=""),
        sa.Column("remediation_suggestion", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint(
            "run_id",
            "track_id",
            name="uq_running_qc_daily_issue_snap",
        ),
        schema=schema,
    )
    op.create_index(
        "ix_running_qc_issue_snaps_scope_date",
        "running_qc_daily_issue_snapshots",
        ["source_id", "institute_id", "qc_date", "is_trial", "issue_state"],
        schema=schema,
    )
    op.create_index(
        "ix_running_qc_issue_snaps_run",
        "running_qc_daily_issue_snapshots",
        ["run_id"],
        schema=schema,
    )


def downgrade() -> None:
    bind = op.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    insp = sa.inspect(bind)
    schemas = ("qc", None) if dialect == "postgresql" else (None,)
    for sch in schemas:
        if insp.has_table("running_qc_daily_issue_snapshots", schema=sch):
            op.drop_table("running_qc_daily_issue_snapshots", schema=sch)
        if insp.has_table("running_qc_daily_case_snapshots", schema=sch):
            op.drop_table("running_qc_daily_case_snapshots", schema=sch)

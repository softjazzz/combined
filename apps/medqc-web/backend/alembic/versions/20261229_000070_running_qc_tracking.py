"""运行病历质控跨日整改追踪与每日运行账本表（独立增量表，兼容 PG qc schema 与 SQLite）。

Revision ID: 20261229_000070
Revises: 20261228_000069
Create Date: 2026-12-29
"""

import os
from alembic import op
import sqlalchemy as sa


revision = "20261229_000070"
down_revision = "20261228_000069"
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
        "running_qc_daily_runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("run_key", sa.String(128), nullable=False),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("institute_id", sa.String(128), nullable=False),
        sa.Column("qc_date", sa.String(10), nullable=False),
        sa.Column("evaluation_cutoff", sa.String(32), nullable=False),
        sa.Column("data_cutoff_time", sa.String(32), nullable=True),
        sa.Column("trigger_mode", sa.String(16), nullable=False, server_default="scheduled"),
        sa.Column("schedule_plan_id", sa.String(64), nullable=True),
        sa.Column("batch_job_id", sa.String(64), nullable=True),
        sa.Column("task_status", sa.String(32), nullable=False, server_default="completed"),
        sa.Column("is_trial", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("rule_set_key", sa.String(100), nullable=False, server_default="luxian_0609_qc_v1"),
        sa.Column("rule_set_version", sa.String(64), nullable=False, server_default=""),
        sa.Column("enrolled_cases", sa.Integer, nullable=False, server_default="0"),
        sa.Column("confirmed_issue_cases", sa.Integer, nullable=False, server_default="0"),
        sa.Column("new_issues", sa.Integer, nullable=False, server_default="0"),
        sa.Column("persisting_issues", sa.Integer, nullable=False, server_default="0"),
        sa.Column("rectified_issues", sa.Integer, nullable=False, server_default="0"),
        sa.Column("unverifiable_issues", sa.Integer, nullable=False, server_default="0"),
        sa.Column("uncompleted_or_abnormal", sa.Integer, nullable=False, server_default="0"),
        sa.Column("data_warnings_json", sa.Text, nullable=False, server_default="[]"),
        sa.Column("summary_json", sa.Text, nullable=False, server_default="{}"),
        sa.Column("created_by", sa.String(64), nullable=True),
        sa.Column("started_at", sa.DateTime, nullable=False),
        sa.Column("finished_at", sa.DateTime, nullable=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("run_key", name="uq_running_qc_daily_runs_run_key"),
        schema=schema,
    )
    op.create_index(
        "ix_running_qc_daily_runs_scope_date",
        "running_qc_daily_runs",
        ["source_id", "institute_id", "qc_date"],
        schema=schema,
    )
    op.create_index(
        "ix_running_qc_daily_runs_batch_job",
        "running_qc_daily_runs",
        ["batch_job_id"],
        schema=schema,
    )

    op.create_table(
        "running_qc_issue_tracks",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("institute_id", sa.String(128), nullable=False),
        sa.Column("patient_id", sa.String(128), nullable=False),
        sa.Column("visit_id", sa.String(128), nullable=False),
        sa.Column("scene", sa.String(16), nullable=False, server_default="running"),
        sa.Column("rule_set_key", sa.String(100), nullable=False, server_default="luxian_0609_qc_v1"),
        sa.Column("rule_id", sa.String(64), nullable=False),
        sa.Column("rule_name", sa.String(256), nullable=False, server_default=""),
        sa.Column("issue_object_key", sa.String(256), nullable=False),
        sa.Column("track_status", sa.String(24), nullable=False, server_default="new"),
        sa.Column("last_eval_status", sa.String(32), nullable=False, server_default="non_compliant"),
        sa.Column("last_business_code", sa.String(16), nullable=False, server_default="S02"),
        sa.Column("last_reason_code", sa.String(128), nullable=False, server_default=""),
        sa.Column("is_trial", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("is_timeliness_rule", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("historical_timeliness_defect", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("missing_doc_resolved", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("deduction_counted_once", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("consecutive_days", sa.Integer, nullable=False, server_default="1"),
        sa.Column("seen_dates_json", sa.Text, nullable=False, server_default="[]"),
        sa.Column("first_seen_date", sa.String(10), nullable=False),
        sa.Column("first_seen_at", sa.String(32), nullable=False),
        sa.Column("last_checked_date", sa.String(10), nullable=False),
        sa.Column("last_checked_at", sa.String(32), nullable=False),
        sa.Column("rectified_at", sa.String(32), nullable=True),
        sa.Column("latest_run_id", sa.String(64), nullable=True),
        sa.Column("latest_job_id", sa.String(64), nullable=True),
        sa.Column("latest_envelope_id", sa.String(64), nullable=True),
        sa.Column("department", sa.String(128), nullable=False, server_default=""),
        sa.Column("attending_doctor", sa.String(128), nullable=False, server_default=""),
        sa.Column("summary_text", sa.Text, nullable=False, server_default=""),
        sa.Column("evidence_json", sa.Text, nullable=False, server_default="{}"),
        sa.Column("history_json", sa.Text, nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint(
            "source_id",
            "institute_id",
            "patient_id",
            "visit_id",
            "scene",
            "rule_set_key",
            "rule_id",
            "issue_object_key",
            name="uq_running_qc_issue_track_key",
        ),
        schema=schema,
    )
    op.create_index(
        "ix_running_qc_tracks_case",
        "running_qc_issue_tracks",
        ["source_id", "institute_id", "patient_id", "visit_id", "scene"],
        schema=schema,
    )
    op.create_index(
        "ix_running_qc_tracks_date_status",
        "running_qc_issue_tracks",
        ["source_id", "institute_id", "last_checked_date", "track_status"],
        schema=schema,
    )


def downgrade() -> None:
    bind = op.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    insp = sa.inspect(bind)
    schemas = ("qc", None) if dialect == "postgresql" else (None,)
    for sch in schemas:
        if insp.has_table("running_qc_issue_tracks", schema=sch):
            op.drop_table("running_qc_issue_tracks", schema=sch)
        if insp.has_table("running_qc_daily_runs", schema=sch):
            op.drop_table("running_qc_daily_runs", schema=sch)

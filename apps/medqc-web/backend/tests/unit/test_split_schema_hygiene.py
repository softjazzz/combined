from __future__ import annotations

import pytest

from app.database.schema_hygiene import (
    BackupSchemaInfo,
    CrossSchemaDuplicate,
    ShadowObject,
    SplitSchemaShadowReport,
    plan_split_schema_cleanup,
    resolve_database_search_path,
    validate_safe_sql_identifier,
)


def test_resolve_database_search_path_normalizes_and_defaults() -> None:
    assert resolve_database_search_path("split", "") == "public,qc,sys,cdm,legacy"
    assert resolve_database_search_path("single", "") == ""
    assert (
        resolve_database_search_path("split", " qc , sys, , cdm, public, legacy ")
        == "qc,sys,cdm,public,legacy"
    )
    assert resolve_database_search_path("single", "public,qc") == "public,qc"


def test_validate_safe_sql_identifier_rejects_injection() -> None:
    assert validate_safe_sql_identifier("legacy_shadow_public_20261206") == "legacy_shadow_public_20261206"
    for bad in ("", "public; DROP TABLE x", "123bad", "foo-bar", "a.b"):
        with pytest.raises(ValueError):
            validate_safe_sql_identifier(bad)


def test_plan_split_schema_cleanup_enforces_zero_data_loss_and_write_guard() -> None:
    report = SplitSchemaShadowReport(
        public_shadow_tables=(
            ShadowObject("public", "custom_qc_batch_jobs", "table", 0, 0, ("qc",)),
            ShadowObject("public", "admission_record", "table", 30, 0, ("cdm",)),
            ShadowObject("public", "actively_written_shadow", "table", 5, 12, ("qc",)),
        ),
        public_shadow_views=(
            ShadowObject("public", "v_qc_task_progress", "view", 0, 0, ("qc",)),
        ),
        split_cross_duplicates=(
            CrossSchemaDuplicate("ai_frontpage_snapshot", {"cdm": 0, "qc": 1}),
            CrossSchemaDuplicate("nonempty_both", {"cdm": 5, "qc": 2}),
        ),
        backup_schemas=(
            BackupSchemaInfo("legacy_refresh_public_20261107", {"bundle_refresh_jobs": 0}),
            BackupSchemaInfo("medqc_pre062_20261102t062911z", {"frontpage_qc_runs": 1}),
        ),
    )

    plan = plan_split_schema_cleanup(
        report,
        archive_schema="legacy_shadow_public_20261206",
        include_empty_backup_schemas=True,
    )
    assert plan.drop_public_shadow_views == ("v_qc_task_progress",)
    assert plan.drop_empty_public_shadow_tables == ("custom_qc_batch_jobs",)
    assert plan.archive_nonempty_public_shadow_tables == ("admission_record",)
    assert plan.skipped_written_public_shadow_tables == ("actively_written_shadow",)
    assert plan.drop_empty_cdm_duplicates_of_qc == ("ai_frontpage_snapshot",)
    assert plan.skipped_cross_duplicates == ("nonempty_both",)
    assert plan.drop_empty_backup_schemas == ("legacy_refresh_public_20261107",)
    assert plan.kept_nonempty_backup_schemas == ("medqc_pre062_20261102t062911z",)

    # Without opt-in, even empty backup schemas are kept
    conservative = plan_split_schema_cleanup(
        report,
        archive_schema="legacy_shadow_public_20261206",
        include_empty_backup_schemas=False,
    )
    assert conservative.drop_empty_backup_schemas == ()
    assert set(conservative.kept_nonempty_backup_schemas) == {
        "legacy_refresh_public_20261107",
        "medqc_pre062_20261102t062911z",
    }

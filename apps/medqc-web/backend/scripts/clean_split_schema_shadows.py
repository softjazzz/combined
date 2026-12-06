"""Zero-data-loss cleanup script for split-schema shadow tables and duplicate views.

Usage:
  python scripts/clean_split_schema_shadows.py --dry-run
  python scripts/clean_split_schema_shadows.py --apply [--archive-schema legacy_shadow_public_20261206]
  python scripts/clean_split_schema_shadows.py --apply --drop-empty-backup-schemas

Safety guarantees:
  - Legitimate public-only tables (e.g. *_record_bundle, *_domain_bundle,
    alembic_version, user_llm_configs) are NEVER touched.
  - Non-empty shadow tables in public (with writes=0) are NEVER dropped; they are
    moved out of search_path into an archive schema via ``ALTER TABLE ... SET SCHEMA``.
  - Shadow tables in public with recent writes > 0 are skipped for manual inspection.
  - Empty shadow tables in public and empty cdm duplicates of qc tables are re-verified
    to have COUNT(*) = 0 inside the transaction before DROP TABLE.
  - Non-empty backup schemas are NEVER dropped.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text

from app.database.connection import DB_SCHEMA_MODE, engine
from app.database.schema_hygiene import (
    inspect_split_schema_hygiene,
    plan_split_schema_cleanup,
    validate_safe_sql_identifier,
)


def main() -> int:
    default_archive = "legacy_shadow_public_" + datetime.now(timezone.utc).strftime("%Y%m%d")
    parser = argparse.ArgumentParser(description="Safely eliminate split-schema shadow duplicates.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Inspect shadow objects and print plan only.")
    mode.add_argument("--apply", action="store_true", help="Execute the zero-data-loss cleanup plan.")
    parser.add_argument("--archive-schema", default=default_archive, help=f"Archive schema for non-empty public shadow tables (default: {default_archive}).")
    parser.add_argument("--drop-empty-backup-schemas", action="store_true", help="Also drop legacy_refresh_*/medqc_pre* schemas whose tables all have 0 rows.")
    args = parser.parse_args()

    if engine is None:
        raise RuntimeError("DATABASE_URL is not configured")
    if DB_SCHEMA_MODE != "split":
        raise RuntimeError(f"Refusing to run split-schema shadow cleanup when DB_SCHEMA_MODE={DB_SCHEMA_MODE!r}")

    archive_schema = validate_safe_sql_identifier(args.archive_schema)

    with engine.connect() as conn:
        report = inspect_split_schema_hygiene(conn)
    plan = plan_split_schema_cleanup(
        report,
        archive_schema=archive_schema,
        include_empty_backup_schemas=args.drop_empty_backup_schemas,
    )

    print(f"[{'dry-run' if args.dry_run else 'plan'}] split-schema shadow audit:")
    print(f"  drop_public_shadow_views ({len(plan.drop_public_shadow_views)}): {list(plan.drop_public_shadow_views)}")
    print(f"  drop_empty_public_shadow_tables ({len(plan.drop_empty_public_shadow_tables)})")
    print(f"  archive_nonempty_public_shadow_tables ({len(plan.archive_nonempty_public_shadow_tables)}) -> {plan.archive_schema}")
    print(f"  skipped_written_public_shadow_tables ({len(plan.skipped_written_public_shadow_tables)}): {list(plan.skipped_written_public_shadow_tables)}")
    print(f"  drop_empty_cdm_duplicates_of_qc ({len(plan.drop_empty_cdm_duplicates_of_qc)}): {list(plan.drop_empty_cdm_duplicates_of_qc)}")
    print(f"  skipped_cross_duplicates ({len(plan.skipped_cross_duplicates)}): {list(plan.skipped_cross_duplicates)}")
    print(f"  drop_empty_backup_schemas ({len(plan.drop_empty_backup_schemas)}): {list(plan.drop_empty_backup_schemas)}")
    print(f"  kept_nonempty_backup_schemas ({len(plan.kept_nonempty_backup_schemas)}): {list(plan.kept_nonempty_backup_schemas)}")

    if args.dry_run:
        return 0

    with engine.begin() as conn:
        # 1. Drop broken shadow views in public (authoritative view already exists in qc/sys/cdm)
        for view_name in plan.drop_public_shadow_views:
            safe_v = validate_safe_sql_identifier(view_name)
            conn.execute(text(f'DROP VIEW IF EXISTS public."{safe_v}"'))

        # 2. Drop 0-row shadow tables in public in a single multi-table DROP TABLE
        #    (no CASCADE): resolves internal FKs among the verified empty set while
        #    still refusing if any external table depends on them.
        if plan.drop_empty_public_shadow_tables:
            verified_public: list[str] = []
            for tbl_name in plan.drop_empty_public_shadow_tables:
                safe_t = validate_safe_sql_identifier(tbl_name)
                cnt = int(conn.execute(text(f'SELECT COUNT(*) FROM public."{safe_t}"')).scalar() or 0)
                if cnt != 0:
                    raise RuntimeError(f"Refusing to drop non-empty table public.{safe_t} (rows={cnt})")
                verified_public.append(f'public."{safe_t}"')
            conn.execute(text("DROP TABLE " + ", ".join(verified_public)))

        # 3. Move non-empty shadow tables in public out of search_path into archive schema
        if plan.archive_nonempty_public_shadow_tables:
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{archive_schema}"'))
            for tbl_name in plan.archive_nonempty_public_shadow_tables:
                safe_t = validate_safe_sql_identifier(tbl_name)
                conn.execute(text(f'ALTER TABLE public."{safe_t}" SET SCHEMA "{archive_schema}"'))

        # 4. Drop 0-row cdm duplicates of qc tables (re-verify COUNT(*) = 0 in transaction)
        if plan.drop_empty_cdm_duplicates_of_qc:
            verified_cdm: list[str] = []
            for tbl_name in plan.drop_empty_cdm_duplicates_of_qc:
                safe_t = validate_safe_sql_identifier(tbl_name)
                cnt = int(conn.execute(text(f'SELECT COUNT(*) FROM cdm."{safe_t}"')).scalar() or 0)
                if cnt != 0:
                    raise RuntimeError(f"Refusing to drop non-empty table cdm.{safe_t} (rows={cnt})")
                verified_cdm.append(f'cdm."{safe_t}"')
            conn.execute(text("DROP TABLE " + ", ".join(verified_cdm)))

        # 5. Drop completely empty backup schemas when requested
        for sch_name in plan.drop_empty_backup_schemas:
            safe_s = validate_safe_sql_identifier(sch_name)
            tbls = [
                str(r[0])
                for r in conn.execute(
                    text(
                        """
                        SELECT c.relname FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE c.relkind = 'r' AND n.nspname = :s
                        """
                    ),
                    {"s": safe_s},
                ).all()
            ]
            for t in tbls:
                safe_t = validate_safe_sql_identifier(t)
                cnt = int(conn.execute(text(f'SELECT COUNT(*) FROM "{safe_s}"."{safe_t}"')).scalar() or 0)
                if cnt != 0:
                    raise RuntimeError(f"Refusing to drop non-empty backup schema {safe_s}.{safe_t} (rows={cnt})")
            conn.execute(text(f'DROP SCHEMA "{safe_s}" CASCADE'))

    with engine.connect() as conn:
        after = inspect_split_schema_hygiene(conn)
    print(
        f"[applied] remaining_conflicts: public_shadow_tables={len(after.public_shadow_tables)} "
        f"public_shadow_views={len(after.public_shadow_views)} "
        f"split_cross_duplicates={len(after.split_cross_duplicates)}"
    )
    if after.has_conflicts and not (
        plan.skipped_written_public_shadow_tables or plan.skipped_cross_duplicates
    ):
        raise RuntimeError("Unexpected remaining split-schema shadow conflicts after cleanup")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

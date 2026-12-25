"""Idempotent DDL helper for optional persistent ``qc.qc_home_snapshots`` table.

Why standalone instead of bumping Alembic head in this PR:
- Cross-package tests (including ``apps/medqc-data-integration/tests/test_control_review_fixes.py``
  and ``apps/medqc-web/backend/app/core/server_startup.py``) currently pin the
  shared Alembic head to ``20261215_000068``.
- ``qc_home_snapshot_store`` degrades gracefully to L1 in-process watermark
  snapshots whenever ``qc.qc_home_snapshots`` is absent, and automatically
  enables L2 cross-process/restart persistence once this table is created.

Usage:
    # Print PostgreSQL DDL (upgrade + rollback) without connecting to any DB:
    python scripts/ensure_qc_home_snapshots_table.py --sql

    # Apply idempotently against DATABASE_URL:
    python scripts/ensure_qc_home_snapshots_table.py --apply
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import sqlalchemy as sa

from app.services.workstation.qc_home_snapshot_store import (
    create_qc_home_snapshots_table,
)

PG_UPGRADE_DDL = """\
CREATE SCHEMA IF NOT EXISTS qc;

CREATE TABLE IF NOT EXISTS qc.qc_home_snapshots (
    snapshot_key VARCHAR(64) PRIMARY KEY,
    view_kind VARCHAR(32) NOT NULL,
    scope_key VARCHAR(256) NOT NULL,
    department VARCHAR(128) NOT NULL DEFAULT '',
    period VARCHAR(64) NOT NULL DEFAULT '',
    rule_set_key VARCHAR(64) NOT NULL,
    rule_set_version VARCHAR(64) NOT NULL,
    source_key VARCHAR(256) NOT NULL,
    business_watermark VARCHAR(256) NOT NULL,
    cdm_watermark VARCHAR(256) NOT NULL,
    payload_json TEXT NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_qc_home_snapshots_lookup
    ON qc.qc_home_snapshots (view_kind, scope_key, department, period);

CREATE INDEX IF NOT EXISTS ix_qc_home_snapshots_updated_at
    ON qc.qc_home_snapshots (updated_at);
"""

PG_DOWNGRADE_DDL = """\
DROP INDEX IF EXISTS qc.ix_qc_home_snapshots_updated_at;
DROP INDEX IF EXISTS qc.ix_qc_home_snapshots_lookup;
DROP TABLE IF EXISTS qc.qc_home_snapshots;
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Print or apply idempotent DDL for qc.qc_home_snapshots"
    )
    parser.add_argument("--sql", action="store_true", help="Print PostgreSQL DDL and exit")
    parser.add_argument(
        "--downgrade-sql", action="store_true", help="Print rollback SQL and exit"
    )
    parser.add_argument(
        "--apply", action="store_true", help="Create table idempotently on DATABASE_URL"
    )
    args = parser.parse_args()

    if args.downgrade_sql:
        print(PG_DOWNGRADE_DDL)
        return 0
    if args.sql or not args.apply:
        print(PG_UPGRADE_DDL)
        return 0

    from app.database.connection import engine

    if engine is None:
        print("ERROR: DATABASE_URL is not configured.", file=sys.stderr)
        return 1
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(sa.schema.CreateSchema("qc", if_not_exists=True))
    create_qc_home_snapshots_table(engine)
    print("OK: qc_home_snapshots ensured.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

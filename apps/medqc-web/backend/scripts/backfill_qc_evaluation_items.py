"""Idempotent historical backfill utility for qc.qc_evaluation_items.

Usage:
  python scripts/backfill_qc_evaluation_items.py --dry-run
  python scripts/backfill_qc_evaluation_items.py --apply [--batch-size 50] [--force]
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from typing import Any, List

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database.connection import engine
from app.services.custom_qc_workspace_service import is_sample_validation_batch_job
from app.services.qc_workspace.evaluation_items_store import (
    project_evaluation_item_rows,
    query_department_defect_summary,
    table_for_dialect,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill qc.qc_evaluation_items from terminal batch jobs.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Count backfillable jobs & items without writing.")
    mode.add_argument("--apply", action="store_true", help="Backfill normalized rows into qc.qc_evaluation_items.")
    parser.add_argument("--batch-size", type=int, default=50, help="Jobs per transaction batch (default: 50).")
    parser.add_argument("--force", action="store_true", help="Re-project jobs already present in qc.qc_evaluation_items.")
    args = parser.parse_args()

    if engine is None:
        raise RuntimeError("DATABASE_URL is not configured")

    tbl = table_for_dialect(engine.dialect.name)

    with engine.connect() as conn:
        existing_job_ids = set(
            str(r[0])
            for r in conn.execute(text("SELECT DISTINCT job_id FROM qc.qc_evaluation_items")).all()
        )
        all_job_ids: List[str] = [
            str(r[0])
            for r in conn.execute(
                text(
                    """
                    SELECT id FROM qc.custom_qc_batch_jobs
                    WHERE status IN ('completed', 'failed')
                      AND COALESCE(job_kind, 'leaf') <> 'parent'
                      AND items_json IS NOT NULL
                    ORDER BY created_at ASC, id ASC
                    """
                )
            ).all()
        ]

    target_ids = all_job_ids if args.force else [jid for jid in all_job_ids if jid not in existing_job_ids]
    print(
        f"[{'dry-run' if args.dry_run else 'start'}] total_terminal_with_items={len(all_job_ids)} "
        f"already_synced={len(existing_job_ids)} pending={len(target_ids)}"
    )

    projected_jobs = 0
    projected_rows = 0
    t0 = time.perf_counter()

    for offset in range(0, len(target_ids), max(1, args.batch_size)):
        chunk_ids = target_ids[offset : offset + max(1, args.batch_size)]
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT id, parent_job_id, rule_code, scene, filters_json, summary_json, items_json,
                           COALESCE(finished_at, updated_at, created_at) AS evaluated_at
                    FROM qc.custom_qc_batch_jobs
                    WHERE id = ANY(:ids)
                    """
                ),
                {"ids": chunk_ids},
            ).mappings().all()

            batch_insert: List[dict[str, Any]] = []
            delete_ids: List[str] = []
            for row in rows:
                filters = json.loads(row["filters_json"]) if row["filters_json"] else {}
                summary = json.loads(row["summary_json"]) if row["summary_json"] else {}
                filters = filters if isinstance(filters, dict) else {}
                summary = summary if isinstance(summary, dict) else {}
                if is_sample_validation_batch_job(filters):
                    if args.apply:
                        delete_ids.append(str(row["id"]))
                    continue
                items = json.loads(row["items_json"]) if row["items_json"] else []
                if not isinstance(items, list) or not items:
                    continue
                evaluated_at = row["evaluated_at"] or datetime.now(timezone.utc)
                projected = project_evaluation_item_rows(
                    job_id=str(row["id"]),
                    root_job_id=str(row["parent_job_id"] or row["id"]),
                    scene=str(row["scene"] or "final"),
                    rule_set_key=str(filters.get("rule_set_key") or summary.get("rule_set_key") or ""),
                    rule_set_version=str(filters.get("rule_set_version") or summary.get("rule_set_version") or ""),
                    fallback_rule_code=str(row["rule_code"] or ""),
                    items=items,
                    evaluated_at=evaluated_at,
                )
                if args.apply:
                    delete_ids.append(str(row["id"]))
                if projected:
                    projected_jobs += 1
                    projected_rows += len(projected)
                    if args.apply:
                        batch_insert.extend(projected)

            if args.apply and delete_ids:
                conn.execute(tbl.delete().where(tbl.c.job_id.in_(delete_ids)))
                # Chunk bulk inserts to keep parameter count comfortable
                for i in range(0, len(batch_insert), 1000):
                    conn.execute(tbl.insert(), batch_insert[i : i + 1000])

    elapsed = time.perf_counter() - t0
    print(
        f"[{'dry-run' if args.dry_run else 'done'}] projected_jobs={projected_jobs} "
        f"projected_rows={projected_rows} elapsed_s={elapsed:.2f}"
    )

    if args.apply:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("ANALYZE qc.qc_evaluation_items"))
        with Session(engine) as session:
            t_q = time.perf_counter()
            dept_rows = query_department_defect_summary(session)
            q_ms = (time.perf_counter() - t_q) * 1000.0
            total_db = session.execute(text("SELECT COUNT(*) FROM qc.qc_evaluation_items")).scalar()
            sz = session.execute(
                text(
                    """
                    SELECT pg_size_pretty(pg_total_relation_size(c.oid))
                    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'qc' AND c.relname = 'qc_evaluation_items'
                    """
                )
            ).scalar()
            print(
                f"[verify] total_rows={total_db} table_size={sz} "
                f"dept_summary_groups={len(dept_rows)} sql_agg_ms={q_ms:.1f}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

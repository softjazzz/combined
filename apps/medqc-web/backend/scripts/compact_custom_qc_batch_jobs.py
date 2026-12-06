"""Idempotent compaction & space-reclaim utility for qc.custom_qc_batch_jobs.

Usage:
  python scripts/compact_custom_qc_batch_jobs.py --dry-run
  python scripts/compact_custom_qc_batch_jobs.py --apply [--batch-size 50]
  python scripts/compact_custom_qc_batch_jobs.py --apply --vacuum-full

Note:
  - Only compacts terminal rows (completed / failed / canceled) with optimistic
    concurrency check (WHERE id = :id AND updated_at = :updated_at).
  - Verifies hydrated round-trip item counts and rule_results item counts before
    writing each row.
  - ``--vacuum-full`` acquires ACCESS EXCLUSIVE lock on qc.custom_qc_batch_jobs
    to physically reclaim TOAST disk space; run during maintenance windows in
    production (or run ``VACUUM ANALYZE`` online).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text

from app.database.connection import engine
from app.services.qc_workspace.batch_job_payload_compaction import (
    compact_batch_job_storage_payload,
    hydrate_batch_job_storage_payload,
)


TERMINAL_STATUSES = ("completed", "failed", "canceled")


def _safe_json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _rule_item_counts(summary: Optional[Dict[str, Any]]) -> List[Tuple[str, int]]:
    if not isinstance(summary, dict):
        return []
    raw_rr = summary.get("rule_results")
    if not isinstance(raw_rr, list):
        return []
    counts: List[Tuple[str, int]] = []
    for rr in raw_rr:
        if not isinstance(rr, dict):
            continue
        code = str(rr.get("rule_code") or rr.get("rule_id") or "").strip().upper()
        rr_items = rr.get("items")
        counts.append((code, len(rr_items) if isinstance(rr_items, list) else -1))
    return counts


def _verify_roundtrip(
    *,
    orig_summary: Optional[Dict[str, Any]],
    orig_items: Optional[List[Any]],
    compact_summary: Optional[Dict[str, Any]],
    compact_items: Optional[List[Any]],
    fallback_rule_code: str,
) -> None:
    if isinstance(orig_items, list):
        if not isinstance(compact_items, list) or len(compact_items) != len(orig_items):
            raise RuntimeError("compacted items length mismatch")
    normalized_items = [
        dict(it) for it in (compact_items or []) if isinstance(it, dict)
    ]
    hydrated = hydrate_batch_job_storage_payload(
        summary=compact_summary,
        normalized_items=normalized_items,
        include_items=True,
        fallback_rule_code=fallback_rule_code,
    )
    if _rule_item_counts(orig_summary) != _rule_item_counts(hydrated):
        raise RuntimeError("hydrated rule_results item counts mismatch")


def _table_size_summary() -> str:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT pg_size_pretty(pg_relation_size(c.oid)) AS heap_sz,
                       pg_size_pretty(pg_indexes_size(c.oid)) AS idx_sz,
                       pg_size_pretty(pg_total_relation_size(c.oid) - pg_relation_size(c.oid) - pg_indexes_size(c.oid)) AS toast_sz,
                       pg_size_pretty(pg_total_relation_size(c.oid)) AS total_sz
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'qc' AND c.relname = 'custom_qc_batch_jobs'
                """
            )
        ).one()
        return f"heap={row.heap_sz}, idx={row.idx_sz}, toast={row.toast_sz}, total={row.total_sz}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Compact bloated JSON payloads in qc.custom_qc_batch_jobs.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Inspect potential savings without modifying DB.")
    mode.add_argument("--apply", action="store_true", help="Compact terminal rows in-place with round-trip verification.")
    parser.add_argument("--batch-size", type=int, default=50, help="Rows processed per batch (default: 50).")
    parser.add_argument(
        "--allow-rewrite-historical",
        action="store_true",
        help="Explicit opt-in required with --apply (production default compacts new writes only).",
    )
    parser.add_argument("--vacuum-full", action="store_true", help="Run VACUUM FULL ANALYZE after --apply.")
    args = parser.parse_args()

    if args.apply and not args.allow_rewrite_historical:
        parser.error("--apply requires --allow-rewrite-historical (production policy compacts new writes only)")

    if engine is None:
        raise RuntimeError("DATABASE_URL is not configured")

    print(f"[before] qc.custom_qc_batch_jobs: {_table_size_summary()}")

    with engine.connect() as conn:
        job_ids = [
            str(r[0])
            for r in conn.execute(
                text(
                    """
                    SELECT id FROM qc.custom_qc_batch_jobs
                    WHERE status IN ('completed', 'failed', 'canceled')
                    ORDER BY created_at ASC, id ASC
                    """
                )
            ).all()
        ]

    total_rows = len(job_ids)
    changed_rows = 0
    skipped_concurrent = 0
    before_summary_bytes = 0
    after_summary_bytes = 0
    before_items_bytes = 0
    after_items_bytes = 0

    for offset in range(0, total_rows, max(1, args.batch_size)):
        chunk_ids = job_ids[offset : offset + max(1, args.batch_size)]
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT id, rule_code, status, updated_at, summary_json, items_json
                    FROM qc.custom_qc_batch_jobs
                    WHERE id = ANY(:ids)
                    """
                ),
                {"ids": chunk_ids},
            ).mappings().all()

            for row in rows:
                raw_summary = row["summary_json"]
                raw_items = row["items_json"]
                b_sum = len((raw_summary or "").encode("utf-8"))
                b_itm = len((raw_items or "").encode("utf-8"))
                before_summary_bytes += b_sum
                before_items_bytes += b_itm

                parsed_summary = json.loads(raw_summary) if raw_summary else None
                parsed_items = json.loads(raw_items) if raw_items else None
                compact_summary, compact_items = compact_batch_job_storage_payload(
                    summary=parsed_summary if isinstance(parsed_summary, dict) else None,
                    items=parsed_items if isinstance(parsed_items, list) else None,
                    fallback_rule_code=str(row["rule_code"] or ""),
                )

                new_summary_json = (
                    _safe_json_dumps(compact_summary)
                    if compact_summary is not None
                    else raw_summary
                )
                new_items_json = (
                    _safe_json_dumps(compact_items)
                    if compact_items is not None
                    else raw_items
                )
                a_sum = len((new_summary_json or "").encode("utf-8"))
                a_itm = len((new_items_json or "").encode("utf-8"))

                # Only rewrite when compaction strictly shrinks payload size
                if (a_sum + a_itm) < (b_sum + b_itm):
                    _verify_roundtrip(
                        orig_summary=parsed_summary if isinstance(parsed_summary, dict) else None,
                        orig_items=parsed_items if isinstance(parsed_items, list) else None,
                        compact_summary=compact_summary,
                        compact_items=compact_items,
                        fallback_rule_code=str(row["rule_code"] or ""),
                    )
                    after_summary_bytes += a_sum
                    after_items_bytes += a_itm
                    if args.apply:
                        res = conn.execute(
                            text(
                                """
                                UPDATE qc.custom_qc_batch_jobs
                                SET summary_json = :summary_json,
                                    items_json = :items_json
                                WHERE id = :id
                                  AND updated_at = :updated_at
                                  AND status IN ('completed', 'failed', 'canceled')
                                """
                            ),
                            {
                                "id": row["id"],
                                "updated_at": row["updated_at"],
                                "summary_json": new_summary_json,
                                "items_json": new_items_json,
                            },
                        )
                        if res.rowcount == 1:
                            changed_rows += 1
                        else:
                            skipped_concurrent += 1
                    else:
                        changed_rows += 1
                else:
                    after_summary_bytes += b_sum
                    after_items_bytes += b_itm

    before_total = before_summary_bytes + before_items_bytes
    after_total = after_summary_bytes + after_items_bytes
    saved_pct = (100.0 * (before_total - after_total) / before_total) if before_total else 0.0
    print(
        f"[{'dry-run' if args.dry_run else 'applied'}] terminal_rows={total_rows} "
        f"compacted_rows={changed_rows} skipped_concurrent={skipped_concurrent}"
    )
    print(
        f"  summary_json: {before_summary_bytes / 1048576:.2f} MB -> {after_summary_bytes / 1048576:.2f} MB"
    )
    print(
        f"  items_json:   {before_items_bytes / 1048576:.2f} MB -> {after_items_bytes / 1048576:.2f} MB"
    )
    print(
        f"  total_live:   {before_total / 1048576:.2f} MB -> {after_total / 1048576:.2f} MB "
        f"(saved {saved_pct:.1f}%)"
    )

    if args.apply and args.vacuum_full:
        print("[vacuum] Running VACUUM FULL ANALYZE qc.custom_qc_batch_jobs ...")
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("VACUUM FULL ANALYZE qc.custom_qc_batch_jobs"))
        print(f"[after-vacuum] qc.custom_qc_batch_jobs: {_table_size_summary()}")
    elif args.apply:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("VACUUM ANALYZE qc.custom_qc_batch_jobs"))
        print(f"[after-vacuum-analyze] qc.custom_qc_batch_jobs: {_table_size_summary()}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

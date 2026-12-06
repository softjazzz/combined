"""Daily rollup and bounded-batch retention pruning for sys.llm_call_events.

Usage:
  python scripts/prune_observability_logs.py --dry-run --llm-days 90
  python scripts/prune_observability_logs.py --rollup-only
  python scripts/prune_observability_logs.py --apply --llm-days 90 --batch-size 5000
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text

from app.database.connection import engine
from app.services.sys_governance import rollup_and_prune_llm_call_events


def main() -> int:
    parser = argparse.ArgumentParser(description="Roll up daily LLM stats and optionally prune expired raw events.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Compute rollup & expired row counts without mutating DB.")
    mode.add_argument("--rollup-only", action="store_true", help="Write/refresh sys.llm_call_daily_stats without deleting raw rows.")
    mode.add_argument("--apply", action="store_true", help="Roll up daily stats and prune expired raw llm_call_events.")
    parser.add_argument("--llm-days", type=int, default=90, help="Retention window in days for sys.llm_call_events (default: 90).")
    parser.add_argument("--batch-size", type=int, default=5000, help="Delete chunk size per iteration (default: 5000).")
    args = parser.parse_args()

    if engine is None:
        raise RuntimeError("DATABASE_URL is not configured")

    t0 = time.perf_counter()
    with engine.begin() as conn:
        result = rollup_and_prune_llm_call_events(
            conn,
            retention_days=args.llm_days,
            prune=bool(args.apply),
            batch_size=args.batch_size,
        )
        if args.dry_run:
            conn.rollback()

    elapsed = time.perf_counter() - t0
    mode_label = "dry-run" if args.dry_run else ("rollup-only" if args.rollup_only else "apply")
    print(
        f"[{mode_label}] retention_days={args.llm_days} "
        f"rolled_up_groups={result['rolled_up_groups']} "
        f"expired_candidates={result['expired_candidates']} "
        f"pruned_rows={result['pruned_rows']} "
        f"cutoff_utc={result.get('cutoff_utc')} elapsed_s={elapsed:.2f}"
    )

    if args.apply or args.rollup_only:
        with engine.connect() as conn:
            stats_cnt = conn.execute(text("SELECT COUNT(*) FROM sys.llm_call_daily_stats")).scalar()
            events_cnt = conn.execute(text("SELECT COUNT(*) FROM sys.llm_call_events")).scalar()
            print(f"[verify] llm_call_daily_stats={stats_cnt} llm_call_events_remaining={events_cnt}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

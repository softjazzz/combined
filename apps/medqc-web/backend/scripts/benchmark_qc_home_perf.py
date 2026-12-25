"""Standalone read-only synthetic benchmark for QC home & period-stats optimization.

Seeds an isolated in-memory SQLite independent CDM database (5,000 cases across
10 departments and 30 physicians) + business database (2,000 QC'd records across
40 completed batch jobs, 10 rules per envelope), then measures:
  1. Baseline (pre-optimization path: no snapshot cache, no CDM records cache,
     unoptimized inspect + per-500-visit envelope chunking)
  2. Optimized Cold Compute (first request after restart / new data)
  3. Optimized L2 Persistent DB Snapshot Hit (simulating process restart / multi-worker)
  4. Optimized L1 In-Process Memory Snapshot Hit (warm steady-state)

Reports wall-clock latency (ms) and SQL statement counts (CDM + Business DB)
for both ``get_luxian_0609_home`` and ``get_luxian_0609_home_period_stats``,
and verifies 100% field-by-field output equivalence between Baseline and Optimized.

Usage:
    python scripts/benchmark_qc_home_perf.py
    python scripts/benchmark_qc_home_perf.py --records 5000 --qced 2000
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from time import perf_counter
from typing import Any, Dict

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("JWT_SECRET", "benchmark-readonly-synthetic-secret")
os.environ.setdefault("ENV", "development")

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import sqlalchemy as sa
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import clinical_connection as clinical
from app.services import (
    clinical_case_catalog,
    clinical_sources,
    custom_qc_workspace_service as workspace,
)
from app.services.workstation import (
    qc_home_snapshot_store as snap_store,
    worklist_service as wl_mod,
)
from app.services.workstation.worklist_service import (
    WorkstationAggregationService,
    clear_luxian_0609_analytics_caches,
    clear_luxian_0609_home_caches,
)


DEPARTMENTS = (
    "心内科",
    "骨科",
    "普外科",
    "神经内科",
    "神经外科",
    "呼吸内科",
    "消化内科",
    "妇产科",
    "肿瘤科",
    "重症医学科",
)
SAMPLE_RULES = (
    "LX0609-01-01-01",
    "LX0609-01-02-01",
    "LX0609-02-01-01",
    "LX0609-02-02-01",
    "LX0609-03-01-01",
    "LX0609-04-01-01",
    "LX0609-05-01-01",
    "LX0609-06-01-04",
    "LX0609-07-01-01",
    "LX0609-08-01-01",
)


def _strip_generated_at(payload: Dict[str, Any]) -> Dict[str, Any]:
    copied = deepcopy(payload)
    if isinstance(copied.get("scope"), dict):
        copied["scope"].pop("generated_at", None)
    if isinstance(copied.get("clinical_qc"), dict) and isinstance(
        copied["clinical_qc"].get("scope"), dict
    ):
        copied["clinical_qc"]["scope"].pop("generated_at", None)
    return copied


def _build_synthetic_env(total_records: int, qced_records: int, batch_count: int):
    biz_engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    metadata = sa.MetaData()
    jobs = sa.Table(
        "custom_qc_batch_jobs",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("draft_id", sa.String(36), nullable=False),
        sa.Column("rule_code", sa.String(32), nullable=False),
        sa.Column("rule_name", sa.String(200), nullable=False),
        sa.Column("scene", sa.String(20), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("filters_json", sa.Text, nullable=False),
        sa.Column("record_ids_json", sa.Text, nullable=False),
        sa.Column("summary_json", sa.Text),
        sa.Column("items_json", sa.Text),
        sa.Column("failed_records_json", sa.Text),
        sa.Column("error_message", sa.Text),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("started_at", sa.DateTime),
        sa.Column("finished_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("total_records", sa.Integer, nullable=False, default=0),
        sa.Column("success_count", sa.Integer, nullable=False, default=0),
        sa.Column("failed_count", sa.Integer, nullable=False, default=0),
        sa.Column("issue_records", sa.Integer, nullable=False, default=0),
        sa.Column("compliant_records", sa.Integer, nullable=False, default=0),
        sa.Column("total_tokens", sa.Integer, nullable=False, default=0),
        sa.Column("total_processing_time", sa.Float, nullable=False, default=0.0),
        sa.Column("job_kind", sa.String(20), nullable=False, default="root"),
        sa.Column("parent_job_id", sa.String(36)),
        sa.Column("child_job_ids_json", sa.Text),
        sa.Column("child_summary_json", sa.Text),
        sa.Column("family_key", sa.String(64)),
        sa.Column("family_name", sa.String(64)),
    )
    envelopes = sa.Table(
        "luxian_0609_record_result_envelopes",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("root_job_id", sa.String(36), nullable=False, index=True),
        sa.Column("job_id", sa.String(36)),
        sa.Column("created_by", sa.String(64)),
        sa.Column("institute_id", sa.String(64), nullable=False),
        sa.Column("patient_id", sa.String(64), nullable=False),
        sa.Column("visit_id", sa.String(64), nullable=False, index=True),
        sa.Column("rule_set_key", sa.String(64), nullable=False),
        sa.Column("rule_set_version", sa.String(64), nullable=False),
        sa.Column("envelope_json", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    metadata.create_all(bind=biz_engine)
    snap_store.create_qc_home_snapshots_table(biz_engine)

    cdm_engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with cdm_engine.begin() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS cdm"))
        conn.execute(
            text(
                """
                CREATE TABLE cdm.admission_record (
                    institute_id TEXT,
                    patient_id TEXT,
                    visit_id TEXT,
                    name TEXT,
                    mr_no TEXT,
                    dept_name TEXT,
                    attending_physician_sign TEXT,
                    admission_datetime TEXT,
                    last_modified_datetime TEXT
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE cdm.discharge_record (
                    institute_id TEXT,
                    patient_id TEXT,
                    visit_id TEXT,
                    name TEXT,
                    dept_name TEXT,
                    discharge_time TEXT,
                    last_modified_datetime TEXT
                )
                """
            )
        )

    # Seed CDM records in bulk
    adm_rows = []
    dis_rows = []
    base_dt = datetime(2026, 12, 18, 8, 0, 0)
    for i in range(total_records):
        inst = "H1" if i % 5 != 0 else "H2"
        dept = DEPARTMENTS[i % len(DEPARTMENTS)]
        doc = f"医师{i % 30:02d}"
        ts_str = (base_dt + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        adm_rows.append(
            {
                "inst": inst,
                "pat": f"P{i:05d}",
                "vis": f"V{i:05d}",
                "name": f"患者{i:05d}",
                "mr": f"MR{i:05d}",
                "dept": dept,
                "doc": doc,
                "ts": ts_str,
            }
        )
        dis_rows.append(
            {
                "inst": inst,
                "pat": f"P{i:05d}",
                "vis": f"V{i:05d}",
                "name": f"患者{i:05d}",
                "dept": dept,
                "ts": ts_str,
            }
        )
    with cdm_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cdm.admission_record VALUES (:inst, :pat, :vis, :name, :mr, :dept, :doc, :ts, :ts)"
            ),
            adm_rows,
        )
        conn.execute(
            text(
                "INSERT INTO cdm.discharge_record VALUES (:inst, :pat, :vis, :name, :dept, :ts, :ts)"
            ),
            dis_rows,
        )

    # Pre-build two reusable envelope item templates (compliant vs non_compliant) for fast seeding
    def _build_env_items(inst: str, pat: str, vis: str, has_issue: bool) -> list[dict[str, Any]]:
        out = []
        for idx, rid in enumerate(SAMPLE_RULES):
            status = "non_compliant" if (has_issue and idx < 2) else ("data_gap" if idx == 9 and has_issue else "compliant")
            out.append(
                workspace.CustomQCWorkspaceService._envelope_item_from_rule_result(
                    {
                        "rule_id": rid,
                        "rule_code": rid,
                        "rule_name": f"规则{rid}",
                        "status": status,
                        "result_status": status,
                        "is_compliant": True if status == "compliant" else False if status == "non_compliant" else None,
                        "severity": "major" if status == "non_compliant" else "none",
                        "customer_summary": (
                            "未发现该质控点对应的明确问题。"
                            if status == "compliant"
                            else "发现该质控点对应的明确问题。"
                            if status == "non_compliant"
                            else "当前受控数据不足以形成确定结论。"
                        ),
                        "customer_suggestion": "无需处理。" if status == "compliant" else "请按质控要求补充或修正。",
                        "institute_id": inst,
                        "patient_id": pat,
                        "visit_id": vis,
                        "record_id": vis,
                    }
                )
            )
        return out

    # Pre-create deterministic template items and substitute record_ref per case
    tpl_issue = _build_env_items("H1", "P00000", "V00000", True)
    tpl_clean = _build_env_items("H1", "P00001", "V00001", False)

    now_utc = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc)
    per_batch = max(1, qced_records // batch_count)
    job_rows = []
    env_rows = []
    cursor_idx = 0
    for b in range(batch_count):
        if cursor_idx >= qced_records:
            break
        end_idx = min(qced_records, cursor_idx + per_batch)
        batch_indices = range(cursor_idx, end_idx)
        cursor_idx = end_idx
        job_id = f"bench-job-{b:03d}"
        # Spread across last 7 days so period-stats (last_7d & today) has realistic distribution
        finished_dt = (now_utc - timedelta(hours=(b * 4))).replace(tzinfo=None)
        refs = []
        vids = []
        issue_cnt = 0
        for i in batch_indices:
            inst = "H1" if i % 5 != 0 else "H2"
            pat = f"P{i:05d}"
            vis = f"V{i:05d}"
            refs.append({"institute_id": inst, "patient_id": pat, "visit_id": vis})
            vids.append(vis)
            has_issue = (i % 3 == 0)
            if has_issue:
                issue_cnt += 1
            env_json = json.dumps(
                {
                    "schema_version": workspace._RECORD_RESULT_ENVELOPE_SCHEMA,
                    "delivery_mode": workspace._CANONICAL_RESULT_DELIVERY_MODE,
                    "record_identity": {
                        "institute_id": inst,
                        "patient_id": pat,
                        "visit_id": vis,
                    },
                    "items": tpl_issue if has_issue else tpl_clean,
                },
                ensure_ascii=False,
            )
            env_rows.append(
                {
                    "id": f"env-{b:03d}-{i:05d}",
                    "root_job_id": job_id,
                    "job_id": job_id,
                    "created_by": "bench",
                    "institute_id": inst,
                    "patient_id": pat,
                    "visit_id": vis,
                    "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
                    "rule_set_version": workspace.RULE_SET_VERSION,
                    "envelope_json": env_json,
                    "created_at": finished_dt,
                    "updated_at": finished_dt,
                }
            )
        job_rows.append(
            {
                "id": job_id,
                "draft_id": "draft-bench",
                "rule_code": "LX0609",
                "rule_name": "LX0609",
                "scene": "final",
                "scope": "final",
                "status": "completed",
                "filters_json": json.dumps(
                    {
                        "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
                        "rule_set_version": workspace.RULE_SET_VERSION,
                        "selected_rule_ids": list(SAMPLE_RULES),
                        "record_refs": refs,
                    },
                    ensure_ascii=False,
                ),
                "record_ids_json": json.dumps(vids),
                "summary_json": None,
                "items_json": None,
                "failed_records_json": None,
                "error_message": None,
                "created_by": "bench",
                "created_at": finished_dt,
                "started_at": finished_dt,
                "finished_at": finished_dt,
                "updated_at": finished_dt,
                "total_records": len(refs),
                "success_count": len(refs),
                "failed_count": 0,
                "issue_records": issue_cnt,
                "compliant_records": len(refs) - issue_cnt,
                "total_tokens": 0,
                "total_processing_time": 0.0,
                "job_kind": "root",
                "parent_job_id": None,
            }
        )
    with biz_engine.begin() as conn:
        conn.execute(jobs.insert(), job_rows)
        conn.execute(envelopes.insert(), env_rows)

    ws = object.__new__(workspace.CustomQCWorkspaceService)
    ws._batch_job_table = jobs
    ws._record_result_envelope_table = envelopes
    factory = sessionmaker(bind=biz_engine)
    svc = WorkstationAggregationService(session_factory=factory)
    svc._custom_qc_workspace_service = ws
    svc._custom_qc_workspace_service_cls = workspace.CustomQCWorkspaceService
    return biz_engine, cdm_engine, svc, now_utc


def _measure(fn, biz_engine, cdm_engine):
    counts = {"biz": 0, "cdm": 0}

    def _on_biz(*_args):
        counts["biz"] += 1

    def _on_cdm(*_args):
        counts["cdm"] += 1

    event.listen(biz_engine, "before_cursor_execute", _on_biz)
    event.listen(cdm_engine, "before_cursor_execute", _on_cdm)
    try:
        t0 = perf_counter()
        result = fn()
        elapsed_ms = (perf_counter() - t0) * 1000.0
    finally:
        event.remove(biz_engine, "before_cursor_execute", _on_biz)
        event.remove(cdm_engine, "before_cursor_execute", _on_cdm)
    return result, elapsed_ms, counts["biz"], counts["cdm"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark QC home overview optimization")
    parser.add_argument("--records", type=int, default=5000)
    parser.add_argument("--qced", type=int, default=2000)
    parser.add_argument("--batches", type=int, default=40)
    args = parser.parse_args()

    print(
        f"Seeding synthetic dataset: records={args.records}, qced={args.qced}, batches={args.batches}..."
    )
    t_seed = perf_counter()
    biz_engine, cdm_engine, svc, now_utc = _build_synthetic_env(
        args.records, args.qced, args.batches
    )
    print(f"Seeded in {(perf_counter() - t_seed) * 1000:.1f} ms")

    # Bind independent CDM for the duration of the read-only benchmark
    orig_configured = clinical.configured
    orig_get_engine = clinical.get_engine
    orig_current_selection = clinical.current_selection
    orig_job_matches = clinical_sources.job_matches
    clinical.configured = lambda: True  # type: ignore[assignment]
    clinical.get_engine = lambda: cdm_engine  # type: ignore[assignment]
    clinical.current_selection = lambda: {  # type: ignore[assignment]
        "id": "independent_cdm",
        "version": 1,
        "binding": "bench-cdm",
    }
    clinical_sources.job_matches = lambda _filters: True  # type: ignore[assignment]

    try:
        # ------------------------------------------------------------------
        # A. BASELINE (simulate pre-optimization: disable snapshot & CDM cache)
        # ------------------------------------------------------------------
        clear_luxian_0609_analytics_caches()
        clear_luxian_0609_home_caches()
        workspace.clear_luxian_0609_summary_caches()
        clinical_case_catalog.catalog.cache_clear()

        orig_snap_ctx = WorkstationAggregationService._build_luxian_home_snapshot_context
        orig_read_cdm_wm = wl_mod.read_cdm_home_watermark
        WorkstationAggregationService._build_luxian_home_snapshot_context = (  # type: ignore[method-assign]
            lambda *_a, **_kw: None
        )
        wl_mod.read_cdm_home_watermark = lambda *_a, **_kw: None  # type: ignore[assignment]

        base_home, base_home_ms, base_home_biz, base_home_cdm = _measure(
            lambda: svc.get_luxian_0609_home(priority_limit=20), biz_engine, cdm_engine
        )
        base_period, base_period_ms, base_period_biz, base_period_cdm = _measure(
            lambda: svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc),
            biz_engine,
            cdm_engine,
        )
        # Warm baseline repeat (only existing summary watermark cache warm, no home snapshot / no CDM cache)
        _, base_home_warm_ms, base_home_warm_biz, base_home_warm_cdm = _measure(
            lambda: svc.get_luxian_0609_home(priority_limit=20), biz_engine, cdm_engine
        )
        _, base_period_warm_ms, base_period_warm_biz, base_period_warm_cdm = _measure(
            lambda: svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc),
            biz_engine,
            cdm_engine,
        )

        # Restore optimized methods
        WorkstationAggregationService._build_luxian_home_snapshot_context = orig_snap_ctx  # type: ignore[method-assign]
        wl_mod.read_cdm_home_watermark = orig_read_cdm_wm  # type: ignore[assignment]

        # ------------------------------------------------------------------
        # B. OPTIMIZED — Cold Compute (process start, empty L1 & L2)
        # ------------------------------------------------------------------
        clear_luxian_0609_analytics_caches()
        clear_luxian_0609_home_caches()
        workspace.clear_luxian_0609_summary_caches()
        clinical_case_catalog.catalog.cache_clear()

        opt_cold_home, opt_cold_home_ms, opt_cold_home_biz, opt_cold_home_cdm = _measure(
            lambda: svc.get_luxian_0609_home(priority_limit=20), biz_engine, cdm_engine
        )
        opt_cold_period, opt_cold_period_ms, opt_cold_period_biz, opt_cold_period_cdm = _measure(
            lambda: svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc),
            biz_engine,
            cdm_engine,
        )

        # ------------------------------------------------------------------
        # C. OPTIMIZED — L2 Persistent Snapshot Hit (simulated process restart)
        # ------------------------------------------------------------------
        clear_luxian_0609_analytics_caches()
        clear_luxian_0609_home_caches()
        workspace.clear_luxian_0609_summary_caches()

        opt_l2_home, opt_l2_home_ms, opt_l2_home_biz, opt_l2_home_cdm = _measure(
            lambda: svc.get_luxian_0609_home(priority_limit=20), biz_engine, cdm_engine
        )
        opt_l2_period, opt_l2_period_ms, opt_l2_period_biz, opt_l2_period_cdm = _measure(
            lambda: svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc),
            biz_engine,
            cdm_engine,
        )

        # ------------------------------------------------------------------
        # D. OPTIMIZED — L1 Memory Watermark Snapshot Hit (steady-state warm)
        # ------------------------------------------------------------------
        opt_l1_home, opt_l1_home_ms, opt_l1_home_biz, opt_l1_home_cdm = _measure(
            lambda: svc.get_luxian_0609_home(priority_limit=20), biz_engine, cdm_engine
        )
        opt_l1_period, opt_l1_period_ms, opt_l1_period_biz, opt_l1_period_cdm = _measure(
            lambda: svc.get_luxian_0609_home_period_stats(period="last_7d", now=now_utc),
            biz_engine,
            cdm_engine,
        )

        # Strict field-by-field parity verification
        assert _strip_generated_at(opt_cold_home) == _strip_generated_at(base_home), "cold home mismatch"
        assert _strip_generated_at(opt_l2_home) == _strip_generated_at(base_home), "L2 home mismatch"
        assert _strip_generated_at(opt_l1_home) == _strip_generated_at(base_home), "L1 home mismatch"
        assert _strip_generated_at(opt_cold_period) == _strip_generated_at(base_period), "cold period mismatch"
        assert _strip_generated_at(opt_l2_period) == _strip_generated_at(base_period), "L2 period mismatch"
        assert _strip_generated_at(opt_l1_period) == _strip_generated_at(base_period), "L1 period mismatch"

        print("\n=== QC Home Benchmark Results (100% Field-by-Field Parity Verified) ===")
        header = f"{'Scenario':<38} | {'Latency (ms)':>12} | {'Biz SQL':>7} | {'CDM SQL':>7} | {'Total SQL':>9}"
        print(header)
        print("-" * len(header))
        rows = [
            ("Baseline Cold:   /qc-home", base_home_ms, base_home_biz, base_home_cdm),
            ("Baseline Cold:   /period-stats", base_period_ms, base_period_biz, base_period_cdm),
            ("Baseline Warm:   /qc-home", base_home_warm_ms, base_home_warm_biz, base_home_warm_cdm),
            ("Baseline Warm:   /period-stats", base_period_warm_ms, base_period_warm_biz, base_period_warm_cdm),
            ("Optimized Cold:  /qc-home", opt_cold_home_ms, opt_cold_home_biz, opt_cold_home_cdm),
            ("Optimized Cold:  /period-stats", opt_cold_period_ms, opt_cold_period_biz, opt_cold_period_cdm),
            ("Optimized L2 DB: /qc-home (restart)", opt_l2_home_ms, opt_l2_home_biz, opt_l2_home_cdm),
            ("Optimized L2 DB: /period-stats", opt_l2_period_ms, opt_l2_period_biz, opt_l2_period_cdm),
            ("Optimized L1:    /qc-home (hot)", opt_l1_home_ms, opt_l1_home_biz, opt_l1_home_cdm),
            ("Optimized L1:    /period-stats (hot)", opt_l1_period_ms, opt_l1_period_biz, opt_l1_period_cdm),
        ]
        for label, ms, bsql, csql in rows:
            print(f"{label:<38} | {ms:12.2f} | {bsql:7d} | {csql:7d} | {bsql + csql:9d}")

        print(
            f"\nCombined Page Load (/qc-home + /period-stats):\n"
            f"  Baseline Cold:        {base_home_ms + base_period_ms:8.2f} ms ({base_home_biz + base_home_cdm + base_period_biz + base_period_cdm} SQL)\n"
            f"  Baseline Warm:        {base_home_warm_ms + base_period_warm_ms:8.2f} ms ({base_home_warm_biz + base_home_warm_cdm + base_period_warm_biz + base_period_warm_cdm} SQL)\n"
            f"  Optimized Cold:       {opt_cold_home_ms + opt_cold_period_ms:8.2f} ms ({opt_cold_home_biz + opt_cold_home_cdm + opt_cold_period_biz + opt_cold_period_cdm} SQL)\n"
            f"  Optimized L2 Restart: {opt_l2_home_ms + opt_l2_period_ms:8.2f} ms ({opt_l2_home_biz + opt_l2_home_cdm + opt_l2_period_biz + opt_l2_period_cdm} SQL)\n"
            f"  Optimized L1 Hot:     {opt_l1_home_ms + opt_l1_period_ms:8.2f} ms ({opt_l1_home_biz + opt_l1_home_cdm + opt_l1_period_biz + opt_l1_period_cdm} SQL)"
        )
        return 0
    finally:
        clinical.configured = orig_configured  # type: ignore[assignment]
        clinical.get_engine = orig_get_engine  # type: ignore[assignment]
        clinical.current_selection = orig_current_selection  # type: ignore[assignment]
        clinical_sources.job_matches = orig_job_matches  # type: ignore[assignment]
        clear_luxian_0609_analytics_caches()
        clear_luxian_0609_home_caches()
        workspace.clear_luxian_0609_summary_caches()
        biz_engine.dispose()
        cdm_engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())

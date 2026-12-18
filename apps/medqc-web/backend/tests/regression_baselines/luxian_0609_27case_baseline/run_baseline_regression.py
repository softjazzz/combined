"""Luxian 0609 27-case long-term regression acceptance runner.

Strictly read-only against local PostgreSQL (`default_transaction_read_only=on`),
enforces patient-identity redaction guard (`assert_no_known_identity_in_model_request`)
on every real LLM call, verifies both table-level AND non-table (`optional_views`,
`programmatic_sources`, `queries`, `documents`, `read_contract`) material fingerprints,
and validates isolated SQLite persistence + restart + Admin/Doctor dual-role readback.

NEVER writes raw patient PHI, raw clinical prose, raw model prompts/replies, or API keys.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
import sys
import time
import warnings
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import psycopg2
from dotenv import dotenv_values

SAFE_CODE_RE = re.compile(r"^[a-zA-Z0-9_.\-: /]{1,120}$")
BASELINE_BATCH_ID = "cdf32a15-cdc6-5ed7-b022-465b39bf3c3b"
BASELINE_JOB_ID = "954079ca-3bf5-4bb0-92c6-84333a0a2403"
ICU_359787_VISIT_ID = "pdfv_7fb0bb73855e50599e0f578a"


def safe_code(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return s if SAFE_CODE_RE.match(s) else hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def stable_hash(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def sanitize_paths_in_obj(obj: Any) -> Any:
    """Recursively sanitize local home paths on structured objects BEFORE JSON serialization."""
    if isinstance(obj, dict):
        return {k: sanitize_paths_in_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_paths_in_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_paths_in_obj(v) for v in obj]
    if isinstance(obj, str):
        home = str(Path.home())
        s = obj.replace(home, "<LOCAL_HOME>").replace(home.replace("\\", "/"), "<LOCAL_HOME>")
        return s
    return obj


def _extract_doc_ref_summary(item: Dict[str, Any]) -> Dict[str, Any]:
    """Extract sanitized document/evidence structural fingerprint without any clinical text or PHI."""
    facts = item.get("customer_display_facts")
    facts = facts if isinstance(facts, dict) else {}
    ev_results = facts.get("event_results")
    ev_list = ev_results if isinstance(ev_results, list) else []
    ev_status_counts: Counter[str] = Counter()
    ev_kind_counts: Counter[str] = Counter()
    ev_pos_counts: Counter[str] = Counter()
    ev_req_counts: Counter[str] = Counter()
    for ev in ev_list:
        if not isinstance(ev, dict):
            continue
        if ev.get("event_status"):
            ev_status_counts[str(ev.get("event_status"))] += 1
        if ev.get("issue_kind"):
            ev_kind_counts[str(ev.get("issue_kind"))] += 1
        if ev.get("positive_state") is not None:
            ev_pos_counts[str(ev.get("positive_state"))] += 1
        if ev.get("requirement_met") is not None:
            ev_req_counts[str(ev.get("requirement_met"))] += 1

    criteria = item.get("criterion_results")
    crit_list = criteria if isinstance(criteria, list) else []
    crit_status: Counter[str] = Counter()
    for cr in crit_list:
        if isinstance(cr, dict):
            crit_status[str(cr.get("status") or cr.get("result") or "unknown")] += 1

    ev_items = item.get("evidence_items")
    ev_items_list = ev_items if isinstance(ev_items, list) else []
    ev_sources: Counter[str] = Counter()
    for ei in ev_items_list:
        if isinstance(ei, dict):
            st = str(ei.get("source_type") or ei.get("document_type") or ei.get("type") or "unknown")
            ev_sources[st] += 1

    numeric_facts: Dict[str, Any] = {}
    for k, v in facts.items():
        if isinstance(v, bool) or isinstance(v, (int, float)):
            numeric_facts[k] = v
        elif isinstance(v, list):
            numeric_facts[f"{k}__len"] = len(v)

    violation_count = 0
    if str(item.get("status") or "").lower() == "non_compliant":
        if ev_list:
            vc = sum(
                1
                for ev in ev_list
                if isinstance(ev, dict)
                and (
                    ev.get("requirement_met") is False
                    or str(ev.get("event_status") or "").lower()
                    in {"non_compliant", "violated", "missing", "overdue", "failed"}
                    or bool(ev.get("issue_kind"))
                )
            )
            violation_count = vc if vc > 0 else 1
        elif crit_list:
            vc = sum(
                1
                for cr in crit_list
                if isinstance(cr, dict)
                and str(cr.get("status") or cr.get("result") or "").lower()
                in {"non_compliant", "violated", "failed", "false"}
            )
            violation_count = vc if vc > 0 else 1
        else:
            violation_count = 1

    return {
        "violation_count": violation_count,
        "event_count": facts.get("event_count") if isinstance(facts.get("event_count"), int) else len(ev_list),
        "event_status_counts": dict(ev_status_counts),
        "event_issue_kind_counts": dict(ev_kind_counts),
        "event_positive_counts": dict(ev_pos_counts),
        "event_req_met_counts": dict(ev_req_counts),
        "criterion_count": len(crit_list),
        "criterion_status_counts": dict(crit_status),
        "evidence_item_count": len(ev_items_list),
        "evidence_source_counts": dict(ev_sources),
        "numeric_facts": numeric_facts,
        "evidence_hash": stable_hash(
            {
                "findings": item.get("findings") or "",
                "evidence": item.get("evidence") or "",
                "conclusion": item.get("conclusion") or item.get("customer_conclusion") or "",
                "suggestion": item.get("suggestion") or "",
            }
        ),
        "facts_hash": stable_hash(facts),
        "criteria_hash": stable_hash(crit_list),
        "anchors_hash": stable_hash(ev_items_list),
        "has_findings": bool(str(item.get("findings") or "").strip()),
        "has_evidence": bool(str(item.get("evidence") or "").strip()),
        "has_suggestion": bool(str(item.get("suggestion") or "").strip()),
    }


def _extract_gap_and_diag(item: Dict[str, Any]) -> Dict[str, Any]:
    gap = item.get("data_gap_details")
    gap = gap if isinstance(gap, dict) else {}
    safe_gap: Dict[str, Any] = {}
    if gap:
        for k in ("reason_code", "trigger_reason_code"):
            if gap.get(k) is not None:
                safe_gap[k] = safe_code(gap.get(k))
        if isinstance(gap.get("reason_label"), str) and len(gap["reason_label"]) <= 80:
            safe_gap["reason_label"] = gap["reason_label"]
        for k in (
            "missing_sources",
            "missing_fields",
            "required_sources",
            "unavailable_sources",
            "required_document_types",
        ):
            vals = gap.get(k)
            if isinstance(vals, list):
                safe_gap[k] = [str(v) for v in vals if isinstance(v, str) and len(v) <= 80]

    meta = item.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    mfd = item.get("model_failure_diagnostics") or meta.get("model_failure_diagnostics")
    safe_mfd = None
    if isinstance(mfd, dict):
        safe_mfd = {
            k: v
            for k, v in mfd.items()
            if k
            in {
                "error_code",
                "error_category",
                "error_phase",
                "execution_stage",
                "error_subtype",
                "finish_reason",
                "validation_codes",
                "rule_id",
                "sub_type",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "retry_count",
                "attempt_count",
            }
        }

    return {
        "data_gap_summary": safe_gap,
        "executor_type": safe_code(meta.get("executor_type") or item.get("executor_type")),
        "used_llm": bool(
            meta.get("used_llm")
            or meta.get("llm_called")
            or str(meta.get("executor_type") or "").lower() in {"llm", "hybrid", "llm_native"}
        ),
        "rule_family": safe_code(meta.get("family_key") or meta.get("executor_key")),
        "model_failure_diagnostics": safe_mfd,
    }


def _extract_non_table_material_fingerprints(fresh: Mapping[str, Any] | Dict[str, Any]) -> Dict[str, Any]:
    """Hash all non-table consumed material surfaces (optional_views, programmatic_sources, queries, documents, read_contract)."""
    opt_views = fresh.get("optional_views") or {}
    opt_view_summary = {
        k: {
            "type": type(v).__name__,
            "count": (len(v) if isinstance(v, (list, dict)) else None),
            "hash": stable_hash(v),
        }
        for k, v in sorted(opt_views.items())
    }
    prog_sources = fresh.get("programmatic_sources") or {}
    prog_summary = {
        k: {
            "count": (len(v) if isinstance(v, (list, dict)) else None),
            "hash": stable_hash(v),
        }
        for k, v in sorted(prog_sources.items())
    }
    queries = fresh.get("queries") or {}
    docs = fresh.get("documents") or {}
    read_contract = fresh.get("read_contract") or {}
    return {
        "protocol": fresh.get("protocol"),
        "clinical_material_policy": fresh.get("clinical_material_policy"),
        "optional_views": opt_view_summary,
        "optional_views_hash": stable_hash(opt_views),
        "programmatic_sources_count": len(prog_sources),
        "programmatic_sources_hash": stable_hash(prog_sources),
        "programmatic_sources_keys": sorted(prog_sources.keys()),
        "queries_count": len(queries),
        "queries_hash": stable_hash(queries),
        "documents_hash": stable_hash(docs),
        "read_contract_hash": stable_hash(read_contract),
    }


def _create_isolated_sqlite_store(db_path: Path, sa_module: Any, CanonicalResultStore: Any) -> Tuple[Any, Any, Any]:
    if db_path.exists():
        db_path.unlink()
    engine = sa_module.create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    metadata = sa_module.MetaData()
    table = sa_module.Table(
        "luxian_0609_record_result_envelopes",
        metadata,
        sa_module.Column("id", sa_module.String(64), primary_key=True),
        sa_module.Column("job_id", sa_module.String(64), nullable=False),
        sa_module.Column("root_job_id", sa_module.String(64), nullable=False),
        sa_module.Column("created_by", sa_module.String(64), nullable=True),
        sa_module.Column("record_id", sa_module.String(128), nullable=False),
        sa_module.Column("institute_id", sa_module.String(128), nullable=False),
        sa_module.Column("patient_id", sa_module.String(128), nullable=False),
        sa_module.Column("visit_id", sa_module.String(128), nullable=False),
        sa_module.Column("rule_set_key", sa_module.String(64), nullable=False),
        sa_module.Column("rule_set_version", sa_module.String(64), nullable=False),
        sa_module.Column("envelope_json", sa_module.Text, nullable=False),
        sa_module.Column("result_count", sa_module.Integer, nullable=False),
        sa_module.Column("created_at", sa_module.DateTime, nullable=False),
        sa_module.Column("updated_at", sa_module.DateTime, nullable=False),
    )
    metadata.create_all(engine)
    return engine, table, CanonicalResultStore(table)


def main() -> None:
    parser = argparse.ArgumentParser(description="Luxian 0609 27-case regression baseline runner")
    parser.add_argument("--repo", required=True, help="Path to combined repo root")
    parser.add_argument("--tag", required=True, help="Run tag (e.g. fix_reg02)")
    parser.add_argument("--out", required=True, help="Output directory for JSON and isolated SQLite DB")
    parser.add_argument("--env-file", default=os.environ.get("MEDQC_BASELINE_ENV_FILE", ""), help="Local protected .env path")
    parser.add_argument("--material-dir", default=os.environ.get("QC_CASE_MATERIAL_DIR", ""), help="Local protected case-materials dir")
    parser.add_argument("--cases", default="all", help="all or comma-separated C01,C06,...")
    parser.add_argument("--rules", default="all", help="all or comma-separated LX0609-... rule_ids")
    parser.add_argument("--case-rules-json", default="", help="Optional JSON file mapping Cxx -> [rule_ids]")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--round", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--capture-only", action="store_true", help="Only capture and export material fingerprints (no LLM calls)")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    repo = Path(args.repo).resolve()
    backend = repo / "apps" / "medqc-web" / "backend"
    assert backend.is_dir(), f"Backend not found: {backend}"

    env_path = Path(args.env_file) if args.env_file else (
        Path.home() / ".gemini/antigravity/scratch/medqc-patient-panorama-brief/apps/medqc-web/backend/.env"
    )
    material_root = Path(args.material_dir) if args.material_dir else (
        Path.home() / ".gemini/antigravity/scratch/medqc-remediation-copy/apps/medqc-web/backend/data/case-materials"
    )
    d = dotenv_values(env_path)
    url = d["DATABASE_URL"].replace("+psycopg2", "")
    u = urlsplit(url)
    assert u.hostname in ("localhost", "127.0.0.1") and u.path == "/medqc" and u.port == 5432

    for k, v in d.items():
        if v and k.startswith(("DB_", "LLM_", "LUXIAN_", "OUTBOUND_", "DASHSCOPE_", "JWT_")):
            os.environ[k] = v
    os.environ.update(
        ENV="development",
        DATABASE_URL=url,
        PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=20000",
        OTEL_ENABLED="false",
        QC_CASE_MATERIAL_DIR=str(material_root),
        MEDQC_CLINICAL_SOURCE_MODE="legacy_compat",
        LLM_ALLOW_MOCK_WHEN_UNCONFIGURED="false",
        LLM_API_KEY=d["DASHSCOPE_API_KEY"],
        DB_ECHO="false",
    )

    os.chdir(backend)
    sys.path.insert(0, str(backend))
    warnings.filterwarnings("ignore")
    logging.disable(logging.CRITICAL)

    import sqlalchemy as sa
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    @event.listens_for(Engine, "do_connect")
    def _enforce_ro(dialect, record, cargs, kw):
        if dialect.name == "postgresql":
            assert kw.get("host") in ("localhost", "127.0.0.1") and kw.get("dbname") == "medqc"
            kw["options"] = kw.get("options", "") + " -c default_transaction_read_only=on -c statement_timeout=20000"

    from app.database import clinical_connection as clinical
    from app.database.connection import engine as pg_engine
    from app.services import (
        case_material_snapshot as mats,
        clinical_sources as sources,
        qc_llm_client as qc,
        sichuan_workspace_batch_worker as w,
    )
    from app.services.bundles import assembly
    from app.services.case_material_capture import capture
    from app.services.custom_qc_workspace_service import CustomQCWorkspaceService
    from app.services.luxian_0609.llm_prompt_privacy import assert_no_known_identity_in_model_request
    from app.services.luxian_0609.rule_decision_settings import (
        capture_luxian_0609_task_runtime,
        capture_luxian_0609_task_settings,
    )
    from app.services.qc_workspace.canonical_result_store import (
        CanonicalResultStore,
        envelope_item_from_rule_result,
        validated_customer_explanation,
    )
    from app.services.qc_workspace.result_role_projection import project_saved_result
    from app.services.sichuan_qc_service import SichuanQCService

    with pg_engine.connect() as conn:
        assert conn.exec_driver_sql("show transaction_read_only").scalar() == "on"

    db = psycopg2.connect(
        url,
        options="-c default_transaction_read_only=on -c statement_timeout=15000 -c search_path=qc,sys,cdm,public,legacy",
        connect_timeout=5,
    )
    cur = db.cursor()
    cur.execute(
        "select id, filters_json::jsonb from custom_qc_batch_jobs where id=%s",
        (BASELINE_JOB_ID,),
    )
    jid, f_meta = cur.fetchone()
    cur.execute(
        "select sample, institute_id, patient_id, visit_id "
        "from validation_material_copies where batch_id=%s order by sample",
        (BASELINE_BATCH_ID,),
    )
    all_rows = cur.fetchall()
    db.close()

    assert len(all_rows) == 27, f"Expected 27 cases, got {len(all_rows)}"
    all_rule_ids = list(f_meta["rule_ids"])
    assert len(all_rule_ids) == 52, f"Expected 52 enabled rules, got {len(all_rule_ids)}"

    case_rules_map: Dict[str, List[str]] = {}
    if args.case_rules_json:
        case_rules_map = json.loads(Path(args.case_rules_json).read_text(encoding="utf-8"))
        selected_labels = set(case_rules_map.keys())
    elif args.cases == "all":
        selected_labels = {f"C{i:02d}" for i in range(1, 28)}
    else:
        selected_labels = {c.strip().upper() for c in args.cases.split(",") if c.strip()}

    default_rules = (
        all_rule_ids
        if args.rules == "all"
        else [r.strip().upper() for r in args.rules.split(",") if r.strip()]
    )

    rt = f_meta["lx0609_task_runtime"]
    base = rt["first_pass"]
    cfg = dict(
        api_endpoint=d["LLM_API_ENDPOINT"].rstrip("/"),
        api_key=d["DASHSCOPE_API_KEY"],
        provider_code="alibaba",
        model=d["LLM_MODEL"],
        timeout_seconds=args.timeout,
        allow_mock_when_unconfigured=False,
        source="env",
        endpoint_settings_snapshot={"providers": {}},
        custom_parameters={
            k: base[k]
            for k in ("temperature", "top_p", "max_tokens", "enable_thinking", "thinking_budget", "reasoning_effort")
        },
    )
    assert cfg["api_endpoint"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert cfg["model"] == "qwen4-35b-a3b"

    current_case_ctx: contextvars.ContextVar[Optional[Tuple[str, Tuple[str, ...]]]] = contextvars.ContextVar(
        "current_case_ctx", default=None
    )
    per_case_calls: Dict[str, List[Dict[str, Any]]] = {}
    orig_safe_post_json = qc.safe_post_json

    async def traced_safe_post_json(**kw):
        ctx = current_case_ctx.get()
        assert ctx is not None, "LLM call outside case identity scope"
        case_label, known_ids = ctx
        payload = kw["payload"]
        assert kw["url"] == cfg["api_endpoint"] + "/chat/completions"
        assert payload["model"] == base["model"]
        assert_no_known_identity_in_model_request(payload, known_ids)
        t0 = time.perf_counter()
        rec: Dict[str, Any] = {"status": "started"}
        per_case_calls.setdefault(case_label, []).append(rec)
        try:
            r = await orig_safe_post_json(**kw)
            dt = round(time.perf_counter() - t0, 3)
            choices = r.get("choices") or []
            usage = r.get("usage") or {}
            rec.update(
                status="ok" if choices else str(r.get("__status__") or "unavailable"),
                finish_reason=(choices[0].get("finish_reason") if choices else None),
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                total_tokens=int(usage.get("total_tokens") or 0),
                exact_model=(r.get("model") == base["model"]),
                latency_s=dt,
            )
            return r
        except Exception as ex:
            rec.update(status=type(ex).__name__, latency_s=round(time.perf_counter() - t0, 3))
            raise

    qc.safe_post_json = traced_safe_post_json

    svc = SichuanQCService(cfg, adjudicator_config=cfg).isolated_luxian_0609_runtime(single_record=False)
    settings = w.resolve_mainline_rule_decision_settings(w.get_settings())
    now_rt = capture_luxian_0609_task_runtime(svc)
    now_flags = capture_luxian_0609_task_settings(settings)["flags"]

    collector = w._Luxian0609IdentityCollector()
    ws = CustomQCWorkspaceService(readonly=True)

    prepared: List[Dict[str, Any]] = []
    capture_meta: List[Dict[str, Any]] = []
    t_prep0 = time.perf_counter()

    for sample_no, inst_id, pat_id, visit_id in all_rows:
        label = str(sample_no).strip().upper()
        mr_no_tag = "359787" if visit_id == ICU_359787_VISIT_ID else label
        if label not in selected_labels:
            continue
        key = (inst_id, pat_id, visit_id)
        fr = w.CaseRef(*key)
        snap = next(x for x in f_meta["record_evaluation_snapshot"] if w.CaseRef.from_mapping(x) == fr)
        refs = [fr.as_dict()]
        source = sources.new_task_source(dict(sample_pool_id=f_meta["sample_pool_id"], record_refs=refs))
        with clinical.selected(source):
            recs = ws.collect_records(
                scope="all",
                department=None,
                doctor=None,
                date_field="admission",
                start_date=None,
                end_date=None,
                keyword=None,
                record_refs=refs,
                _private_identity_collector=collector.capture,
            )
            assert len(recs) == 1 and w.CaseRef.from_mapping(recs[0]) == fr
            rec = w.apply_frozen_clinical_scene(recs[0], snap)
            collector.capture_hydrated_record(rec)
            provider = collector.provider_for_case(fr)
            known_ids = tuple(provider()) + tuple(fr[1:])
            fresh = capture(identity=key)
            fresh["fingerprint"] = mats.fingerprint(fresh)
            fresh_tables = {k: len(v) for k, v in (fresh.get("tables") or {}).items()}
            fresh_cols = {k: sorted(v) for k, v in sorted((fresh.get("columns") or {}).items())}
            table_hashes = {k: stable_hash(fresh["tables"].get(k, [])) for k in sorted(fresh.get("tables") or {})}
            non_table_fp = _extract_non_table_material_fingerprints(fresh)

            resolved_scene = "final" if str(rec.get("scope") or snap.get("record_scene") or "") == "final" else "running"
            record_scene_str = str(snap.get("record_scene") or resolved_scene)

            with mats.activate(fresh):
                b = assembly._assemble_scene_bundle(scene=resolved_scene, source_schema=fresh["schema"], **refs[0])
                b.update(
                    scene=resolved_scene,
                    scene_resolution=dict(
                        query_scope="all",
                        record_scene=record_scene_str,
                        resolved_scene=resolved_scene,
                        attempted_scenes=[resolved_scene],
                        loaded_scene=resolved_scene,
                        used_fallback=False,
                        resolution_status=w._workspace_scene_resolution_status(
                            record_scope=record_scene_str, resolved_scene=resolved_scene, loaded_scene=resolved_scene
                        ),
                    ),
                    evaluation_horizon_snapshot=dict(snap),
                )
                b.update(refs[0])
                bundle_consumed_fp = {
                    "medical_text_len": len(str(b.get("medical_text") or "")),
                    "medical_text_hash": stable_hash(b.get("medical_text") or ""),
                    "bundle_keys": sorted(b.keys()),
                    "evaluation_horizon": snap.get("evaluation_horizon"),
                    "evaluation_basis": snap.get("evaluation_basis"),
                    "resolution_status": snap.get("resolution_status"),
                }

            capture_meta.append(
                {
                    "case_id": label,
                    "mr_no_tag": mr_no_tag,
                    "record_scene": record_scene_str,
                    "resolved_scene": resolved_scene,
                    "schema": fresh.get("schema"),
                    "case_material_fingerprint": fresh["fingerprint"],
                    "table_row_counts": fresh_tables,
                    "table_columns": fresh_cols,
                    "table_hashes": table_hashes,
                    "non_table_materials": non_table_fp,
                    "bundle_consumed": bundle_consumed_fp,
                }
            )
            prepared.append(
                {
                    "label": label,
                    "mr_no_tag": mr_no_tag,
                    "fr": fr,
                    "fresh": fresh,
                    "snap": snap,
                    "source": source,
                    "provider": provider,
                    "known_ids": known_ids,
                    "bundle": b,
                    "rule_ids": case_rules_map.get(label, default_rules),
                }
            )

    prep_seconds = round(time.perf_counter() - t_prep0, 2)
    print(f"[{args.tag} r{args.round}] Prepared {len(prepared)} cases in {prep_seconds}s", flush=True)

    if args.capture_only:
        payload = sanitize_paths_in_obj(
            {
                "tag": args.tag,
                "mode": "capture_only",
                "prep_seconds": prep_seconds,
                "case_count": len(capture_meta),
                "capture_meta": capture_meta,
            }
        )
        out_json = out_dir / f"capture_{args.tag}.json"
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        json.loads(serialized)  # strict round-trip verification
        out_json.write_text(serialized, encoding="utf-8")
        collector.close()
        print(f"[{args.tag}] Capture-only saved to {out_json}", flush=True)
        return

    db_path = out_dir / f"{args.tag}_r{args.round}.db"
    sq_engine, sq_table, sq_store = _create_isolated_sqlite_store(db_path, sa, CanonicalResultStore)

    sem = asyncio.Semaphore(max(1, args.concurrency))
    case_outputs: Dict[str, Dict[str, Any]] = {}
    t_run0 = time.perf_counter()

    async def eval_one(item_prep: Dict[str, Any]) -> None:
        label = item_prep["label"]
        fr = item_prep["fr"]
        fresh = item_prep["fresh"]
        snap = item_prep["snap"]
        source = item_prep["source"]
        provider = item_prep["provider"]
        known_ids = item_prep["known_ids"]
        b = item_prep["bundle"]
        target_rules = item_prep["rule_ids"]
        per_case_calls[label] = []

        async with sem:
            t0 = time.perf_counter()
            token = current_case_ctx.set((label, known_ids))
            try:
                with (
                    clinical.selected(source),
                    w.luxian_0609_case_identity_scope(case_coordinates=tuple(fr), identity_provider=provider),
                    w.activate_task_reference_catalogs(f_meta, fr[0]),
                    mats.activate(fresh),
                ):
                    resp = await svc.evaluate_running_final_bundle_input(
                        bundle=b,
                        rule_ids=target_rules,
                        bucket_strategy=f_meta["bucket_strategy"],
                        quality_profile=f_meta["quality_profile"],
                        batch_output_mode=f_meta["batch_output_mode"],
                        enable_selective_refine=bool(f_meta["enable_selective_refine"]),
                        refine_confidence_threshold=f_meta["refine_confidence_threshold"],
                        max_refine_candidates=f_meta["max_refine_candidates"],
                        use_execution_cache=False,
                        rule_set_key=f_meta["rule_set_key"],
                        evaluation_as_of_date=(
                            snap["evaluation_horizon"]
                            if snap["evaluation_basis"] == "task_frozen_date"
                            and snap["resolution_status"] == "resolved"
                            else None
                        ),
                        evaluation_horizon_policy=w.resolve_record_evaluation_horizon_policy(snap),
                        evaluation_horizon_unavailable_reason=w.resolve_record_evaluation_horizon_unavailable_reason(snap),
                        task_settings=settings,
                    )
            finally:
                current_case_ctx.reset(token)

            elapsed_s = round(time.perf_counter() - t0, 2)
            eval_items = list(resp.get("evaluation_results") or [])
            by_rule = {
                str(it.get("rule_id") or it.get("rule_code") or "").strip().upper(): dict(it)
                for it in eval_items
                if str(it.get("rule_id") or it.get("rule_code") or "").strip()
            }

            deliverable_raw_items: List[Dict[str, Any]] = []
            sanitized_rules: Dict[str, Dict[str, Any]] = {}

            with w.activate_task_reference_catalogs(f_meta, fr[0]):
                for rid in target_rules:
                    raw = by_rule.get(rid)
                    if raw is None:
                        sanitized_rules[rid] = {
                            "rule_id": rid,
                            "status": "not_returned",
                            "reason_code": "result_missing",
                            "is_compliant": None,
                            "contract_ok": False,
                            "contract_error": "result_missing",
                            "persisted": False,
                            "admin_readback_ok": False,
                            "doctor_readback_ok": False,
                            "doctor_visible": False,
                            "doctor_leak_check_ok": True,
                        }
                        continue

                    status = str(raw.get("status") or raw.get("result_status") or "").strip().lower()
                    reason_code = safe_code(raw.get("reason_code"))
                    contract_ok = True
                    contract_err = None
                    if status not in {"technical_error", "uncertain"}:
                        try:
                            validated_customer_explanation(raw, rule_id=rid, status=status)
                        except Exception as ex:
                            contract_ok = False
                            contract_err = f"customer_result_contract_violation:{type(ex).__name__}"
                    else:
                        contract_ok = False
                        contract_err = f"undeliverable_status:{status}"

                    if contract_ok:
                        item_for_store = dict(raw)
                        item_for_store.update(
                            institute_id=fr.institute_id,
                            patient_id=fr.patient_id,
                            visit_id=fr.visit_id,
                            record_id=fr.visit_id,
                            rule_id=rid,
                            rule_code=rid,
                            customer_rule_id=rid,
                            qc_point_id=rid,
                            result_status=status,
                            display_status=status,
                            is_compliant=(True if status == "compliant" else False if status == "non_compliant" else None),
                            case_material_fingerprint=fresh["fingerprint"],
                        )
                        deliverable_raw_items.append(item_for_store)

                    effective_status = (
                        "technical_failure"
                        if (status in {"technical_error", "uncertain"} or not contract_ok)
                        else status
                    )
                    effective_reason = (
                        "customer_result_contract_violation"
                        if (contract_err and contract_err.startswith("customer_result_contract_violation"))
                        else reason_code
                    )

                    sanitized_rules[rid] = {
                        "rule_id": rid,
                        "status": effective_status,
                        "raw_status": status,
                        "reason_code": effective_reason,
                        "is_compliant": raw.get("is_compliant"),
                        "contract_ok": contract_ok,
                        "contract_error": contract_err,
                        "persisted": False,
                        "admin_readback_ok": False,
                        "doctor_readback_ok": False,
                        "doctor_visible": False,
                        "doctor_leak_check_ok": True,
                        **_extract_doc_ref_summary(raw),
                        **_extract_gap_and_diag(raw),
                    }

            persist_job_id = f"reg-{args.tag}-r{args.round}-{label}"
            persist_ok = False
            persist_error = None

            if deliverable_raw_items:
                delivered_rids = [it["rule_id"] for it in deliverable_raw_items]
                job_row = {
                    "id": persist_job_id,
                    "parent_job_id": persist_job_id,
                    "created_by": "regression_harness",
                    "filters_json": json.dumps(
                        {
                            "rule_set_key": f_meta["rule_set_key"],
                            "rule_set_version": f_meta.get("rule_set_version") or "v1",
                            "rule_ids": delivered_rids,
                            "scoped_customer_rule_ids": delivered_rids,
                            "record_refs": [fr.as_dict()],
                            "lx0609_reference_catalogs": f_meta.get("lx0609_reference_catalogs"),
                        },
                        ensure_ascii=False,
                    ),
                }
                try:
                    with Session(sq_engine) as sess:
                        sq_store.replace_for_job(
                            sess,
                            job_row=job_row,
                            items=deliverable_raw_items,
                            now=datetime.now(timezone.utc),
                            projector=lambda x: envelope_item_from_rule_result(
                                x,
                                hmac_key="regression-test-key",
                            ),
                            projection_key="regression-test-key",
                        )
                        sess.commit()
                    persist_ok = True
                except Exception as ex:
                    persist_error = f"{type(ex).__name__}: {str(ex)[:200]}"

            calls = per_case_calls.get(label, [])
            case_outputs[label] = {
                "case_id": label,
                "mr_no_tag": item_prep["mr_no_tag"],
                "case_material_fingerprint": fresh["fingerprint"],
                "elapsed_s": elapsed_s,
                "llm_call_count": len(calls),
                "llm_http_counts": dict(Counter(c.get("status") for c in calls)),
                "llm_finish_reasons": dict(Counter(c.get("finish_reason") for c in calls if c.get("finish_reason"))),
                "llm_prompt_tokens": sum(c.get("prompt_tokens", 0) for c in calls),
                "llm_completion_tokens": sum(c.get("completion_tokens", 0) for c in calls),
                "llm_total_tokens": sum(c.get("total_tokens", 0) for c in calls),
                "persist_job_id": persist_job_id,
                "persist_ok": persist_ok,
                "persist_error": persist_error,
                "status_counts": dict(Counter(r["status"] for r in sanitized_rules.values())),
                "rules": sanitized_rules,
                "_fr": fr.as_dict(),
                "_delivered_rids": [it["rule_id"] for it in deliverable_raw_items],
            }
            print(
                f"[{args.tag} r{args.round}] {label} ({item_prep['mr_no_tag']}) done in {elapsed_s}s | calls={len(calls)} | persist={persist_ok} | {case_outputs[label]['status_counts']}",
                flush=True,
            )

    async def _run_all() -> None:
        await asyncio.gather(*(eval_one(p) for p in prepared))

    asyncio.run(_run_all())
    total_run_s = round(time.perf_counter() - t_run0, 2)

    # Restart simulation + Admin/Doctor dual-role readback verification
    sq_engine.dispose()
    sq_engine2 = sa.create_engine(f"sqlite:///{db_path.as_posix()}", future=True)
    sq_store2 = CanonicalResultStore(sq_table)
    with Session(sq_engine2) as sess2:
        for label, co in case_outputs.items():
            fr_d = co.pop("_fr")
            delivered_rids = co.pop("_delivered_rids")
            if not co["persist_ok"]:
                continue
            loaded = sq_store2.load_selected(
                sess2,
                root_job_id=co["persist_job_id"],
                institute_id=fr_d["institute_id"],
                patient_id=fr_d["patient_id"],
                visit_id=fr_d["visit_id"],
                rule_set_key=f_meta["rule_set_key"],
                rule_set_version=f_meta.get("rule_set_version") or "v1",
                job_id=co["persist_job_id"],
            )
            loaded_items = list(loaded.get("items") or [])
            admin_proj = project_saved_result({"items": loaded_items}, restricted=False, single_record=True)
            doctor_proj = project_saved_result({"items": loaded_items}, restricted=True, single_record=True)
            admin_by_rid = {
                str(x.get("rule_id") or x.get("rule_code") or "").upper(): x
                for x in (admin_proj.get("items") or [])
            }
            doctor_by_rid = {
                str(x.get("rule_id") or x.get("rule_code") or "").upper(): x
                for x in (doctor_proj.get("items") or [])
            }
            co["admin_readback_count"] = len(admin_by_rid)
            co["doctor_readback_count"] = len(doctor_by_rid)
            leak_keys = {
                "patient_id",
                "patient_name",
                "visit_id",
                "institute_id",
                "data_gap_details",
                "model_failure_diagnostics",
            }
            for rid in delivered_rids:
                rinfo = co["rules"][rid]
                rinfo["persisted"] = rid in admin_by_rid
                rinfo["admin_readback_ok"] = (
                    rid in admin_by_rid and str(admin_by_rid[rid].get("status") or "").lower() == rinfo["status"]
                )
                rinfo["doctor_visible"] = rid in doctor_by_rid
                rinfo["doctor_readback_ok"] = (rid in doctor_by_rid) if rinfo["status"] == "non_compliant" else (rid not in doctor_by_rid)
                if rid in doctor_by_rid:
                    rinfo["doctor_leak_check_ok"] = len(leak_keys.intersection(doctor_by_rid[rid].keys())) == 0
    sq_engine2.dispose()
    collector.close()

    agg_status: Counter[str] = Counter()
    total_calls = 0
    total_tokens = 0
    for co in case_outputs.values():
        agg_status.update(co["status_counts"])
        total_calls += co["llm_call_count"]
        total_tokens += co["llm_total_tokens"]

    out_payload = sanitize_paths_in_obj(
        {
            "tag": args.tag,
            "round": args.round,
            "model": cfg["model"],
            "api_endpoint": cfg["api_endpoint"],
            "timeout_seconds": args.timeout,
            "concurrency": args.concurrency,
            "runtime_params": cfg["custom_parameters"],
            "runtime_diffs_vs_baseline": {
                k: [x for x in set(rt[k]) | set(now_rt[k]) if rt[k].get(x) != now_rt[k].get(x)]
                for k in ("first_pass", "adjudicator")
            },
            "settings_diffs_vs_baseline": [
                k for k, v in f_meta["lx0609_task_settings"]["flags"].items() if now_flags.get(k) != v
            ],
            "prep_seconds": prep_seconds,
            "run_seconds": total_run_s,
            "case_count": len(case_outputs),
            "rule_item_count": sum(len(co["rules"]) for co in case_outputs.values()),
            "status_totals": dict(agg_status),
            "total_llm_calls": total_calls,
            "total_llm_tokens": total_tokens,
            "capture_meta": capture_meta,
            "cases": {k: case_outputs[k] for k in sorted(case_outputs.keys())},
        }
    )

    out_json = out_dir / f"results_{args.tag}_r{args.round}.json"
    serialized = json.dumps(out_payload, ensure_ascii=False, indent=2)
    json.loads(serialized)  # strict validation before writing
    out_json.write_text(serialized, encoding="utf-8")
    print(
        f"[{args.tag} r{args.round}] COMPLETE in {total_run_s}s | items={out_payload['rule_item_count']} | calls={total_calls} | tokens={total_tokens} | totals={dict(agg_status)}",
        flush=True,
    )


if __name__ == "__main__":
    main()

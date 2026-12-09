"""Tests for read-only LX0609 material and 52-rule health audit script."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest


def _load_audit_module():
    script_path = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "audit_luxian_0609_material_and_rule_health.py"
    )
    spec = importlib.util.spec_from_file_location("audit_luxian_0609_material_and_rule_health", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_analyze_batch_rule_health_classifies_anomalies_without_phi():
    mod = _load_audit_module()
    visit_map = {"v1": "#01", "v2": "#02", "v3": "#03"}
    items = []
    # Rule A: 100% non_compliant (0 compliant) across 3 visits -> high_non_compliant_rules
    for v in ("v1", "v2", "v3"):
        items.append(
            {
                "visit_id": v,
                "rule_code": "LX0609-05-01-03",
                "rule_name": "抗菌药物：48至72小时内无效果评价",
                "result_status": "non_compliant",
                "reason_code": "threshold_exceeded",
                "patient_name": "SENSITIVE_NAME_SHOULD_NOT_LEAK",
            }
        )
    # Rule B: zero effective (3/3 data_gap)
    for v in ("v1", "v2", "v3"):
        items.append(
            {
                "visit_id": v,
                "rule_code": "LX0609-10-01-01",
                "rule_name": "交接班记录：经治医师变更",
                "result_status": "data_gap",
                "reason_code": "required_field_missing",
            }
        )
    # Rule C: never triggered (3/3 not_applicable)
    for v in ("v1", "v2", "v3"):
        items.append(
            {
                "visit_id": v,
                "rule_code": "LX0609-05-02-01",
                "rule_name": "恶性肿瘤化学治疗记录",
                "result_status": "not_applicable",
                "reason_code": "trigger_absent_complete",
            }
        )
    # Rule D: placeholder (all not_executed) -> excluded from active count
    for v in ("v1", "v2", "v3"):
        items.append(
            {
                "visit_id": v,
                "rule_code": "LX0609-99-99-99",
                "rule_name": "未启用占位规则",
                "result_status": "not_executed",
            }
        )
    # Rule E: 1 technical_error + retry + slow latency on v2
    for v, st, retries, lat in (
        ("v1", "compliant", 0, 1.2),
        ("v2", "technical_error", 2, 25.5),
        ("v3", "compliant", 0, 1.5),
    ):
        items.append(
            {
                "visit_id": v,
                "rule_code": "LX0609-03-01-05",
                "rule_name": "会诊处置记录",
                "result_status": st,
                "reason_code": "unexpected_role_text" if st == "technical_error" else "ok",
                "pack_retry_attempts": retries,
                "first_result_latency": lat,
            }
        )

    report = mod.analyze_batch_rule_health(items, visit_label_map=visit_map)

    assert report["active_rule_count"] == 4
    assert report["placeholder_rule_count"] == 1
    assert report["total_visits"] == 3
    assert [r["rule_code"] for r in report["zero_effective_rules"]] == ["LX0609-10-01-01"]
    assert [r["rule_code"] for r in report["high_non_compliant_rules"]] == ["LX0609-05-01-03"]
    assert report["high_non_compliant_rules"][0]["compliant"] == 0
    assert [r["rule_code"] for r in report["never_triggered_rules"]] == ["LX0609-05-02-01"]
    assert [r["rule_code"] for r in report["technical_error_rules"]] == ["LX0609-03-01-05"]
    assert [r["rule_code"] for r in report["unstable_or_slow_rules"]] == ["LX0609-03-01-05"]
    assert report["case_accounting_mismatches"] == []

    md = mod.render_markdown_report(material_report=None, rule_report=report, meta={"job_id": "job-1"})
    assert "SENSITIVE_NAME_SHOULD_NOT_LEAK" not in md
    assert "\u00b7" not in md
    assert "LX0609-05-01-03" in md
    assert "LX0609-10-01-01" in md
    assert "0 合规" in md


def test_analyze_batch_rule_health_detects_case_accounting_mismatch():
    mod = _load_audit_module()
    items = [
        {"visit_id": "v1", "rule_code": "R1", "rule_name": "规则1", "result_status": "compliant"},
        {"visit_id": "v2", "rule_code": "R1", "rule_name": "规则1", "result_status": "compliant"},
        # Duplicate R1 on v2
        {"visit_id": "v2", "rule_code": "R1", "rule_name": "规则1", "result_status": "non_compliant"},
        {"visit_id": "v3", "rule_code": "R1", "rule_name": "规则1", "result_status": "compliant"},
    ]
    report = mod.analyze_batch_rule_health(items, visit_label_map={"v1": "#01", "v2": "#02", "v3": "#03"})
    assert len(report["case_accounting_mismatches"]) == 1
    assert report["case_accounting_mismatches"][0]["case"] == "#02"
    assert report["case_accounting_mismatches"][0]["duplicate_rules"] == ["R1"]


def test_safe_ident_rejects_sql_injection():
    mod = _load_audit_module()
    assert mod._require_safe_ident("pdfmat_0123456789ab", "schema") == "pdfmat_0123456789ab"
    with pytest.raises(ValueError):
        mod._require_safe_ident("public; DROP TABLE users;--", "schema")

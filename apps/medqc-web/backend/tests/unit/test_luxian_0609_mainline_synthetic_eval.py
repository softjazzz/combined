from __future__ import annotations

import csv
import importlib.util
from pathlib import Path

import pytest
from tests.luxian_0609_identity_test_support import published_rule_ids


ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = ROOT / "scripts" / "qc" / "run_luxian_0609_mainline_synthetic_eval.py"
BUILD_SCRIPT_PATH = (
    ROOT / "backend" / "scripts" / "build_luxian_0609_0426_synthetic_v3.py"
)


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "run_luxian_0609_mainline_synthetic_eval", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_build_script():
    spec = importlib.util.spec_from_file_location(
        "build_luxian_0609_0426_synthetic_v3_for_eval", BUILD_SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_v3_visit_uses_v3_institute_instead_of_legacy_v1_default() -> None:
    module = _load_script()

    assert (
        module.resolve_synthetic_institute_id("LX0609_0426_SYN_V3_001")
        == "LX0609_0426_SYN_V3"
    )
    assert (
        module.resolve_synthetic_institute_id("LX0609_SYN_001") == "LX0609_SYN"
    )
    assert (
        module.resolve_synthetic_institute_id(
            "LX0609_0426_SYN_V3_001", "CUSTOM_INSTITUTE"
        )
        == "CUSTOM_INSTITUTE"
    )


def test_unknown_synthetic_visit_requires_explicit_institute() -> None:
    module = _load_script()

    with pytest.raises(ValueError, match="请显式传入 --institute-id"):
        module.resolve_synthetic_institute_id("UNKNOWN_SYN_001")


def test_defined_only_matrix_excludes_current_pending_rules(tmp_path: Path) -> None:
    module = _load_script()
    matrix_path = tmp_path / "validation-matrix.csv"
    with matrix_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=("visit_id", "rule_id", "expected_status")
        )
        writer.writeheader()
        for index, rule_id in enumerate(published_rule_ids(1, 75), start=1):
            writer.writerow(
                {
                    "visit_id": f"LX0609_0426_SYN_V3_{index:03d}",
                    "rule_id": rule_id,
                    "expected_status": "compliant",
                }
            )

    grouped = module.load_validation_matrix(matrix_path, defined_only=True)
    selected_rule_ids = {
        rule_id for visit_rules in grouped.values() for rule_id in visit_rules
    }

    from app.services.luxian_0609.phase_scope import load_luxian_0609_phase_scope

    # 合成矩阵消费当前执行范围，暂停规则仍在目录中但不得进入执行选择。
    current = {entry.rule_id for entry in load_luxian_0609_phase_scope()
               if entry.catalog_registered and entry.phase_status == "phase_1_target"}
    assert selected_rule_ids == set(published_rule_ids(1, 75)) & current
    assert selected_rule_ids.isdisjoint(
        {
            "LX0609-03-01-02",
            "LX0609-03-01-03",
            "LX0609-04-02-04",
            "LX0609-04-02-06",
            "LX0609-04-04-01",
            "LX0609-04-04-02",
            "LX0609-05-03-01",
            "LX0609-07-04-02",
            "LX0609-08-01-03",
            "LX0609-09-02-01",
        }
    )


def test_validation_matrix_summary_separates_rules_from_assertions() -> None:
    module = _load_script()

    summary = module.summarize_validation_matrix(
        {
            "LX0609_0426_SYN_V3_001": {
                "LX0609-01-01-01": "compliant",
                "LX0609-01-02-01": "non_compliant",
            },
            "LX0609_0426_SYN_V3_002": {
                "LX0609-01-01-01": "non_compliant",
            },
        }
    )

    assert summary == {
        "visit_count": 2,
        "unique_rule_count": 2,
        "assertion_count": 3,
    }


def test_mainline_eval_can_consume_the_37_gold_acceptance_contracts(
    tmp_path: Path,
) -> None:
    module = _load_script()
    build_module = _load_build_script()
    contracts = build_module.build_gold_acceptance_contracts()
    matrix_path = tmp_path / "gold-validation-matrix.csv"
    with matrix_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=("visit_id", "rule_id", "expected_status")
        )
        writer.writeheader()
        for contract in contracts:
            writer.writerow(
                {
                    "visit_id": (
                        "LX0609_0426_SYN_V3_"
                        f"{int(contract['case_index']):03d}"
                    ),
                    "rule_id": contract["rule_id"],
                    "expected_status": contract["expected_status"],
                }
            )

    grouped = module.load_validation_matrix(matrix_path, defined_only=False)
    summary = module.summarize_validation_matrix(grouped)

    assert summary == {
        "visit_count": 10,
        "unique_rule_count": 37,
        "assertion_count": 37,
    }

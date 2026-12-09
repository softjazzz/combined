from __future__ import annotations

import pytest

from scripts.run_luxian_0609_quality_gate import (
    GateExecution,
    GateSpec,
    _PR_NO_MODEL_GATES,
    _parse_args,
    gate_environment,
    run_gate_subprocess,
    run_luxian_0609_quality_gate,
)


@pytest.mark.unit
def test_planned_changed_no_model_cli_is_supported_conservatively() -> None:
    args = _parse_args(["--changed", "--no-model"])

    assert args.profile == "pr-no-model"
    assert args.changed is True
    assert args.no_model is True


@pytest.mark.unit
def test_quality_gate_rejects_unknown_profile_with_safe_configuration_error() -> None:
    summary, exit_code = run_luxian_0609_quality_gate(
        profile="unknown-profile",
        command_runner=lambda _gate: (_ for _ in ()).throw(
            AssertionError("runner must not be called")
        ),
    )

    assert exit_code == 2
    assert summary == {
        "schema_version": "lx0609-quality-gate-v1",
        "profile": "unknown-profile",
        "passed": False,
        "exit_code": 2,
        "duration_ms": 0,
        "gates": [],
        "metrics": {
            "passed_tests": 0,
            "failed_tests": 0,
            "timeout_count": 0,
        },
        "failures": [
            {
                "gate": "configuration",
                "failure_kind": "unknown_profile",
            }
        ],
    }


@pytest.mark.unit
def test_pr_no_model_profile_runs_all_fast_gates_and_aggregates_safe_metrics() -> None:
    executed: list[str] = []

    def runner(gate):
        executed.append(gate.name)
        return GateExecution(
            return_code=0,
            duration_ms=100,
            passed_tests=10,
        )

    summary, exit_code = run_luxian_0609_quality_gate(
        profile="pr-no-model",
        command_runner=runner,
    )

    assert exit_code == 0
    assert executed == [
        "rule_contract",
        "native_executors",
        "mainline_aggregation",
        "extended_regression",
    ]
    assert summary["passed"] is True
    assert summary["duration_ms"] == 400
    assert summary["metrics"] == {
        "passed_tests": 40,
        "failed_tests": 0,
        "timeout_count": 0,
    }
    assert summary["failures"] == []
    assert [gate["name"] for gate in summary["gates"]] == executed


@pytest.mark.unit
def test_quality_failure_uses_controlled_reason_without_raw_process_output() -> None:
    executions = 0

    def runner(_gate):
        nonlocal executions
        executions += 1
        if executions == 1:
            return GateExecution(
                return_code=1,
                duration_ms=25,
                failed_tests=1,
            )
        return GateExecution(return_code=0, duration_ms=10, passed_tests=2)

    summary, exit_code = run_luxian_0609_quality_gate(
        profile="pr-no-model",
        command_runner=runner,
    )

    assert exit_code == 1
    assert summary["passed"] is False
    assert summary["failures"] == [
        {"gate": "rule_contract", "failure_kind": "test_failure"}
    ]
    assert summary["metrics"] == {
        "passed_tests": 6,
        "failed_tests": 1,
        "timeout_count": 0,
    }
    assert "raw SQL Bearer_secret 13800138000" not in repr(summary)


@pytest.mark.unit
def test_subprocess_gate_extracts_only_safe_pytest_counts() -> None:
    captured = {}

    class Completed:
        returncode = 1
        stdout = "2 passed, 1 failed in 0.21s\nraw SQL Bearer_secret 13800138000"
        stderr = "patient_name=某患者"

    def process_runner(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return Completed()

    result = run_gate_subprocess(
        GateSpec(name="contract", args=("-m", "pytest", "example.py")),
        process_runner=process_runner,
    )

    assert result.return_code == 1
    assert result.passed_tests == 2
    assert result.failed_tests == 1
    assert "raw SQL" not in repr(result)
    assert "patient_name" not in repr(result)
    assert captured["command"][1:] == ["-m", "pytest", "example.py"]
    assert captured["kwargs"]["cwd"].name == "backend"
    assert captured["kwargs"]["timeout"] == 600
    assert captured["kwargs"]["env"]["DATABASE_URL"].startswith("sqlite:///")
    assert captured["kwargs"]["env"]["PYTHONHASHSEED"] == "0"


@pytest.mark.unit
def test_gate_environment_never_points_at_a_real_database() -> None:
    env = gate_environment(
        {"DATABASE_URL": "postgresql://real-host/db", "JWT_SECRET": "configured"},
        database_dir="/tmp/gate",
    )

    assert env["DATABASE_URL"] == "sqlite:////tmp/gate/lx0609-gate.db"
    assert env["JWT_SECRET"] == "configured"
    assert gate_environment({}, database_dir="/tmp/gate")["JWT_SECRET"]


@pytest.mark.unit
def test_subprocess_gate_does_not_join_test_name_suffix_with_next_line_summary() -> None:
    class Completed:
        returncode = 1
        stdout = "tests/unit/test_luxian_0609_023\nFAILED\n2 passed, 1 failed in 0.21s"
        stderr = ""

    result = run_gate_subprocess(
        GateSpec(name="contract", args=("-m", "pytest", "example.py")),
        process_runner=lambda _command, **_kwargs: Completed(),
    )

    assert result.passed_tests == 2
    assert result.failed_tests == 1


@pytest.mark.unit
def test_pr_no_model_gates_cover_every_luxian_0609_unit_test_file_exactly_once() -> None:
    from pathlib import Path

    unit_dir = Path(__file__).resolve().parent
    expected = {f"tests/unit/{path.name}" for path in unit_dir.glob("test_luxian_0609*.py")}
    gated = [arg for gate in _PR_NO_MODEL_GATES for arg in gate.args if arg.endswith(".py")]

    assert expected <= set(gated)
    assert len(gated) == len(set(gated))
    extended = next(gate for gate in _PR_NO_MODEL_GATES if gate.name == "extended_regression")
    assert "tests/unit/test_verify_consultation_family_acceptance.py" in extended.args
    assert extended.args.count("tests/unit/test_discharge_approval_safe_diagnostics.py") == 1
    assert extended.args.count("tests/unit/test_discharge_approval_structured_output.py") == 1
    assert extended.args.count("tests/unit/test_clinical_scene_admission.py") == 1
    assert extended.args[-2:] == ("-k", "not endpoint")


@pytest.mark.unit
def test_pr_no_model_rule_contract_gate_includes_evidence_snapshot_contract() -> None:
    rule_contract_gate = next(gate for gate in _PR_NO_MODEL_GATES if gate.name == "rule_contract")
    assert "tests/unit/test_luxian_0609_evidence_snapshot.py" in rule_contract_gate.args
    assert "tests/unit/test_luxian_0609_evidence_snapshot_provider.py" in rule_contract_gate.args
    assert "tests/unit/test_luxian_0609_engine.py" in rule_contract_gate.args
    assert "tests/unit/test_luxian_0609_execution_contract.py" in rule_contract_gate.args
    assert "tests/unit/test_luxian_0609_executor_registry.py" in rule_contract_gate.args
    assert "tests/unit/test_luxian_0609_decision_reducer.py" in rule_contract_gate.args
    assert "tests/unit/test_luxian_0609_customer_renderer.py" in rule_contract_gate.args
    mainline_gate = next(
        gate for gate in _PR_NO_MODEL_GATES if gate.name == "mainline_aggregation"
    )
    assert "tests/unit/test_settings_llm_env_alias.py" in mainline_gate.args
    assert "tests/unit/test_luxian_0609_preproduction_runner.py" in mainline_gate.args
    assert "tests/unit/test_luxian_0609_preproduction_api.py" in mainline_gate.args


@pytest.mark.unit
def test_accepted_golden_profile_is_separate_and_propagates_blocked_state() -> None:
    executed: list[str] = []

    def runner(gate):
        executed.append(gate.name)
        return GateExecution(return_code=3, duration_ms=5)

    summary, exit_code = run_luxian_0609_quality_gate(
        profile="accepted-golden",
        command_runner=runner,
    )

    assert exit_code == 1
    assert executed == ["accepted_golden"]
    assert summary["profile"] == "accepted-golden"
    assert summary["failures"] == [
        {"gate": "accepted_golden", "failure_kind": "blocked"}
    ]


def test_failed_test_lines_keep_node_and_error_type_without_message_body():
    from scripts.run_luxian_0609_quality_gate import failed_test_lines

    output = "\n".join((
        "FAILED tests/unit/test_a.py::test_x[case-1] - AssertionError: 患者张三 诊断不符",
        "ERROR tests/unit/test_b.py::test_y - FileNotFoundError: [Errno 2] /secret/path",
        "FAILED tests/unit/test_c.py::test_z",
        "FAILED tests/unit/test_a.py::test_x[case-1] - AssertionError: 重复",
        "普通输出 FAILED 不是摘要行",
    ))

    assert failed_test_lines(output) == [
        "FAILED tests/unit/test_a.py::test_x[case-1] [AssertionError]",
        "ERROR tests/unit/test_b.py::test_y [FileNotFoundError]",
        "FAILED tests/unit/test_c.py::test_z",
    ]


@pytest.mark.unit
def test_subprocess_gate_counts_only_final_pytest_summary_line() -> None:
    class Completed:
        returncode = 1
        stdout = (
            "WARNING merged 66 errors from replay\n"
            "log: 66 failed attempts retried in 3s\n"
            "FAILED tests/unit/test_x.py::test_a - AssertionError\n"
            "===== 7 failed, 8207 passed, 1 skipped, 61 warnings in 395.44s (0:06:35) ======\n"
        )
        stderr = ""

    result = run_gate_subprocess(
        GateSpec(name="contract", args=("-m", "pytest", "example.py")),
        process_runner=lambda command, **kwargs: Completed(),
    )

    assert result.passed_tests == 8207
    assert result.failed_tests == 7


@pytest.mark.unit
def test_core_and_sharded_extended_groups_cover_exact_full_pr_no_model_scope() -> None:
    core_executed: list[GateSpec] = []
    shard1_executed: list[GateSpec] = []
    shard2_executed: list[GateSpec] = []

    def _ok(bucket: list[GateSpec]):
        def _runner(gate: GateSpec) -> GateExecution:
            bucket.append(gate)
            return GateExecution(return_code=0, duration_ms=10, passed_tests=5)

        return _runner

    _, code_core = run_luxian_0609_quality_gate(
        profile="pr-no-model",
        gate_group="core",
        command_runner=_ok(core_executed),
    )
    _, code_s1 = run_luxian_0609_quality_gate(
        profile="pr-no-model",
        gate_group="extended",
        shard_index=1,
        shard_count=2,
        command_runner=_ok(shard1_executed),
    )
    _, code_s2 = run_luxian_0609_quality_gate(
        profile="pr-no-model",
        gate_group="extended",
        shard_index=2,
        shard_count=2,
        command_runner=_ok(shard2_executed),
    )

    assert (code_core, code_s1, code_s2) == (0, 0, 0)
    core_names = [gate.name for gate in core_executed]
    assert core_names == [
        "rule_contract",
        "native_executors",
        "mainline_aggregation",
    ]
    # 强制校验 core 与 extended 恰好构成 _PR_NO_MODEL_GATES 的互斥全覆盖划分，防止新增门禁静默漏跑。
    extended_unsharded: list[GateSpec] = []
    _, code_ext_full = run_luxian_0609_quality_gate(
        profile="pr-no-model",
        gate_group="extended",
        command_runner=_ok(extended_unsharded),
    )
    assert code_ext_full == 0
    extended_names = [gate.name for gate in extended_unsharded]
    assert not (set(core_names) & set(extended_names))
    assert [*core_names, *extended_names] == [gate.name for gate in _PR_NO_MODEL_GATES]
    assert [gate.name for gate in shard1_executed] == ["extended_regression_shard_1_of_2"]
    assert [gate.name for gate in shard2_executed] == ["extended_regression_shard_2_of_2"]

    shard1_files = [arg for arg in shard1_executed[0].args if arg.endswith(".py")]
    shard2_files = [arg for arg in shard2_executed[0].args if arg.endswith(".py")]
    full_extended = next(gate for gate in _PR_NO_MODEL_GATES if gate.name == "extended_regression")
    expected_extended = [arg for arg in full_extended.args if arg.endswith(".py")]
    assert shard1_files and shard2_files
    assert not (set(shard1_files) & set(shard2_files))
    assert set(shard1_files) | set(shard2_files) == set(expected_extended)
    assert len(shard1_files) + len(shard2_files) == len(expected_extended)
    assert shard1_executed[0].args[-2:] == ("-k", "not endpoint")
    assert shard2_executed[0].args[-2:] == ("-k", "not endpoint")


@pytest.mark.unit
def test_fail_fast_stops_immediately_on_first_failed_gate() -> None:
    executed: list[str] = []

    def runner(gate: GateSpec) -> GateExecution:
        executed.append(gate.name)
        return GateExecution(
            return_code=1 if gate.name == "rule_contract" else 0,
            duration_ms=10,
            failed_tests=1 if gate.name == "rule_contract" else 0,
        )

    summary, exit_code = run_luxian_0609_quality_gate(
        profile="pr-no-model",
        gate_group="core",
        fail_fast=True,
        command_runner=runner,
    )

    assert exit_code == 1
    assert executed == ["rule_contract"]
    assert summary["failures"] == [{"gate": "rule_contract", "failure_kind": "test_failure"}]


@pytest.mark.unit
def test_invalid_shard_options_fail_closed_with_configuration_error() -> None:
    for kwargs in (
        {"gate_group": "extended", "shard_index": 0, "shard_count": 2},
        {"gate_group": "extended", "shard_index": 3, "shard_count": 2},
        {"gate_group": "core", "shard_index": 1, "shard_count": 2},
    ):
        summary, exit_code = run_luxian_0609_quality_gate(
            profile="pr-no-model",
            command_runner=lambda _g: (_ for _ in ()).throw(AssertionError("should not run")),
            **kwargs,
        )
        assert exit_code == 2
        assert summary["failures"] == [{"gate": "configuration", "failure_kind": "invalid_shard"}]

    parsed = _parse_args([
        "--profile", "pr-no-model",
        "--gate-group", "extended",
        "--shard-index", "2",
        "--shard-count", "2",
        "--fail-fast",
    ])
    assert parsed.gate_group == "extended"
    assert parsed.shard_index == 2
    assert parsed.shard_count == 2
    assert parsed.fail_fast is True


@pytest.mark.unit
def test_core_group_automatically_picks_up_any_new_non_extended_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.run_luxian_0609_quality_gate as gate_mod

    extra_gate = GateSpec(name="future_contract_gate", args=("-m", "pytest", "tests/unit/test_future.py"))
    monkeypatch.setattr(gate_mod, "_PR_NO_MODEL_GATES", (*gate_mod._PR_NO_MODEL_GATES, extra_gate))
    executed: list[str] = []

    _, exit_code = run_luxian_0609_quality_gate(
        profile="pr-no-model",
        gate_group="core",
        command_runner=lambda g: (executed.append(g.name), GateExecution(return_code=0, duration_ms=1))[1],
    )

    assert exit_code == 0
    assert "future_contract_gate" in executed
    assert "extended_regression" not in executed

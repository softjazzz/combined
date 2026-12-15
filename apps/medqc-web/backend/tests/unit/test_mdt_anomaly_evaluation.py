"""S2 离线提名评测。只测程序候选，不推断模型判错或医师已阅。

在 backend 执行 PowerShell，-s 保留每例结果和分母。
$env:DATABASE_URL = "sqlite:///:memory:"
$env:JWT_SECRET = "synthetic-mdt-anomaly-evaluation-only-local"
$env:PYTHONIOENCODING = "utf-8"
python -B -m pytest -q -s --noconftest -p no:cacheprovider tests/unit/test_mdt_anomaly_evaluation.py
"""

from copy import deepcopy
from types import SimpleNamespace

from app.services.mdt_material.rules import nominate
from app.services.mdt_material.sources import SourceSet
from tests.unit.mdt_anomaly_cases import (
    CUTOFF,
    Case,
    Target,
    boundary_cases,
    numeric_cases,
    qualitative_cases,
    state_cases,
)


def run(case: Case):
    # 走真实的截止过滤、排序和 S2 提名入口。各轮不共享可变输入。
    snapshot = SimpleNamespace(documents=deepcopy(case.docs), cutoff_time=CUTOFF, warnings=())
    sources = SourceSet(
        {"drug_order": "empty"},
        deepcopy(list(case.labs)),
        deepcopy(list(case.exams)),
        [],
        "synthetic",
    )
    return nominate(snapshot, sources)["anomalies"]


def signature(alert):
    return Target(
        alert["kind"],
        alert["item"],
        tuple(alert["document_ids"]),
        tuple(alert["suspect_ids"]),
        tuple(alert["suspect_values"]),
    )


def test_synthetic_anomaly_evaluation():
    cases = [*numeric_cases(), *qualitative_cases(), *state_cases(), *boundary_cases()]
    assert len({case.key for case in cases}) == len(cases)
    targets = {case.key for case in cases if case.target is not None}
    assert 30 <= len(targets) <= 50
    assert {case.key for case in cases if case.key.endswith("-C")} == {key + "-C" for key in targets}

    # 同一例三次全部候选（含原始文案、定位、顺序）相等才算一致。准确性只按首轮计一次。
    rounds = [[run(case) for case in cases] for _ in range(3)]
    misses, false_alarms, extras, unstable = set(), set(), set(), set()
    print("\n病例 | 分组 | 场景 | 首轮 | 三轮一致")
    for case, first, second, third in zip(cases, *rounds, strict=True):
        if first != second or first != third:
            unstable.add(case.key)
        actual = [signature(alert) for alert in first]
        if case.target is None:
            status = "误报" if actual else "无报"
            if actual:
                false_alarms.add(case.key)
        else:
            status = "命中" if case.target in actual else "漏报"
            if case.target in actual:
                actual.remove(case.target)
            else:
                misses.add(case.key)
            if actual:
                extras.add(case.key)
                status += "+额外提名"
        print(
            case.key,
            case.group,
            "原始对照" if case.key.endswith("-C") else case.scenario,
            status,
            case.key not in unstable,
            sep=" | ",
        )
        if actual or case.key in misses:
            print("  预期", case.target, "实际", first)

    for group in ("数值", "定性", "状态", "全部"):
        subset = [case for case in cases if group == "全部" or case.group == group]
        positives = {case.key for case in subset if case.target is not None}
        controls = {case.key for case in subset if case.target is None}
        print(
            group,
            f"召回 {len(positives - misses)}/{len(positives)}",
            f"漏报 {len(positives & misses)}",
            f"对照误报 {len(controls & false_alarms)}/{len(controls)}",
            f"阳性额外提名病例 {len(positives & extras)}/{len(positives)}",
            f"三轮一致 {sum(c.key not in unstable for c in subset)}/{len(subset)}",
        )
    assert not unstable
    assert not false_alarms
    assert not extras
    assert not misses

"""合成输入与脱离预测侧的独立评价。"""

import json
from collections import Counter
from datetime import datetime, timedelta
from statistics import median
from medqc_ingest.clinical_roster import CASE_FIELDS
from roster import Stream, ACTIVE, time


def at(hours):
    return (
        datetime.fromisoformat("2026-04-10T12:00:00+08:00") + timedelta(hours=hours)
    ).isoformat()


def key(i):
    return ["DEMO_HOST", f"DEMO_P{i}", f"DEMO_V{i}"]


def binding(i, host=None):
    return dict(
        immutable=True,
        native=["DEMO_CLINICAL", *key(i)[1:]],
        host=host or key(i),
        seen=at(-3000),
        kind="binding",
    )


def event(i, kind, h, seen=None, **data):
    if kind in ("round", "note"):
        data.setdefault("body", "合成记录")
    return dict(
        immutable=True,
        native=binding(i)["native"],
        kind=kind,
        source={"lab": "cache_lab", "exam": "cache_exam"}.get(kind, "clinical"),
        key=f"DEMO_{kind}_{i}",
        at=at(h),
        seen=at(h if seen is None else seen),
        version=1,
        state="active",
        data=data,
    )


def sample():
    return [binding(i) for i in range(1, 13)] + [
        event(1, "admit", -96, department="演示内科"),
        event(1, "round", -4, body="复查血象"),
        event(1, "lab", -3, -1, result="合成结果"),
        event(1, "exam", -2, 2, report_id="DEMO_R"),
        event(2, "admit", -360),
        event(2, "note", -100),
        event(3, "admit", -1),
        event(4, "admit", -120),
        event(4, "exit_plan", -2),
        event(5, "admit", -84),
        event(5, "discharge", -26),
        event(5, "note", -40, -1),
        event(5, "lab", -2),
        event(6, "discharge", -20),
        event(6, "transfer", -10),
        event(7, "admit", -120),
        event(7, "note", -20),
        event(7, "discharge", -1, 4),
        event(8, "registration", -3),
        event(9, "admit", -1800),
        event(10, "order", -3, order_status="新开"),
        event(11, "registration", -1),
        event(12, "note", -2),
        event(13, "admit", -12),
        event(14, "admit", -2, 1),
    ]


def case(row):
    return tuple(row[k] for k in CASE_FIELDS)


def evaluate(snapshot, truth):
    # truth 为独立对照，不可回放的住院段不进入分母；未识别的真实在院仍计漏纳。
    predicted = {case(r) for r in snapshot["rows"] if r["status"] in ACTIVE}
    eligible = {k: v for k, v in truth.items() if v["replayable"]}
    inside = {k for k, v in eligible.items() if v["inside"]}
    selected = predicted & eligible.keys()
    tp = len(selected & inside)
    return dict(
        tp=tp,
        fp=len(selected - inside),
        fn=len(inside - selected),
        tn=len(eligible.keys() - selected - inside),
        precision=tp / len(selected) if selected else None,
        recall=tp / len(inside) if inside else None,
        not_replayable=len(truth) - len(eligible),
        unlabelled=len(predicted - truth.keys()),
        outside_old_missed=sum(not eligible[k]["old"] for k in inside - selected),
    )


def cache(snapshot, cohort, expected):
    # 分母由独立对照提供，expected 为同窗应到报告集合。禁止跨住院借用。
    answer = {}
    for src in ("cache_lab", "cache_exam"):
        visible = {
            (case(r), e["key"]): e
            for r in snapshot["rows"]
            if case(r) in cohort
            for e in r["materials"]
            if e["source"] == src
        }
        due = {(tuple(k), doc) for k, doc in expected[src] if tuple(k) in cohort}
        received = due & visible.keys()
        delays = [
            (time(visible[k]["seen"]) - time(visible[k]["at"])).total_seconds()
            for k in received
        ]
        answer[src] = dict(
            denominator=len(cohort),
            covered_visits=len({k for k, _ in received}),
            expected=len(due),
            received=len(received),
            missing=len(due - received),
            median_seconds=median(delays) if delays else None,
        )
    return answer


def experiment():
    # 明确的独立合成参考标签，不把近期活动当金标准。
    reference = {
        tuple(key(i)): dict(
            inside=i in (1, 2, 3, 4, 8, 9, 10, 13, 14),
            old=i in (1, 3, 4, 7, 8, 10, 11, 12),
            replayable=i != 12,
        )
        for i in range(1, 15)
    }
    stream = Stream()
    stream.append(sample())
    base = stream.snapshot(at(0))
    cohort = {k for k, v in reference.items() if v["inside"] and v["replayable"]}
    expected = {
        "cache_lab": [(key(1), "DEMO_lab_1"), (key(2), "DEMO_lab_2")],
        "cache_exam": [(key(1), "DEMO_exam_1")],
    }
    series = []
    for h in (0, 1, 2, 3, 4, 24, 48):
        view = stream.snapshot(at(h))
        states = {case(r): r["status"] for r in view["rows"]}
        series.append(
            dict(
                as_of=at(h),
                exit_case=states[tuple(key(7))],
                counts=Counter(states.values()),
                cache=cache(view, cohort, expected),
            )
        )
    first = next(point for point in series if point["exit_case"] == "OUT")
    return dict(
        metrics=evaluate(base, reference),
        exit_delay_hours=(time(first["as_of"]) - time(at(-1))).total_seconds() / 3600,
        sequence=series,
    )


if __name__ == "__main__":
    print(json.dumps(experiment(), ensure_ascii=False, indent=2))

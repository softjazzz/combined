"""仅本机合成事件流。SQLite 内存账本不接收外部数据库地址。"""

import csv
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from medqc_ingest.clinical_roster import (
    CASE_FIELDS,
    NATIVE_FIELDS,
    load_roster_bindings,
)
from medqc_ingest.domain import canonical_json, sha256_hex, IngestError
from medqc_ingest.supply_versions import check_change, order_conflict

ACTIVE = {"HIGH", "POSSIBLE", "NEW"}
SOURCES = {"clinical", "cache_lab", "cache_exam"}
KINDS = {
    "first",
    "surgery",
    "registration",
    "admit",
    "discharge",
    "order",
    "note",
    "round",
    "consult",
    "transfer",
    "lab",
    "exam",
    "exit_plan",
}
HOUR = timedelta(hours=1)


def time(value):
    t = datetime.fromisoformat(value)
    if t.utcoffset() != 8 * HOUR or t.isoformat(timespec="seconds") != value:
        raise ValueError("clock")
    return t


def identity(key):
    if (
        not isinstance(key, (list, tuple))
        or len(key) != 3
        or not all(isinstance(x, str) and x.startswith("DEMO_") for x in key)
    ):
        raise ValueError("synthetic_only")
    return tuple(key)


def resolve(edges):
    forward, reverse = defaultdict(set), defaultdict(set)
    for e in edges:
        a, b = identity(e["host"]), identity(e["native"])
        forward[a].add(b)
        reverse[b].add(a)
    rejected = {
        a
        for a in forward
        if len(forward[a]) != 1 or any(len(reverse[b]) != 1 for b in forward[a])
    }
    valid = [
        (*a, *next(iter(forward[a]))) for a in sorted(forward) if a not in rejected
    ]
    if not valid:
        return {}, rejected
    with TemporaryDirectory() as tmp:
        paths = [Path(tmp) / n for n in ("cases.csv", "pairs.csv")]
        for path, header in zip(paths, (CASE_FIELDS, (*CASE_FIELDS, *NATIVE_FIELDS))):
            with path.open("w", encoding="utf8", newline="") as f:
                w = csv.writer(f)
                w.writerow(header)
                w.writerows(row[: len(header)] for row in valid)
        return load_roster_bindings(*paths)[0], rejected


def clinical_signals(events):
    # order.at 是原始开嘱时刻，不能用执行时间、同步时间代替。
    return [
        e
        for e in events
        if e["kind"] in ("note", "first", "round", "transfer", "consult", "surgery")
        or (
            e["kind"] == "order"
            and e["data"].get("order_status") in ("新开", "核实", "执行")
            and e["data"].get("order_scope", "inpatient") == "inpatient"
            and e["data"].get("order_type") != "出院带药"
        )
    ]


def classify(events, now, parse=time):
    # 只认原始临床时刻，不把补录、检验回报或修改时间当成在院活动。
    admits = {e["at"] for e in events if e["kind"] == "admit"}
    ends = {e["at"] for e in events if e["kind"] == "discharge"}
    admit = next(iter(admits)) if len(admits) == 1 else None
    end = next(iter(ends)) if len(ends) == 1 else None
    if len(admits) > 1 or len(ends) > 1 or (end and admit and end < admit):
        return "CONFLICT", ["episode_clock_conflict"], None
    signals = clinical_signals(events)
    if admit and any(e["at"] < admit for e in signals):
        return "CONFLICT", ["activity_before_admission"], None
    if end:
        if any(e["kind"] in ("order", "transfer") and e["at"] > end for e in signals):
            return "CONFLICT", ["new_activity_after_exit"], admit
        return "OUT", ["documented_discharge"], admit
    recent = {e["kind"] for e in signals if now - parse(e["at"]) <= 72 * HOUR}
    latest = max((e["at"] for e in signals), default=None)
    plan = max((e["at"] for e in events if e["kind"] == "exit_plan"), default=None)
    if plan and (not latest or latest <= plan):
        return "LEAVING", ["exit_plan_not_discharge"], admit
    if not admit:
        # 无文书的新住院。不能把老住院的续开医嘱或检验回报当作新入院。
        anchors = [e for e in events if e["kind"] == "registration"] + signals
        if "order" in recent and all(
            now - parse(e["at"]) <= 24 * HOUR for e in anchors
        ):
            return "NEW", ["first_inpatient_order", "admission_pending"], None
        if recent:
            return "POSSIBLE", ["no_admit", *sorted(recent)], None
        if any(
            e["kind"] == "registration" and now - parse(e["at"]) <= 24 * HOUR
            for e in events
        ):
            return "POSSIBLE", ["registration_only"], None
        return "LEAVING", ["insufficient_keep_tracking"], None
    if "order" in recent:
        return (
            "HIGH",
            ["admit", "recent_inpatient_order", *sorted(recent - {"order"})],
            admit,
        )
    if recent & {"note", "first", "round", "transfer", "surgery"}:
        return "HIGH", ["admit", *sorted(recent)], admit
    if now - parse(admit) <= 24 * HOUR:
        return "NEW", ["recent_admission"], admit
    if recent:
        return "POSSIBLE", ["admit", "consult_only"], admit
    # 从事件账本重建历史强信号，避免多次轮询刷新静默期限。
    prior = max(
        (
            e["at"]
            for e in signals
            if e["kind"] != "consult" and parse(e["seen"]) - parse(e["at"]) <= 72 * HOUR
        ),
        default=None,
    )
    if prior and now - parse(prior) <= 7 * 24 * HOUR:
        return "POSSIBLE", ["recently_active_silent"], admit
    if now - parse(admit) > 90 * 24 * HOUR and (
        not prior or now - parse(prior) > 30 * 24 * HOUR
    ):
        return "LEAVING", ["stale_keep_tracking"], admit
    return (
        "POSSIBLE",
        [
            "long_silence_review"
            if now - parse(admit) > 30 * 24 * HOUR
            else "silent_not_discharged"
        ],
        admit,
    )


def project(group, errors):
    accepted = []
    for key, versions in sorted(group.items()):
        # 只比较可信源版本；相同版本相异正文、先见新版后见旧版均不可覆盖。
        current = None
        for e in sorted(versions, key=lambda r: (r["seen"], r["version"])):
            if (
                e["kind"] in {"note", "round", "consult", "first", "surgery"}
                and not str(e["data"].get("body") or "").strip()
            ):
                errors.add("blank_document")
                continue
            if current:
                if e["version"] > current["version"] and e["at"] < current["at"]:
                    errors.add("event_time_regression")
                    continue
                if e["version"] < current["version"]:
                    errors.add("version_regression")
                    continue
                if e["version"] == current["version"]:
                    if any(current[k] != e[k] for k in ("at", "data", "state")):
                        errors.add("same_version_conflict")
                    continue
                old, new = current["data"], e["data"]
                if current["state"] != "active" or e["state"] != "active":
                    errors.add("lifecycle_review")
                    continue
                if e["kind"] == "order" and order_conflict(
                    old,
                    new,
                    interface="web.inpat_nondrug_order"
                    if new.get("order_class") == "nondrug"
                    else "web.inpat_drug_order",
                ):
                    errors.add("order_conflict")
                    continue
                if e["kind"] == "order" and (
                    e["at"] != current["at"]
                    or old.get("order_scope") != new.get("order_scope")
                    or old.get("order_class") != new.get("order_class")
                ):
                    errors.add("prescribed_time_changed")
                    continue
                if e["kind"] in ("lab", "exam"):
                    try:
                        check_change(
                            "web."
                            + (
                                "exam_item_report"
                                if e["kind"] == "exam"
                                else "labtest_item_report"
                            ),
                            dict(old, source_revision=str(current["version"])),
                            dict(new, source_revision=str(e["version"])),
                        )
                    except IngestError:
                        errors.add("report_conflict")
                        continue
                if any(
                    isinstance(v, str)
                    and v.strip()
                    and not str(new.get(k) or "").strip()
                    for k, v in old.items()
                ):
                    errors.add("value_loss")
                    continue
            current = e
        if current and current["state"] == "active":
            accepted.append(current)
        elif current:
            errors.add("lifecycle_review")
    return accepted


class Stream:
    def __init__(self):
        self.unreplayable = 0
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
        CREATE TABLE ledger(hash TEXT PRIMARY KEY, seen TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE snapshot(as_of TEXT PRIMARY KEY, payload TEXT NOT NULL);
        """)

    def append(self, batch):
        skipped = 0
        with self.db:
            for e in batch:
                if not e.get("seen") or e.get("immutable") is not True:
                    skipped += 1
                    continue
                identity(e["native"])
                if e["kind"] == "binding":
                    identity(e["host"])
                elif (
                    e["kind"] not in KINDS
                    or e["source"] not in SOURCES
                    or type(e["version"]) is not int
                    or e["version"] < 1
                    or not e["key"]
                ):
                    raise ValueError("event_contract")
                else:
                    time(e["at"])
                    if e["state"] not in {
                        "active",
                        "cancelled",
                        "deleted",
                    } or not isinstance(e["data"], dict):
                        raise ValueError("event_state")
                    for k, v in e["data"].items():
                        if (
                            k.endswith(("_at", "_datetime", "_time"))
                            and v is not None
                            and time(v) > time(e["seen"])
                        ):
                            raise ValueError("future_payload")
                    expected = {"lab": "cache_lab", "exam": "cache_exam"}.get(
                        e["kind"], "clinical"
                    )
                    if e["source"] != expected:
                        raise ValueError("source")
                time(e["seen"])
                raw = canonical_json(e)
                self.db.execute(
                    "INSERT OR IGNORE INTO ledger VALUES(?,?,?)",
                    (sha256_hex(raw), e["seen"], raw),
                )

        self.unreplayable += skipped

    def snapshot(self, as_of):
        now = time(as_of)
        items = [
            json.loads(r[0])
            for r in self.db.execute(
                "SELECT payload FROM ledger WHERE seen<=? ORDER BY seen,hash", (as_of,)
            )
        ]
        pairs, bad = resolve(e for e in items if e["kind"] == "binding")
        bound = set(pairs.values())
        grouped = defaultdict(lambda: defaultdict(list))
        quarantine = defaultdict(int)
        for e in items:
            if e["kind"] == "binding":
                continue
            native = tuple(e["native"])
            if native not in bound:
                quarantine["binding_unresolved"] += 1
            elif e["at"] <= as_of:
                grouped[native][e["source"], e["kind"], e["key"]].append(e)
        rows = []
        for host in sorted(set(pairs) | bad):
            native = pairs.get(host)
            errors = set()
            if not native:
                errors.add("binding_conflict")
            events = project(grouped[native], errors)
            if native and not events and not errors:
                quarantine["no_visible_material"] += 1
                continue
            status, reasons, adm = classify(events, now)
            last_signal = max((e["at"] for e in clinical_signals(events)), default=None)
            if errors:
                status, reasons, adm = "CONFLICT", sorted(errors), None
            hints = [
                e
                for e in events
                if e["kind"] in ("admit", "transfer") and e["data"].get("department")
            ]
            latest = max((e["at"] for e in hints), default=None)
            depts = {e["data"]["department"] for e in hints if e["at"] == latest}
            dept = next(iter(depts)) if len(depts) == 1 and status in ACTIVE else None
            coverage = {}
            for source in sorted(SOURCES):
                seen = max(
                    (e["seen"] for e in events if e["source"] == source), default=None
                )
                coverage[source] = dict(
                    last_seen=seen,
                    through=None,
                    completeness="partial" if seen else "unknown",
                )
            rows.append(
                dict(
                    zip(CASE_FIELDS, host),
                    native=list(native) if native else None,
                    status=status,
                    verified_inpatient=False,
                    last_activity_at=last_signal
                    if status not in ("OUT", "CONFLICT")
                    else None,
                    tier=(
                        "primary"
                        if status == "HIGH"
                        else "discovery"
                        if status == "NEW"
                        else "review"
                        if status == "POSSIBLE"
                        else "hold"
                    ),
                    reasons=reasons,
                    admission_at=adm,
                    admission_precision="second" if adm else "unknown",
                    department=dept,
                    department_confidence="clinical_hint" if dept else "unknown",
                    checked_at=as_of,
                    coverage=coverage,
                    materials=events if status in ACTIVE else [],
                )
            )
        out = dict(
            contract="clinical_roster_v2",
            as_of=as_of,
            rows=rows,
            quarantine=dict(quarantine),
        )
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO snapshot VALUES(?,?)",
                (as_of, canonical_json(out)),
            )
            if self.db.execute(
                "SELECT payload FROM snapshot WHERE as_of=?", (as_of,)
            ).fetchone()[0] != canonical_json(out):
                raise ValueError("frozen_snapshot_drift")
        return out

    def changes(self, start, end):
        if time(start) >= time(end):
            raise ValueError("clock_order")

        def index(t):
            snap = self.snapshot(t)
            return {tuple(r[k] for k in CASE_FIELDS): r for r in snap["rows"]}

        old, new = index(start), index(end)
        return [
            r
            for k, r in new.items()
            if k not in old
            or any(
                r[f] != old[k][f]
                for f in (
                    "status",
                    "materials",
                    "reasons",
                    "native",
                    "coverage",
                    "last_activity_at",
                )
            )
        ]

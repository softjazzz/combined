"""隔离试评。按本地午夜冻结已观察版本，不按文书倒填时间追溯。"""

from datetime import datetime, timedelta
from psycopg2.extras import Json
from medqc_ingest.domain import canonical_json, sha256_hex


INVALID = {
    prefix + word
    for word in ("删除", "作废", "取消", "撤销", "撤回", "替代", "废止")
    for prefix in ("", "已")
}


def status_problem(data, kind):
    """新采集、旧版本重检和午夜截面共用。空值沿用合成合同，不猜数值编码。"""
    for field in ("document_status", "report_status", "labtest_result_status"):
        value = data.get(field)
        if value is None:
            continue
        if (
            not isinstance(value, str)
            or value.strip() in INVALID
            or (
                field == "document_status"
                and kind == "admit"
                and value.strip() not in {"", "有效", "Save"}
            )
        ):
            return (
                "lifecycle_review"
                if field == "document_status"
                else "report_state_review"
            )
    return None


def group(items):
    result = {}
    for native, problem, event, t in items:
        if not native:
            continue
        events, errors, coverage = result.setdefault(tuple(native), ([], set(), {}))
        facts = coverage.setdefault(t, {"complete": False, "held": []})
        if event and not problem:
            if tuple(event.get("native", native)) != tuple(native):
                problem = "binding_drift"
            elif event.get("state", "active") != "active":
                problem = "lifecycle_review"
            else:
                problem = status_problem(
                    event["data"], event["kind"]
                ) or status_problem(event.get("projection", {}), event["kind"])
        if problem:
            facts["held"].append(problem)
            if (
                t == "discharge_record"
                or (
                    t == "admission_record"
                    and problem
                    not in {"deletion_review", "lifecycle_review", "blank_document"}
                )
                or problem == "binding_drift"
            ):
                errors.add(problem)
            continue
        if event:
            events.append(event)
            facts["last_observed_change"] = max(
                event["seen"], facts.get("last_observed_change", "")
            )
    return result


def observation_fields(raw):
    # 业务 v1 仅读取整秒。向上取整作为可见上界，保留原值供逐值复核。
    value = datetime.fromisoformat(raw)
    if not value.microsecond:
        return {"seen": raw}
    ceiling = value + timedelta(microseconds=1_000_000 - value.microsecond)
    return {"seen": ceiling.isoformat(), "seen_exact": raw}


def export(cases, links, observed, cutoff, decide, cache):
    rows = []
    observation_only = []
    for native, (events, errors, coverage) in sorted(cases.items()):
        # 先保留原精度与完整活动集的否决，再筛选业务可读取的材料。
        original, original_reasons, _, _ = decide(events, cutoff, errors)
        materials = []
        content = []
        excluded = []
        depts = {}
        usable = []
        for e in events:
            t = e["source"]
            if any(
                datetime.fromisoformat(e[v]) > min(observed, cutoff)
                for v in ("seen", "modified", "at")
                if e.get(v)
            ):
                if e["kind"] == "discharge":
                    usable.append(dict(e, at=None))
                else:
                    errors = errors | {"outside_observation"}
                continue
            if t in {"exit_plan", "inpat_registration"}:
                usable.append(e)
                continue
            key = t + "/" + e["key"]
            fractional = [
                v
                for v in ("at", "modified")
                if e[v] and datetime.fromisoformat(e[v]).microsecond
            ]
            if not e["at"] or fractional:
                excluded.append(
                    dict(
                        key=key,
                        reason="missing_event_time"
                        if not e["at"]
                        else "subsecond_" + "_".join(fractional),
                        at=e["at"],
                        modified_at=e["modified"],
                        seen=e["seen"],
                    )
                )
                if e["kind"] in {"admit", "discharge"}:
                    usable.append(e)
                if e["kind"] in {"admit", "first", "round"} or (
                    not e["at"] and e["kind"] == "consult"
                ):
                    content.append(
                        dict(
                            **(
                                {"source": "clinical"}
                                if e["kind"] in {"first", "round"}
                                else {}
                            ),
                            native=list(native),
                            kind=t,
                            key=key,
                            data=e["projection"],
                            version=sha256_hex(canonical_json(e["projection"])),
                            **observation_fields(e["seen"]),
                            at=e["at"],
                            modified_at=e["modified"],
                        )
                    )
                continue
            usable.append(e)
            if e["kind"] in {"transfer", "admit", "first"} and e["data"].get(
                "dept_name"
            ):
                depts.setdefault(e["at"], set()).add(e["data"]["dept_name"])
            materials.append(
                dict(
                    source="cache" if t in cache else "clinical",
                    kind=t,
                    key=key,
                    native=list(native),
                    **observation_fields(e["seen"]),
                    at=e["at"],
                    modified_at=e["modified"],
                    state="active",
                    version=sha256_hex(canonical_json(e["projection"])),
                    data=e["projection"],
                )
            )
        docs = [e for e in usable if e["kind"] == "admit"]
        reg = any(e["kind"] == "registration" for e in usable)
        status, reasons, admit, _ = decide(usable, cutoff, errors)
        if original in {"CONFLICT", "OUT", "LEAVING"} and status != "CONFLICT":
            status, reasons = original, original_reasons
        sources = (["admission_record"] if docs else []) + (
            ["inpat_registration"] if reg else []
        )
        precision = (
            ("microsecond" if datetime.fromisoformat(admit).microsecond else "second")
            if admit
            else "unknown"
        )
        eligible = bool(sources) and status in {"HIGH", "NEW"}
        basis = dict(
            type="AB" if len(sources) == 2 else "A" if docs else "B" if reg else "none",
            sources=sources,
            time_source=[
                e["source"]
                for e in usable
                if e["kind"] in {"registration", "admit"} and admit and e["at"] == admit
            ],
            time_trusted=precision == "second",
            eligible=eligible,
        )
        if not eligible:
            observation_only.append(
                dict(
                    native=list(native),
                    status=status,
                    reasons=reasons
                    if sources
                    else ["missing_admission_basis", *reasons],
                    admission_basis=basis,
                    source_details=coverage,
                    excluded=excluded,
                )
            )
            continue
        latest = depts[max(depts)] if depts else set()
        rows.append(
            dict(
                institute_id=native[0],
                patient_id=native[1],
                visit_id=native[2],
                native=list(native),
                formal_host=links.get(native),
                checked_at=cutoff.isoformat(),
                status=status,
                reasons=reasons,
                verified_inpatient=False,
                admission_at=admit,
                admission_precision=precision,
                admission_basis=basis,
                content_eligible=True,
                time_eligible=basis["time_trusted"],
                content_only_materials=content,
                excluded=excluded,
                department=next(iter(latest)) if len(latest) == 1 else None,
                department_confidence="document_hint"
                if len(latest) == 1
                else "unknown",
                materials=materials,
                unknown_time=[x["key"] for x in excluded],
                source_details=coverage,
                coverage={
                    "clinical": {
                        "last_seen": max(
                            (e["seen"] for e in events if e["source"] not in cache),
                            default=None,
                        ),
                        "through": None,
                        "completeness": "partial",
                        "complete_sources": [],
                    }
                },
            )
        )
    return dict(
        contract="clinical_roster_v1",
        source_id="inpatient_synthetic_v7",
        observation_only=observation_only,
        trial_only=True,
        as_of=cutoff.isoformat(),
        observed_at=observed.isoformat(),
        rows=rows,
    )


def freeze(q, cutoff, now, decide, cache):
    if (
        cutoff > now
        or cutoff.time() != datetime.min.time()
        or cutoff.utcoffset() != timedelta(hours=8)
    ):
        raise ValueError("hospital_midnight_only")
    q.execute("SELECT snapshot,sha256 FROM ward.daily WHERE cutoff=%s", (cutoff,))
    prior = q.fetchone()
    if prior:
        if sha256_hex(canonical_json(prior[0])) != prior[1]:
            raise ValueError("snapshot_drift")
        if prior[0].get("source_id") != "inpatient_synthetic_v7":
            raise ValueError("legacy_snapshot_not_eligible")
        return prior[0]
    q.execute(
        "SELECT observed,items,bindings FROM ward.observation WHERE frame_version=7 AND observed<=%s ORDER BY observed DESC LIMIT 1",
        (cutoff,),
    )
    frame = q.fetchone()
    if not frame or cutoff - frame[0] > timedelta(minutes=15):
        raise ValueError("missing_recent_snapshot")
    observed, items, bindings = frame
    links = {tuple(n): h for n, h in bindings}
    result = export(group(items), links, observed, cutoff, decide, cache)
    q.execute(
        "INSERT INTO ward.daily VALUES(%s,%s,%s,%s)",
        (cutoff, observed, Json(result), sha256_hex(canonical_json(result))),
    )
    return result

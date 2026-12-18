"""Clinical 三类共享标准表逐键核查。正式库只读，隔离库可分步验证，手术另走 SF02。"""

import argparse
import json
from datetime import date
from pathlib import Path

import history_recovery as h
import sf02_readonly as proof

from medqc_ingest import daily_dual as dual
from medqc_ingest import surgery_standard as std
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.domain import IngestError
from medqc_ingest.frozen_replay import require_isolated_target

KINDS = (dual.KIND, "presurg_summary", "postsurg_firstcourse_record")


def target_identity(kind, case, doc):
    # 使用正式机构映射后的完整目标主键。不同标准表允许相同键。
    h.need(kind in KINDS and case and len(case) == 3, "identity")
    identity = ("cdm", kind, *case, doc)
    h.need(all(type(k) is str and k.strip() for k in identity), "identity")
    return identity


def preview(
    i,
    q,
    b,
    kind,
    case,
    native,
    doc,
    day,
    *,
    independent_dates=False,
    evidence=None,
    write=False,
    expected=None,
):
    h.need(kind in KINDS, "dedicated_adapter")
    target_identity(kind, case, doc)
    h.need(case[1:] == native[1:], "identity")
    h.need(
        proof.binding_status(dual.binding_rows(q, case, native), case, native) == "unique",
        "binding",
    )
    epoch = h.one(i, "SELECT epoch::text FROM sync_delivery.identity")[0]
    proofs = {}
    proof.anchors(i, q, epoch, day, {case}, proofs=proofs)
    h.need(case in proofs, "discharge_anchor")
    proof.dr.verify_anchor(i, q, case, proofs[case])
    from medqc_ingest.document_gap import Gap, evaluate

    try:
        seal = evaluate(
            i,
            q,
            b,
            kind,
            case,
            native,
            doc,
            proofs[case],
            independent_dates=independent_dates,
            write=write,
            expected=expected,
        )
    except Gap as e:
        raise h.Block(str(e)) from None
    if evidence is not None:
        evidence.append(seal)
    return "candidate_only"


def inspect(b, policy, entries):
    h.need(
        policy.target == "isolated" and isinstance(entries, list) and 0 < len(entries) <= 500,
        "isolated_scope",
    )
    for role in ("ingest", "cdm"):
        require_isolated_target(getattr(b, role), role)
    result = []
    seen = set()
    for e in entries:
        h.need(
            set(e) == {"kind", "native", "document_id", "day"}
            and e["kind"] in KINDS
            and len(e["native"]) == 3,
            "format",
        )
        native = tuple(e["native"])
        case, _ = proof.identity(policy, native, native)
        doc = e["document_id"]
        ident = target_identity(e["kind"], case, doc)
        h.need(
            case and all(type(k) is str and k.strip() for k in ident) and ident not in seen,
            "identity",
        )
        seen.add(ident)
        try:
            with (
                std.locked_snapshot(b.ingest, "ingest", (), readonly=True) as i,
                std.locked_snapshot(b.cdm, "cdm", (), readonly=True) as q,
            ):
                result.append(
                    preview(
                        i,
                        q,
                        b,
                        e["kind"],
                        case,
                        native,
                        doc,
                        date.fromisoformat(e["day"]),
                    )
                )
        except (h.Block, IngestError) as err:
            result.append(str(err) if isinstance(err, h.Block) else "contract_evidence")
    return result


def run_scope(
    b,
    policy,
    entries,
    *,
    mode="documents",
    index_source=None,
    approval=None,
    expected=None,
    dates=False,
):
    """先逐键只读冻结，再单独批准绑定或补文。现场仅允许只读。"""
    import re
    from hashlib import sha256

    from medqc_ingest import clinical_visit_index
    from medqc_ingest import document_gap as gap
    from medqc_ingest.daily_dual_runner import _parse_bindings
    from medqc_ingest.surgery_standard_single import _endpoint

    write = approval is not None
    h.need(
        mode in ("bindings", "documents") and type(entries) is list and 0 < len(entries) <= 500,
        "scope",
    )
    if policy.target == "formal":
        h.need(not write, "readonly")
        for role in ("ingest", "cdm"):
            _endpoint(getattr(b, role), role)
    else:
        h.need(policy.target == "isolated", "isolated_scope")
        for role in ("ingest", "cdm"):
            require_isolated_target(getattr(b, role), role)
    if write:
        h.need(
            re.fullmatch(mode + r"-[a-zA-Z0-9_-]{6,80}", approval)
            and expected
            and expected["scope_sha"] == h.digest([mode, dates, policy.digest(), entries])
            and len(expected["rows"]) == len(entries),
            "approval",
        )
    out = []
    seen = set()
    for pos, e in enumerate(entries):
        try:
            fields = (
                {"native", "day"}
                if mode == "bindings"
                else {"native", "day", "kind", "document_id"}
            )
            h.need(
                set(e) == fields
                and isinstance(e["native"], list)
                and len(e["native"]) == 3
                and all(isinstance(x, str) and x.strip() for x in e["native"]),
                "identity",
            )
            native = tuple(e["native"])
            case, _ = proof.identity(policy, native, native)
            h.need(case, "mapping")
            day = date.fromisoformat(e["day"])
            kind = e.get("kind", dual.KIND)
            ident = case if mode == "bindings" else target_identity(kind, case, e["document_id"])
            h.need(ident not in seen, "duplicate_input")
            seen.add(ident)
            if write:
                planned = expected["rows"][pos]
                h.need(planned["status"] == "candidate", "not_approved")
            with gap.locked(b, kind, write) as (i, q):
                if mode == "bindings":
                    h.need(
                        index_source
                        and (
                            policy.target != "formal"
                            or (
                                index_source.user == "medqc_rx_reader"
                                and index_source.database == "clinical_data"
                            )
                        ),
                        "reader",
                    )
                    raw = clinical_visit_index.binding_csv(index_source, {case}, policy)
                    resolved, amb = _parse_bindings(raw, sha256(raw).hexdigest())
                    h.need(
                        resolved == {case: native} and not amb,
                        "index_missing_or_multiple",
                    )
                    epoch = h.one(i, "SELECT epoch::text FROM sync_delivery.identity")[0]
                    anchors = {}
                    proof.anchors(i, q, epoch, day, {case}, proofs=anchors)
                    h.need(case in anchors, "discharge_anchor")
                    proof.dr.verify_anchor(i, q, case, anchors[case])
                    status = proof.binding_status(dual.binding_rows(q, case, native), case, native)
                    h.need(
                        status == "missing",
                        "already_bound" if status == "unique" else "binding_conflict",
                    )
                    seal = h.digest([case, native, anchors[case], sha256(raw).hexdigest()])
                    if write:
                        h.need(seal == planned["seal"], "plan_drift")
                        dual.bind_case(q, case, native, execute=True)
                else:
                    seals = []
                    preview(
                        i,
                        q,
                        b,
                        kind,
                        case,
                        native,
                        e["document_id"],
                        day,
                        independent_dates=dates,
                        evidence=seals,
                        write=write,
                        expected=planned["seal"] if write else None,
                    )
                    seal = seals[0]
            out.append({"status": "inserted" if write else "candidate", "seal": seal})
        except (gap.Gap, h.Block, IngestError, ValueError, TypeError, KeyError) as exc:
            out.append(
                {
                    "status": "held",
                    "reason": str(exc)
                    if isinstance(exc, (gap.Gap, h.Block))
                    else "evidence_or_input",
                }
            )
    return {
        "scope_sha": h.digest([mode, dates, policy.digest(), entries]),
        "mode": mode,
        "checks_only": not write,
        "approval": approval,
        "rows": out,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("worker-config", "scope", "report"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--mode", choices=["documents", "bindings"], default="documents")
    parser.add_argument("--independent-days", action="store_true")
    parser.add_argument("--isolated-approval")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--plan-sha256")
    a = parser.parse_args()
    try:
        bindings = ControlRuntime.load(a.worker_config, role="worker").load_bindings()
        from dataclasses import replace
        from hashlib import sha256

        b = bindings["clinical_primary_pilot"]
        files = bindings["daily_dual"]
        policy = files.visit_index
        src = None
        if a.mode == "bindings":
            src = b.source
            if policy.target == "formal":
                h.need(
                    files.rx_source_user == "medqc_rx_reader" and files.rx_password_file,
                    "reader",
                )
                src = replace(src, user=files.rx_source_user, password_file=files.rx_password_file)
        plan = None
        if a.isolated_approval:
            raw = h.protected(a.plan)
            h.need(sha256(raw).hexdigest() == a.plan_sha256, "plan_hash")
            plan = json.loads(raw)
        h.need(not a.report.exists(), "report_exists")
        report = run_scope(
            b,
            policy,
            json.loads(h.protected(a.scope)),
            mode=a.mode,
            index_source=src,
            approval=a.isolated_approval,
            expected=plan,
            dates=a.independent_days,
        )
        h.save(a.report, h.canonical_json(report).encode())
        raise SystemExit(2 if any(r["status"] == "held" for r in report["rows"]) else 0)
    except Exception as err:
        print(type(err).__name__)
        raise SystemExit(1) from None

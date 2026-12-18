"""历史冻结账本与每日队列共用逐份日常病程补缺。"""

import argparse
import json
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

from medqc_ingest import clinical_roster as roster
from medqc_ingest import daily_dual as dual
from medqc_ingest import daily_standard_pending as standard
from medqc_ingest import primary_store
from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_primary import KINDS
from medqc_ingest.control.cache_day_proof import verified_cache_snapshot
from medqc_ingest.control.profiles import (
    CASE_CATALOG_CACHE_INTERFACES,
    FOUR_DOCUMENT_SCHEDULE_INTERFACES,
)
from medqc_ingest.domain import IngestError, canonical_json
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.surgery_standard_pending import _private_input, _readonly_sqlite

PROFILE = "clinical_daily_supplement"
INTERFACE = "clinical.public.daily_course_record"
HISTORICAL_RULES = "daily-dual-historical-review-v3"
DONE = {
    "inserted",
    "updated",
    "duplicate",
    "deduplicated",
    "unchanged",
    "withdrawn",
    "replaced",
    "excluded",
    "would_insert",
    "would_update",
    "would_withdraw",
    "would_replace",
    "would_deduplicate",
}


def run_members(
    db,
    phase,
    binding,
    members,
    *,
    execute,
    retry,
    day,
    advance_pending=False,
    independent_dates=False,
    discharge_anchors=None,
):
    # 冻结输入独立于处理结果。已提交但未确认的成员由标准行归属和CDM账本恢复。
    inputs = [
        (key, canonical_json({field: item for field, item in value.items() if field != "frozen"}))
        for key, value in sorted(members.items())
    ]
    with db:
        db.executemany(
            "INSERT OR IGNORE INTO units(phase,unit_key,payload,state) VALUES(?,?,?,'pending')",
            ((phase, key, payload) for key, payload in inputs),
        )
        saved = db.execute(
            "SELECT unit_key,payload FROM units WHERE phase=? ORDER BY unit_key", (phase,)
        ).fetchall()
        require(saved == inputs, "daily_dual_ledger_members_changed")

    def work(_key, unit):
        if unit["prior_action"] == "held":
            # 原预演账本已经按摘要、源键及冻结版本绑定。历史验收沿用该批的HOLD，
            # 后续每日作业没有原预演分类，仍根据当前版本逐份判定。
            require(unit["baseline"] == "missing", "daily_dual_historical_hold_scope")
            return "held", {
                "action": "held",
                "reason": "historical_hold_preserved",
                "pin": unit["pin"],
            }
        case = tuple(unit["case"])
        result = dual.reconcile_member(
            binding,
            case,
            tuple(unit["native"]),
            unit["document"],
            execute=execute,
            independent_dates=independent_dates,
            pin=unit["pin"],
            frozen={**members[_key]["frozen"], "day": day.isoformat()},
            historical_format_review=unit["baseline"] == "consistent",
            discharge_anchor=discharge_anchors.get(case) if discharge_anchors is not None else None,
        )
        return ("succeeded" if result["action"] in DONE else "review"), result

    if retry:
        roster.run_units(db, phase, retry=True, worker=work)
    if not retry or advance_pending:
        roster.run_units(db, phase, retry=False, worker=work)
    outcomes, errors, reasons, lifecycle = Counter(), Counter(), Counter(), Counter()
    by_baseline, by_prior = {}, {}
    replacement_withdrawn = 0
    for payload, state, raw in db.execute(
        "SELECT payload,state,result FROM units WHERE phase=?", (phase,)
    ):
        unit = json.loads(payload)
        result = json.loads(raw) if raw else {}
        action = result.get("action", state)
        outcomes[action] += 1
        replacement_withdrawn += result.get("replacement_withdrawn", 0)
        if result.get("reason"):
            reasons[result["reason"]] += 1
        if unit["baseline"] == "historical_lifecycle":
            lifecycle.update(result.get("lifecycle_reasons", ()))
        by_baseline.setdefault(unit["baseline"], Counter())[action] += 1
        if unit["prior_action"] is not None:
            by_prior.setdefault(unit["prior_action"], Counter())[action] += 1
        if state == "failed":
            errors[result.get("reason", "unconfirmed")] += 1
    return {
        "count": len(inputs),
        "actions": dict(outcomes),
        "errors": dict(errors),
        "replacement_withdrawn": replacement_withdrawn,
        "reasons": dict(reasons),
        "historical_lifecycle_reasons": dict(lifecycle),
        "by_baseline": {key: dict(value) for key, value in by_baseline.items()},
        "by_prior": {key: dict(value) for key, value in by_prior.items()},
    }


def frozen_members(cases, grouped, baseline=None, prior=None):
    members = {}
    for case, native in cases.items():
        for doc, (entry, state, output) in grouped.get(native, {}).items():
            tag = "daily"
            if baseline is not None:
                evidence = baseline.get((*case, doc))
                if evidence is None:
                    require(state == "held", "daily_dual_baseline_missing")
                    tag = "historical_lifecycle"
                else:
                    tag, generation, pin = evidence
                    require(
                        state == "succeeded"
                        and output.get("readback") is True
                        and output.get("generation") == generation
                        and entry["pin"] == pin,
                        "daily_dual_baseline_version",
                    )
            members[entry["source_key"]] = {
                "case": case,
                "native": native,
                "document": doc,
                "pin": entry["pin"],
                "baseline": tag,
                "frozen": entry,
                "prior_action": (prior or {}).get(entry["source_key"]),
            }
    if baseline is not None:
        counts = Counter(m["baseline"] for m in members.values())
        require(
            counts == {**standard.RECON_COUNTS, "historical_lifecycle": standard.HELD_COUNT},
            "daily_dual_baseline_count",
        )
    return members


BINDING_BUDGET = 4 * 1024 * 1024


def _binding_bytes(path):
    _private_input(path, "daily_dual_binding_file")
    require(path.stat().st_size <= BINDING_BUDGET, "daily_dual_binding_budget")
    with path.open("rb") as stream:
        raw = stream.read(BINDING_BUDGET + 1)
    require(len(raw) <= BINDING_BUDGET, "daily_dual_binding_budget")
    return raw


def protected_bindings(path, expected_sha):
    return _parse_bindings(_binding_bytes(path), expected_sha)


def _parse_bindings(raw, expected_sha):
    require(sha256(raw).hexdigest() == expected_sha, "daily_dual_binding_hash_changed")
    headers, rows = roster._csv_rows(raw)
    require({*roster.CASE_FIELDS, *roster.NATIVE_FIELDS} <= set(headers), "roster_binding_headers")
    by_case, by_native = defaultdict(set), defaultdict(set)
    for row in rows:
        case = roster._identity(row, roster.CASE_FIELDS)
        key = roster._identity(row, roster.NATIVE_FIELDS)
        by_case[case].add(key)
        by_native[key].add(case)
    resolved, ambiguous = {}, {}
    for case, keys in by_case.items():
        if len(keys) != 1:
            ambiguous[case] = tuple(sorted(keys))
            continue
        (key,) = keys
        if key[0] == "机构号" or len(by_native[key]) != 1:
            ambiguous[case] = (key,)
            continue
        resolved[case] = key
    return resolved, ambiguous


def freeze_binding_snapshot(files, scope, *, expected_sha=None, read_index=None):
    """每个任务范围只封存一次；重试先读快照，避免重新读取 CSV 或就诊索引。"""
    path = files.state_directory / "daily-binding-snapshots.sqlite3"
    with closing(roster._private_db(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS payloads (sha TEXT PRIMARY KEY, raw BLOB NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS scopes (scope TEXT PRIMARY KEY, sha TEXT NOT NULL)")
        prior = db.execute("SELECT sha FROM scopes WHERE scope=?", (scope,)).fetchone()
        if prior:
            require(
                expected_sha is None or prior[0] == expected_sha,
                "daily_dual_binding_hash_changed",
            )
            return prior[0]
        raw = read_index() if read_index is not None else _binding_bytes(files.case_bindings)
        require(len(raw) <= BINDING_BUDGET, "daily_dual_binding_budget")
        digest = sha256(raw).hexdigest()
        require(expected_sha is None or digest == expected_sha, "daily_dual_binding_hash_changed")
        _parse_bindings(raw, digest)
        db.execute("INSERT OR IGNORE INTO payloads(sha,raw) VALUES(?,?)", (digest, raw))
        db.execute("INSERT INTO scopes(scope,sha) VALUES(?,?)", (scope, digest))
        return digest


def load_binding_snapshot(files, scope, expected_sha):
    path = files.state_directory / "daily-binding-snapshots.sqlite3"
    _private_input(path, "daily_dual_binding_snapshot_missing")
    with closing(_readonly_sqlite(path)) as db:
        saved = db.execute(
            "SELECT raw FROM scopes JOIN payloads USING(sha) WHERE scope=? AND sha=?",
            (scope, expected_sha),
        ).fetchone()
    require(saved is not None, "daily_dual_binding_snapshot_unconfirmed")
    return _parse_bindings(saved[0], expected_sha)


class PublishedRoster(NamedTuple):
    cases: set[tuple[str, str, str]]
    cache_conflicts: int
    catalog_counts: dict[str, int]
    binding_conflicts: dict[tuple[str, str, str], tuple[tuple[str, str, str], ...]]


def _binding_conflicts(cq, cases, bindings):
    conflicts = {}
    for case in sorted(cases & bindings.keys()):
        native = bindings[case]
        existing = dual.binding_rows(cq, case, native)
        if existing and existing != [(*case, *native)]:
            conflicts[case] = tuple(sorted({native, *(row[3:] for row in existing)}))
    return conflicts


def _case_catalog_counts(iq, cq, cases, batches, day):
    """在同一已核发布快照内核对病历池基础目录与当批有效回执。"""
    members, covered, verified = set(), set(), set()
    counts = {"catalog_roster": len(cases)}
    key_args = tuple(map(list, zip(*sorted(cases), strict=True))) if cases else ([], [], [])
    roster_join = (
        " JOIN unnest(%s::text[],%s::text[],%s::text[]) "
        "AS b(institute_id,patient_id,visit_id) USING(institute_id,patient_id,visit_id)"
    )
    for kind, source_document, receipt_count in (
        ("admission_record", "documentid", "catalog_admission_receipt"),
        ("discharge_record", "document_id", "catalog_discharge_receipt"),
    ):
        interface = "web." + kind
        cq.execute(
            f"SELECT institute_id,patient_id,visit_id,document_id FROM cdm.{kind}" + roster_join,
            key_args,
        )
        targets = {tuple(row[:3]): row[3] for row in cq.fetchall()}
        covered.update(targets)
        iq.execute(
            "SELECT r.payload->>'institute_id',r.payload->>'patient_id',r.payload->>'visit_id',"
            "r.payload->>%s,m.source_key_hash,m.generation "
            "FROM sync_delivery.membership m JOIN sync_delivery.revision r "
            "USING(interface_name,source_key_hash,generation) "
            "WHERE m.batch_id=%s AND m.interface_name=%s AND m.source_date=%s",
            (source_document, batches[interface][0], interface, day),
        )
        frozen = [row for row in iq.fetchall() if tuple(row[:3]) in cases]
        members.update(tuple(row[:3]) for row in frozen)
        cq.execute(
            "SELECT r.source_key_hash,r.generation,r.target_key_hash "
            "FROM sync_delivery.receipt r JOIN sync_delivery.contract c "
            "USING(interface_name,source_epoch,mapping_hash,activation) "
            "WHERE NOT c.bootstrap_required AND r.interface_name=%s AND r.source_key_hash=ANY(%s)",
            (interface, [row[4] for row in frozen]),
        )
        receipts = {key: (version, target_hash) for key, version, target_hash in cq.fetchall()}
        with_receipt = set()
        for institute, patient, visit, document, key, generation in frozen:
            case = (institute, patient, visit)
            receipt = receipts.get(key)
            if (
                document
                and targets.get(case) == document
                and receipt
                and receipt[0] >= generation
                and receipt[1]
                == primary_store.digest(dict(zip(roster.CASE_FIELDS, case, strict=True)))
            ):
                with_receipt.add(case)
        verified.update(with_receipt)
        counts[receipt_count] = len(with_receipt)
    cq.execute("SELECT to_regclass('cdm.inpat_registration')")
    if cq.fetchone()[0] is not None:
        cq.execute(
            "SELECT DISTINCT institute_id,patient_id,visit_id FROM cdm.inpat_registration"
            + roster_join,
            key_args,
        )
        covered.update(cq.fetchall())
    return counts | {
        "catalog_covered": len(covered),
        "catalog_receipt_covered": len(verified),
        "catalog_covered_without_receipt": len(covered - verified),
        "catalog_missing_no_batch_member": len(cases - covered - members),
        "catalog_missing_target": len((cases - covered) & members),
    }


def _published_roster(
    binding,
    day,
    evidence,
    bindings,
    *,
    trial=False,
    discharge_anchors=None,
    discharge_exclusions=None,
):
    with verified_cache_snapshot(binding, day, evidence, evidence.keys()) as snapshot:
        iq, cq, ingest_epoch, batches = snapshot
        batch, fetched = batches["web.mr"]
        iq.execute(
            "SELECT r.payload,r.row_hash,m.source_key_hash,m.generation "
            "FROM sync_delivery.membership m JOIN sync_delivery.revision r "
            "USING(interface_name,source_key_hash,generation) "
            "WHERE m.batch_id=%s AND m.interface_name='web.mr' AND m.source_date=%s",
            (batch, day),
        )
        raw = iq.fetchall()
        require(
            len(raw) == fetched and len(raw) <= roster.VISIT_LIMIT,
            "daily_dual_cache_roster_membership",
        )
        cases = set()
        for payload, pin, key, version in raw:
            case = roster._identity(payload, roster.CASE_FIELDS)
            receipt = primary_store._receipt(cq, "web.mr", key)
            require(
                receipt is not None
                and receipt[1] >= version
                and primary_store.digest(payload) == pin
                and (
                    not trial
                    or receipt[0] == ingest_epoch
                    and receipt[4]
                    == primary_store.digest(dict(zip(roster.CASE_FIELDS, case, strict=True)))
                ),
                "daily_dual_cache_roster_receipt",
            )
            cq.execute(
                "SELECT 1 FROM cdm.mr WHERE institute_id=%s AND patient_id=%s AND visit_id=%s", case
            )
            require(cq.fetchall() == [(1,)], "daily_dual_cache_roster_target")
            cases.add(case)
        require(len(cases) == len(raw), "daily_dual_cache_roster_duplicate")
        roster_counts = {}
        if discharge_anchors is not None:
            from medqc_ingest import discharge_roster

            published = discharge_roster.discover(
                iq,
                cq,
                day,
                evidence[discharge_roster.INTERFACE],
                ingest_epoch,
                exclusions=discharge_exclusions,
            )
            discharge_anchors.update(
                (key, value) for key, value in published.items() if key not in cases
            )
            roster_counts = {
                "mr_roster": len(cases),
                "discharge_supplement_roster": len(discharge_anchors),
            }
            cases.update(discharge_anchors)
            require(len(cases) <= roster.VISIT_LIMIT, "four_combined_roster_budget")
        # 已有事件主键去重，按本次依赖操作统计，作业重试不会重复累加。
        cache_conflicts = 0
        if dual.CACHE in evidence:
            cq.execute(
                f"SELECT count(*) FROM {dual.CACHE_EVENTS} "
                "WHERE operation_id=%s AND action='conflict_retained'",
                (evidence[dual.CACHE]["operation"],),
            )
            (cache_conflicts,) = cq.fetchone()
        catalog_counts = (
            _case_catalog_counts(iq, cq, cases, batches, day)
            if batches.keys() >= CASE_CATALOG_CACHE_INTERFACES
            else {}
        )
        return PublishedRoster(
            cases,
            cache_conflicts,
            catalog_counts | roster_counts,
            _binding_conflicts(cq, cases, bindings),
        )


def followup(
    binding,
    day,
    observation,
    evidence,
    files,
    job_id,
    binding_scope,
    binding_sha,
    *,
    four_documents=False,
    confirm_trial=None,
    roster_mode=None,
):
    """队列仅负责调度和恢复，逐份处理与历史入口相同。"""
    from medqc_ingest.control.runner import UnitFailure

    formal_trial = confirm_trial is not None
    policy = files.visit_index
    require(
        roster_mode is None
        or (
            roster_mode in {"mr_and_discharge", "discharge_only"}
            and four_documents
            and policy
            and evidence.keys() == FOUR_DOCUMENT_SCHEDULE_INTERFACES
        ),
        "four_discharge_roster_scope",
    )
    anchors = {}
    formal = formal_trial or bool(policy and policy.target == "formal")
    if formal:
        from medqc_ingest.surgery_standard_single import _endpoint

        require(four_documents, "four_trial_formal_scope")
        _endpoint(binding.ingest, "ingest")
        _endpoint(binding.cdm, "cdm")
        require(binding.cdm.user == "medqc_sync", "four_trial_formal_role")
        if not formal_trial:
            from medqc_ingest.clinical_four_trial import _target_ready

            _target_ready(binding)
    elif four_documents:
        require_isolated_target(binding.cdm, "cdm")
    # 输入一旦冻结，重试沿用已经存在的捕获单元，不重新捕获成功单元。
    if policy:
        from medqc_ingest.clinical_visit_index import binding_csv

        cases, cache_conflicts, catalog_counts, _ = _published_roster(
            binding,
            day,
            evidence,
            {},
            trial=True,
            discharge_anchors=anchors if roster_mode else None,
        )
        binding_sha = freeze_binding_snapshot(
            files, binding_scope, read_index=lambda: binding_csv(binding.source, cases, policy)
        )
        bindings, ambiguous = load_binding_snapshot(files, binding_scope, binding_sha)
        with std.locked_snapshot(binding.cdm, "cdm", (), readonly=True) as cq:
            existing_conflicts = _binding_conflicts(cq, cases, bindings)
        if roster_mode == "discharge_only":
            # 绑定在并集内核对，补缺时只处理原 mr 底册以外的住院。
            cases = set(anchors)
    else:
        bindings, ambiguous = load_binding_snapshot(files, binding_scope, binding_sha)
        cases, cache_conflicts, catalog_counts, existing_conflicts = _published_roster(
            binding, day, evidence, bindings, trial=formal_trial
        )
    ambiguous.update(existing_conflicts)
    binding_conflicts = cases & ambiguous.keys()
    resolved = {
        case: bindings[case] for case in sorted((cases & bindings.keys()) - binding_conflicts)
    }
    unbound = cases - bindings.keys() - binding_conflicts
    if formal_trial:
        require(cases, "four_trial_empty_roster")
        require(not (unbound or binding_conflicts), "four_trial_incomplete_binding")
        confirm_trial()
    if not cases and roster_mode is None:
        return {
            "fetched": 0,
            "daily_empty_batches": 1,
            "daily_cache_conflicts": cache_conflicts,
            **catalog_counts,
        }
    kinds = KINDS if four_documents else (dual.KIND,)
    binding = replace(binding, contracts={kind: binding.contracts[kind] for kind in kinds})
    natives = tuple(sorted(resolved.values()))
    active = {}
    serial_day = getattr(files, "serial_from_day", None)
    serial = bool(serial_day and roster_mode and day >= serial_day and four_documents)
    scope = [sorted(resolved.items()), evidence]
    candidate = getattr(files,"isolated_document_policy",False)
    if candidate:
        require(not formal and four_documents and policy.target=="isolated","document_scope")
        for role in ("ingest","cdm"):
            require_isolated_target(getattr(binding,role),role)
        scope.append("documents-v1")
    release = None
    if serial:
        release = (files.serial_approval_ref, serial_day.isoformat(), policy.digest())
        if formal:
            from medqc_ingest.surgery_standard import SERIAL_RELEASES

            require(not formal_trial and policy.target == "formal" and release in SERIAL_RELEASES,
                    "serial_release_locked")
        else:
            require(policy.target == "isolated", "serial_isolated_only")
        scope.append(("surgery-serial-date-v2", release))
    if roster_mode:
        scope.extend([roster_mode, binding_sha, sorted(anchors.items())])
    fingerprint = roster._manifest(primary_store.digest(scope), observation, binding, active)
    state = files.state_directory
    with closing(roster._private_db(state / f"daily-{job_id}.lock.sqlite3", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with closing(roster.open_run(state / f"daily-{job_id}.sqlite3")) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS document_outcome (kind TEXT,source_key_hash TEXT,"
                "pin TEXT NOT NULL,generation INTEGER,action TEXT NOT NULL,reason TEXT,"
                "activation INTEGER, PRIMARY KEY(kind,source_key_hash))"
            )
            prior = db.execute("SELECT fingerprint FROM manifest").fetchall()
            require(not prior or prior == [(fingerprint,)], "daily_dual_queue_scope_changed")
            if not prior:
                with db:
                    db.execute("INSERT INTO manifest VALUES(?)", (fingerprint,))
                    if roster_mode:
                        db.execute(
                            "CREATE TABLE discharge_roster_evidence "
                            "(case_hash TEXT PRIMARY KEY, anchor TEXT NOT NULL)"
                        )
                        db.executemany(
                            "INSERT INTO discharge_roster_evidence VALUES(?,?)",
                            (
                                (primary_store.digest(case), canonical_json(anchor))
                                for case, anchor in sorted(anchors.items())
                            ),
                        )
                    db.executemany(
                        "INSERT INTO units(phase,unit_key,payload,state,result) "
                        "VALUES('binding_review',?,?,'review',?)",
                        (
                            (
                                primary_store.digest(case),
                                canonical_json(
                                    {"case": case, "native_candidates": ambiguous.get(case, ())}
                                ),
                                canonical_json(
                                    {
                                        "reason": "binding_ambiguous"
                                        if case in binding_conflicts
                                        else "binding_missing",
                                    }
                                ),
                            )
                            for case in sorted(binding_conflicts | unbound)
                        ),
                    )
                    db.executemany(
                        "INSERT INTO units(phase,unit_key,payload,state) "
                        "VALUES('capture',?,?,'pending')",
                        (
                            (
                                f"{offset:04d}:{kind}",
                                canonical_json(
                                    {
                                        "kind": kind,
                                        "cases": natives[offset : offset + roster.CAPTURE_CASES],
                                    }
                                ),
                            )
                            for offset in range(0, len(natives), roster.CAPTURE_CASES)
                            for kind in kinds
                        ),
                    )
            if not cases:
                if candidate:
                    from .document_gap import track
                    track(db,state,binding,resolved,anchors,observation,policy)
                return {
                    "fetched": 0,
                    "daily_empty_batches": 1,
                    "daily_cache_conflicts": cache_conflicts,
                    **catalog_counts,
                }
            # 先重试已有失败，之后仅领取尚未执行的单元。
            for phase, worker in (
                ("capture", roster.capture_worker(binding, observation)),
                ("publish", roster.publish_worker(binding, observation, fingerprint)),
            ):
                roster.run_units(db, phase, retry=True, worker=worker)
                roster.run_units(db, phase, retry=False, worker=worker)
            groups = std._members(db, natives, fingerprint, kind=dual.KIND)
            members = frozen_members(resolved, groups)
            # 发布失败不能被转换成待核；待它自身成功后才进入补缺。
            pending = {
                entry["source_key"]
                for docs in groups.values()
                for entry, status, _ in docs.values()
                if status not in {"held", "succeeded"}
            }
            allowed = {key: value for key, value in members.items() if key not in pending}
            # 发布/捕获失败也不阻断其他住院；恢复时只追加此前尚未提交的补缺单元。
            summary = run_members(
                db,
                "daily_standard",
                binding,
                allowed,
                execute=True,
                retry=True,
                day=observation,
                advance_pending=True,
                independent_dates=candidate,
                discharge_anchors=anchors,
            )
            other = _run_other_kinds(
                db,
                binding,
                resolved,
                natives,
                fingerprint,
                kinds,
                active,
                formal_trial=formal,
                discharge_anchors=anchors, serial=serial, serial_release=release,
            )
            failures = (
                sum(
                    roster.count_states(db, stage).get("failed", 0)
                    for stage in ("capture", "publish")
                )
                + sum(summary["errors"].values())
                + other["failed"]
            )
            if candidate:
                from .document_gap import track
                track(db,state,binding,resolved,anchors,observation,policy)
            if failures:
                raise UnitFailure(
                    "daily_technical_failure",
                    "daily_dual_queue_units",
                    result={
                        "code": "daily_technical_failure",
                        "location": "daily_dual_queue_units",
                    },
                    recovery_required=False,
                )
            accounted = _account_documents(db) if four_documents else 0
            actions = summary["actions"]
            return {
                "fetched": len(members) + other["fetched"],
                "inserted": actions.get("inserted", 0) + other["inserted"],
                "updated": actions.get("updated", 0) + other["updated"],
                "unchanged": actions.get("unchanged", 0) + other["unchanged"],
                "daily_duplicates": actions.get("duplicate", 0) + actions.get("deduplicated", 0),
                "daily_conflicts": actions.get("conflict", 0),
                "daily_cache_conflicts": cache_conflicts,
                **catalog_counts,
                "daily_binding_conflicts": len(binding_conflicts),
                "daily_binding_missing": len(unbound),
                "daily_withdrawn": (
                    actions.get("withdrawn", 0)
                    + actions.get("held_withdrawn", 0)
                    + summary["replacement_withdrawn"]
                ),
                "daily_excluded": actions.get("excluded", 0),
                "daily_pending_review": (
                    len(binding_conflicts)
                    + len(unbound)
                    + actions.get("held", 0)
                    + actions.get("review", 0)
                ),
                **(
                    {
                        "four_revisited": int((observation - day).days > 1),
                        "four_accounted": accounted,
                        "periop_conflicts": other["conflict"] + other["possible_duplicate"],
                        "periop_pending_review": (
                            other["review"]
                            + other["held"]
                            # 已投递但无可用正文、同代际已撤回，均不得静默漏计。
                            + other["empty"]
                            + other["revoked"]
                            + other["ambiguous_revision"]
                            + other["unconfirmed"]
                        ),
                        "periop_withdrawn": other["withdrawn"],
                    }
                    if four_documents
                    else {}
                ),
            }


def _account_documents(db):
    """冻结成员必须逐键有去向，发布成功不能代替标准化成功。"""
    with db:
        for key, payload, result in db.execute(
            "SELECT unit_key,payload,result FROM units WHERE phase='daily_standard' "
            "AND state IN ('succeeded','held','review')"
        ):
            entry, outcome = json.loads(payload), json.loads(result)
            publication = outcome.get("publication") or {}
            db.execute(
                "INSERT OR IGNORE INTO document_outcome VALUES(?,?,?,?,?,?,?)",
                (dual.KIND, key, entry["pin"], outcome.get("generation"), outcome["action"],
                 outcome.get("reason"), publication.get("activation")),
            )
        expected = {key: json.loads(raw)["pin"] for key, raw in db.execute(
            "SELECT unit_key,payload FROM units WHERE phase='publish'")}
        actual = {kind + ":" + key: pin for kind, key, pin in db.execute(
            "SELECT kind,source_key_hash,pin FROM document_outcome")}
        observed = sum(json.loads(result)["observed"] for (result,) in db.execute(
            "SELECT result FROM units WHERE phase='capture' AND state='succeeded'"))
        require(actual == expected and len(actual) == observed, "four_document_outcome_gap")
        return len(actual)


def _run_other_kinds(
    db,
    binding,
    resolved,
    natives,
    fingerprint,
    kinds,
    active,
    *,
    formal_trial=False,
    discharge_anchors=None, serial=False, serial_release=None,
):
    totals = Counter()
    capture = dict(db.execute("SELECT unit_key,state FROM units WHERE phase='capture'"))
    offsets = {
        native: offset // roster.CAPTURE_CASES * roster.CAPTURE_CASES
        for offset, native in enumerate(natives)
    }
    for kind in kinds:
        if kind == dual.KIND:
            continue
        groups = std._members(db, natives, fingerprint, kind=kind)
        phase = kind + "_standard"
        obs = {}
        for case, native in resolved.items():
            members = groups.get(native, {})
            if capture[f"{offsets[native]:04d}:{kind}"] != "succeeded" or any(
                state not in {"succeeded", "held"} for _, state, _ in members.values()
            ):
                continue
            std._capture_complete(db, natives, native, groups, kind=kind)
            obs[primary_store.digest(case)] = (case, native, members)
        with db:
            db.executemany(
                "INSERT OR IGNORE INTO units(phase,unit_key,payload,state) VALUES(?,?,?,'pending')",
                ((phase, key, "{}") for key in sorted(obs)),
            )

        def work(key, _, obs=obs, kind=kind):
            case, native, members = obs[key]
            details = {}
            try:
                counts, _ = std.reconcile_case(
                    binding,
                    binding.cdm,
                    case,
                    native,
                    members,
                    active_contract=active[binding.contracts[kind].spec.name],
                    kind=kind,
                    serial=serial and kind == std.KIND,
                    serial_release=serial_release if kind == std.KIND else None,
                    details=details,
                    from_queue=True,
                    formal_trial=formal_trial,
                    discharge_anchor=(discharge_anchors or {}).get(case),
                )
            except IngestError as error:
                if error.location != "daily_binding_conflict":
                    raise
                return "review", {
                    "fetched": len(members), "review": len(members),
                    "_document_outcomes": [
                        (kind, m["source_key"], m["pin"], None, "review", error.location, None)
                        for m, _, _ in members.values()
                    ],
                }
            outcomes = [
                (kind, digest, d["frozen_pin"], d["generation"], d["action"] or "review",
                 d["evidence_gap"] or d.get("conflict_reason") or d["disposition"], d["activation"])
                for digest, d in details.items() if d["member"]
            ]
            require(len(outcomes) == len(members), "periop_document_outcome_gap")
            return "succeeded", {**counts, "fetched": len(members),
                                 "_document_outcomes": outcomes}

        roster.run_units(db, phase, retry=True, worker=work)
        roster.run_units(db, phase, retry=False, worker=work)
        for status, raw in db.execute("SELECT state,result FROM units WHERE phase=?", (phase,)):
            if status == "failed":
                totals["failed"] += 1
            elif raw:
                totals.update(json.loads(raw))
    return totals


def prior_actions(args, resolved, grouped, baseline):
    _private_input(args.prior_preview, "daily_dual_prior_preview_file")
    require(
        sha256(args.prior_preview.read_bytes()).hexdigest() == args.prior_preview_sha256,
        "daily_dual_prior_preview_hash",
    )
    with closing(_readonly_sqlite(args.prior_preview)) as db:
        prior = {
            key: json.loads(raw)["action"]
            for key, raw in db.execute(
                "SELECT unit_key,result FROM units "
                "WHERE phase='standard:' || (SELECT max(id) FROM passes)"
            )
        }
    expected = {
        grouped[resolved[key[:3]]][key[3]][0]["source_key"]
        for key, value in baseline.items()
        if value[0] == "missing"
    }
    require(
        set(prior) == expected and Counter(prior.values()) == standard.SUBSET_COUNTS,
        "daily_dual_prior_preview_scope",
    )
    return prior


def historical(args):
    read = roster.load_binding(
        json.loads(args.bindings.read_bytes())["profiles"]["clinical_primary_pilot"]
    )
    resolved, scope = roster.load_roster_bindings(args.roster, args.case_bindings)
    cases = tuple(sorted(resolved.values()))
    fingerprint = roster._manifest(scope, args.day, read)
    target = roster._isolated_target(args.isolated_cdm)
    require_isolated_target(target, "cdm")
    working = replace(read, cdm=target)
    baseline = standard._recon(args.recon, args.recon_sha256)
    _private_input(args.state_dir / "run.sqlite3", "daily_dual_source_ledger")
    with closing(_readonly_sqlite(args.state_dir / "run.sqlite3")) as source:
        grouped = std._members(source, cases, fingerprint, kind=dual.KIND)
        for case in cases:
            std._capture_complete(source, cases, case, grouped, kind=dual.KIND)
    prior = prior_actions(args, resolved, grouped, baseline)
    members = frozen_members(resolved, grouped, baseline, prior)
    scope = primary_store.digest(
        [
            HISTORICAL_RULES,
            fingerprint,
            args.recon_sha256,
            args.prior_preview_sha256,
            standard._target_identity(working.cdm, execute=args.execute),
            args.execute,
            args.pass_number,
        ]
    )
    path = args.state_dir / f"daily-dual-{scope}.sqlite3"
    require(not args.retry or path.is_file(), "daily_dual_retry_ledger_missing")
    with closing(roster._private_db(path.with_suffix(".lock.sqlite3"), timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with closing(roster.open_run(path)) as db:
            summary = run_members(
                db,
                "daily_standard",
                working,
                members,
                execute=args.execute,
                retry=args.retry,
                day=args.day,
            )
    print(
        canonical_json(
            {
                **summary,
                "ledger": path.name,
                "isolated": bool(args.isolated_cdm),
                "ruleset": HISTORICAL_RULES,
                "pass": args.pass_number,
            }
        )
    )
    return int(
        bool(
            summary["errors"]
            or summary["actions"].get("pending")
            or summary["actions"].get("running")
        )
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("roster", "case-bindings", "bindings", "state-dir", "recon", "prior-preview"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--recon-sha256", required=True)
    parser.add_argument("--prior-preview-sha256", required=True)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--isolated-cdm", required=True, type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--pass-number", type=int, choices=(1, 2), default=1)
    try:
        return historical(parser.parse_args(argv))
    except IngestError as error:
        print(canonical_json({"error": error.location}))
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        print(canonical_json({"error": "daily_dual_input_invalid"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

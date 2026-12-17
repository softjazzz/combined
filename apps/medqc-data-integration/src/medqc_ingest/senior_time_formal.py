"""按已核验的住院绑定预演或同步 Clinical 上级查房目录时间。"""

import argparse
import json
import os
import re
from collections import Counter
from contextlib import ExitStack, closing
from datetime import date, datetime
from pathlib import Path

from medqc_ingest import senior_time_preview as pairing
from medqc_ingest.clinical_daily import clinical_source_database, independent_database, require
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.daily_materials import digest
from medqc_ingest.domain import ErrorKind, IngestError, advisory_lock_key
from medqc_ingest.repositories.postgres import _connect

RULE = "senior-directory-time-v1"
TABLE = "sync_material.senior_directory_time"
KEYS = ("institute_id", "patient_id", "visit_id", "document_id")
CASE_WHERE = "institute_id=%s AND patient_id=%s AND visit_id=%s"
KEY_WHERE = CASE_WHERE + " AND document_id=%s"
VALUE_COLUMNS = (
    "record_datetime",
    "record_time_source",
    "clinical_evidence_sha256",
    "cache_body_sha256",
    "cache_submit_epoch",
    "source_epoch",
    "source_key_hash",
    "target_key_hash",
    "generation",
    "activation",
    "mapping_hash",
    "operation_id",
    "rule_version",
    "evidence_sha256",
)
WRITE_COLUMNS = ",".join((*KEYS, *VALUE_COLUMNS))
PLACEHOLDERS = ",".join(["%s"] * (len(KEYS) + len(VALUE_COLUMNS)))
UPDATES = ",".join(f"{col}=EXCLUDED.{col}" for col in VALUE_COLUMNS)


def _scope(binding, case, native, execute, approval_ref):
    clinical_source_database(binding.source)
    independent_database(binding.ingest, "ingest")
    independent_database(binding.cdm, "cdm")
    for key in (case,) if native is None else (case, native):
        require(
            isinstance(key, (tuple, list))
            and len(key) == 3
            and all(
                isinstance(k, str)
                and k.strip() == k
                and 0 < len(k) <= 256
                and all(ord(ch) >= 32 for ch in k)
                for k in key
            ),
            "senior_case_scope",
        )
    formal = binding.cdm.database == "medqc_sync_cdm"
    require(
        formal == (binding.source.database == "clinical_data")
        and binding.cdm.port == binding.ingest.port
        and (formal or binding.cdm.port == binding.source.port),
        "senior_mixed_endpoints",
    )
    if execute:
        require(
            isinstance(approval_ref, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", approval_ref) is not None,
            "senior_approval_ref",
        )
        require(not formal or binding.cdm.user == "medqc_sync", "senior_writer_role")
    return formal


def _target(stack, settings, case, execute, formal):
    conn = stack.enter_context(
        closing(
            _connect(
                settings, ErrorKind.CDM_CONNECT, "senior_directory_target", readonly=not execute
            )
        )
    )
    q = stack.enter_context(conn.cursor())
    # READ COMMITTED 保证等到发布锁后才读取当前目标代际。
    q.execute(
        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE"
        if execute
        else "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    q.execute("SET LOCAL statement_timeout='30s'")
    q.execute("SET LOCAL lock_timeout='10s'")
    q.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
    q.execute(
        "SELECT current_database(),current_user,current_setting('server_version_num')::int,"
        "current_setting('port')::int,current_setting('cluster_name')"
    )
    db, role, version, port, cluster = q.fetchone()
    require(
        db == settings.database
        and role == settings.user
        and port == settings.port
        and version // 10000 == 16
        and (formal or cluster == "delivery_synthetic"),
        "senior_live_target",
    )
    if execute:
        for scope in (
            "delivery:destination",
            "target:web.daily_course_record",
            "target:" + pairing.INTERFACE,
        ):
            q.execute("SELECT pg_advisory_xact_lock_shared(%s)", (advisory_lock_key(scope),))
        q.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            (advisory_lock_key("senior_directory:" + digest(list(case))),),
        )
    return conn, q


def _persist(q, case, row, previous, fingerprint, approval):
    keys = (*case, row["document_id"])
    if row["effect"] == "invalidated":
        q.execute(f"DELETE FROM {TABLE} WHERE {KEY_WHERE}", keys)
    else:
        proof = row["receipt"]
        values = (
            row["proposed_record_time"],
            row["proposed_record_time_source"],
            row["clinical_evidence_sha256"],
            row["cache_body_sha256"],
            row["cache_submit_epoch"],
            proof["source_epoch"],
            proof["source_key_hash"],
            proof["target_key_hash"],
            proof["generation"],
            proof["activation"],
            proof["mapping_hash"],
            proof["operation"],
            RULE,
            fingerprint,
        )
        q.execute(
            f"INSERT INTO {TABLE} ({WRITE_COLUMNS}) VALUES ({PLACEHOLDERS}) "
            f"ON CONFLICT ({','.join(KEYS)}) DO UPDATE SET {UPDATES}",
            (*keys, *values),
        )
    require(q.rowcount == 1, "senior_write_count")
    q.execute(
        "INSERT INTO sync_material.senior_directory_time_event "
        "(institute_id,patient_id,visit_id,document_id,action,reason,previous_sha256,"
        "current_sha256,rule_version,approval_ref) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (*keys, row["effect"], row["reason"], previous, fingerprint, RULE, approval),
    )


def _indexed_native(q, sq, clinical_institute, case, pinned):
    """底册限定查询范围，而索引与现存双向绑定在本次快照重新核对。"""
    from medqc_ingest.daily_dual import binding_rows

    expected = (clinical_institute, case[1], case[2])
    if pinned != expected:
        return None, "conflict"
    sq.execute(
        "SELECT DISTINCT institute_id,patient_id,visit_id "
        "FROM cache.clinical_patient_visit_cache_data "
        "WHERE patient_id=%s AND visit_id=%s AND institute_id=%s",
        (case[1], case[2], clinical_institute),
    )
    if sq.fetchall() != [expected]:
        return None, "missing"
    q.execute("SELECT to_regclass('sync_material.daily_dual_binding')")
    if q.fetchone()[0] is not None:
        current = binding_rows(q, case, expected)
        if current and current != [(*case, *expected)]:
            return None, "conflict"
    return expected, "verified"


def reconcile_visit(
    binding,
    case,
    native,
    *,
    execute=False,
    approval_ref=None,
    expect_evidence_sha256=None,
    index_policy=None,
):
    """锁覆盖整次住院的重新取证、差异和事件写入；技术异常回滚并交给调度重试。"""
    formal = _scope(binding, case, native, execute, approval_ref)
    case = tuple(case)
    native = tuple(native) if native is not None else None
    with ExitStack() as stack:
        conn, q = _target(stack, binding.cdm, case, execute, formal)
        # 源快照必须晚于锁；等待中的旧请求不能用旧证据覆盖刚完成的复核。
        iq = pairing.snapshot(
            stack, binding.ingest, ErrorKind.INGEST_CONNECT, protect_extract=execute
        )
        sq = pairing.snapshot(stack, binding.source, ErrorKind.SOURCE_CONNECT) if native else None
        if index_policy is not None:
            require(
                index_policy.target == ("formal" if formal else "isolated")
                and index_policy.business_institute == case[0],
                "senior_visit_index_scope",
            )
        binding_state = "missing"
        if native:
            institute = index_policy.clinical_institute if index_policy else native[0]
            native, binding_state = _indexed_native(q, sq, institute, case, native)
        rows = pairing.evaluate(iq, q, sq, case, native)
        q.execute(
            f"SELECT document_id,evidence_sha256 FROM {TABLE} WHERE {CASE_WHERE} "
            "ORDER BY document_id",
            case,
        )
        prior = dict(q.fetchall())
        standard_ids = {row["document_id"] for row in rows}
        for doc in sorted(prior.keys() - standard_ids):
            rows.append(
                {
                    "document_id": doc,
                    "action": "review",
                    "reason": "standard_missing",
                    "proposed_record_time": None,
                    "proposed_record_time_source": None,
                }
            )
        evidence = digest([RULE, list(case), list(native) if native else None, rows, prior])
        if expect_evidence_sha256 is not None:
            require(evidence == expect_evidence_sha256, "senior_preview_changed")
        for row in rows:
            previous = prior.get(row["document_id"])
            fingerprint = (
                digest([RULE, list(case), list(native), row])
                if row["action"] == "eligible"
                else None
            )
            if previous == fingerprint:
                effect = "unchanged"
            elif fingerprint is None:
                effect = "invalidated"
            else:
                effect = "inserted" if previous is None else "updated"
            row["effect"] = effect
            if execute and effect != "unchanged":
                _persist(q, case, row, previous, fingerprint, approval_ref)
        if execute:
            conn.commit()
    effects = Counter(r["effect"] for r in rows)
    fallback = sum(r["action"] != "eligible" for r in rows)
    counts = {
        "count": len(rows),
        "eligible": len(rows) - fallback,
        "fallback": fallback,
        **{k: effects[k] for k in ("inserted", "updated", "invalidated", "unchanged")},
        "reasons": dict(Counter(r["reason"] for r in rows)),
        "pending_retry": 0,
        "evidence_sha256": evidence,
        "binding_missing": int(binding_state == "missing"),
        "binding_conflicts": int(binding_state == "conflict"),
    }
    return rows, counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-config", required=True, type=Path)
    parser.add_argument("--case-bindings", required=True, type=Path)
    parser.add_argument("--case-bindings-sha256", required=True)
    parser.add_argument("--visit-id", required=True)
    parser.add_argument("--day", type=date.fromisoformat, help="底册业务日期，仅用于报告")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--approval-ref")
    parser.add_argument("--expect-evidence-sha256")
    args = parser.parse_args(argv)
    triggered = datetime.now(pairing.SHANGHAI)
    scope = {
        "mode": "execute" if args.execute else "preview",
        "day": args.day.isoformat() if args.day else None,
        "triggered_at": triggered.isoformat(),
    }
    try:
        case, native = pairing.select_case(
            args.case_bindings, args.case_bindings_sha256, args.visit_id
        )
        bindings = ControlRuntime.load(args.worker_config, role="worker").load_bindings()
        binding = bindings["clinical_primary_pilot"]
        require(binding.enabled, "senior_profile_disabled")
        policy = getattr(bindings.get("daily_dual"), "visit_index", None)
        with os.fdopen(
            os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
            "w",
            encoding="utf-8",
            newline="\n",
        ) as out:
            rows, counts = reconcile_visit(
                binding,
                case,
                native,
                execute=args.execute,
                approval_ref=args.approval_ref,
                expect_evidence_sha256=args.expect_evidence_sha256,
                index_policy=policy,
            )
            report = {
                **scope,
                **counts,
                "case": case,
                "native": native,
                "rule": RULE,
                "binding_sha256": args.case_bindings_sha256,
                "items": rows,
            }
            out.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps({**scope, **counts}))
        return 0
    except Exception as exc:
        code = exc.location if isinstance(exc, (IngestError, ControlError)) else type(exc).__name__
        print(
            json.dumps(
                {
                    **scope,
                    "error": code,
                    "pending_retry": int(
                        not isinstance(exc, (IngestError, ControlError))
                        or isinstance(exc, IngestError)
                        and exc.kind
                        in (
                            ErrorKind.LOCK,
                            ErrorKind.SOURCE_CONNECT,
                            ErrorKind.INGEST_CONNECT,
                            ErrorKind.CDM_CONNECT,
                        )
                    ),
                    "sqlstate": getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None),
                }
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

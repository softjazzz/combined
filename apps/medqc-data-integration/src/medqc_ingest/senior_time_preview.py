"""单次住院的查房记录时间配对预演，只读三个独立快照。"""

import argparse
import hashlib
import json
import os
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path

from medqc_ingest import clinical_roster as roster
from medqc_ingest.clinical_daily import (
    KEYS,
    clinical_source_database,
    independent_database,
    require,
)
from medqc_ingest.config import source_zone
from medqc_ingest.control.accepted import PROFILE, AcceptedManualCatalog
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.daily_materials import digest
from medqc_ingest.domain import (
    ErrorKind,
    IngestError,
    advisory_lock_key,
    normalize,
    project_record,
    sha256_hex,
)
from medqc_ingest.primary_store import _receipt
from medqc_ingest.repositories.postgres import _connect

INTERFACE = "web.senior_course_record"
SHANGHAI = source_zone("Asia/Shanghai")
RULE = "senior-time-preview-v3"
CLINICAL_CLOCK = "clinical_data.public.senior_course_record.record_time"


def compare(seniors, daily_count):
    if not seniors:
        return "review", "cross_type_only" if daily_count else "clinical_missing", None
    if len(seniors) != 1:
        return "review", "multiple_senior_candidates", None
    if daily_count:
        return "review", "cross_type_collision", None
    senior = seniors[0]
    if senior["is_deleted"] not in (None, "0") or senior["record_status"] is not None:
        return "review", "clinical_lifecycle_review", None
    clock = senior["record_time"]
    if not isinstance(clock, datetime) or clock.utcoffset() is None:
        return "review", "native_time_unconfirmed", None
    return "eligible", "unique_senior_document", clock.astimezone(SHANGHAI).isoformat()


def select_case(path, checksum, visit):
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == checksum, "senior_binding_hash")
    headers, rows = roster._csv_rows(data)
    require({*roster.CASE_FIELDS, *roster.NATIVE_FIELDS} <= set(headers), "senior_binding_headers")
    pairs = [
        (roster._identity(r, roster.CASE_FIELDS), roster._identity(r, roster.NATIVE_FIELDS))
        for r in rows
    ]
    matches = [(case, native) for case, native in pairs if case[2] == visit]
    require(len(matches) == 1, "senior_binding_not_unique")
    case, native = matches[0]
    require(sum(n == native for _, n in pairs) == 1, "senior_reverse_binding_not_unique")
    return case, native


def snapshot(stack, settings, kind, *, protect_extract=False):
    conn = stack.enter_context(closing(_connect(settings, kind, "senior_snapshot", readonly=True)))
    q = stack.enter_context(conn.cursor())
    if protect_extract:
        # 先拿会话共享锁再建快照，避免等锁前的旧修订盖过已提交的新代际。
        conn.autocommit = True
        q.execute(
            "SELECT pg_try_advisory_lock_shared(%s)", (advisory_lock_key("extract:" + INTERFACE),)
        )
        if not q.fetchone()[0]:
            raise IngestError(ErrorKind.LOCK, "senior_extract_busy")
        conn.autocommit = False
    q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    q.execute("SET LOCAL statement_timeout='15s'")
    q.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
    q.execute("SELECT current_database(),current_setting('transaction_read_only')")
    require(q.fetchone() == (settings.database, "on"), "senior_snapshot_identity")
    return q


def cache_proof(iq, cq, spec, keys, body, submit, epoch):
    source_key = digest(dict(zip(spec.key_fields, keys, strict=True)))
    target_key = digest(dict(zip(KEYS, keys, strict=True)))
    receipt = _receipt(cq, INTERFACE, source_key)
    if receipt is None or receipt[0] != epoch or receipt[4] != target_key:
        return None, "cache_receipt_unconfirmed"
    _, generation, mapping, activation, _ = receipt
    iq.execute(
        "SELECT r.payload,r.row_hash,r.completed_at FROM sync_delivery.revision r "
        "JOIN sync_delivery.current_revision v USING(interface_name,source_key_hash,generation) "
        "WHERE r.interface_name=%s AND r.source_key_hash=%s AND r.generation=%s",
        (INTERFACE, source_key, generation),
    )
    revision = iq.fetchone()
    if not revision:
        return None, "cache_revision_not_current"
    raw, row_hash, completed = revision
    if digest(raw) != row_hash or tuple(raw.get(k) for k in spec.key_fields) != keys:
        return None, "cache_revision_mismatch"
    projected = project_record(spec, raw, completed)
    if isinstance(submit, datetime) and submit.utcoffset() is not None:
        submit = submit.astimezone(SHANGHAI).replace(tzinfo=None)
    if projected["record_content"] != body or projected["submit_datetime"] != submit:
        return None, "cache_standard_row_mismatch"
    cq.execute(
        "SELECT o.operation_id::text FROM sync_delivery.operation o "
        "JOIN sync_delivery.operation_item i USING(operation_id) WHERE o.interface_name=%s "
        "AND o.source_epoch=%s AND o.mapping_hash=%s AND o.queue_hash=%s "
        "AND i.source_key_hash=%s AND i.generation=%s ORDER BY o.commit_order LIMIT 1",
        (INTERFACE, epoch, mapping, digest([mapping, activation]), source_key, generation),
    )
    operation = cq.fetchone()
    if not operation:
        return None, "cache_operation_missing"
    return {
        "source_epoch": epoch,
        "source_key_hash": source_key,
        "generation": generation,
        "activation": activation,
        "mapping_hash": mapping,
        "target_key_hash": target_key,
        "row_hash": row_hash,
        "operation": operation[0],
    }, None


def preview(binding, case, native):
    clinical_source_database(binding.source)
    independent_database(binding.ingest, "ingest")
    independent_database(binding.cdm, "cdm")
    with ExitStack() as stack:
        cq = snapshot(stack, binding.cdm, ErrorKind.CDM_CONNECT)
        iq = snapshot(stack, binding.ingest, ErrorKind.INGEST_CONNECT)
        sq = snapshot(stack, binding.source, ErrorKind.SOURCE_CONNECT)
        return evaluate(iq, cq, sq, case, native)


def evaluate(iq, cq, sq, case, native):
    spec = AcceptedManualCatalog().resolve_spec(PROFILE, INTERFACE)
    require(spec.key_fields == (*KEYS[:3], "documentid"), "senior_contract_keys")
    iq.execute("SELECT epoch::text FROM sync_delivery.identity")
    (epoch,) = iq.fetchone()
    cq.execute(
        "SELECT source_epoch::text,bootstrap_required FROM sync_delivery.contract "
        "WHERE interface_name=%s",
        (INTERFACE,),
    )
    ready = cq.fetchone() == (epoch, False)
    cq.execute(
        "SELECT document_id,record_content,submit_datetime,extract(epoch FROM submit_datetime) "
        "FROM cdm.senior_course_record "
        "WHERE institute_id=%s AND patient_id=%s AND visit_id=%s ORDER BY document_id",
        case,
    )
    standard = cq.fetchall()
    require(len(standard) == len({r[0] for r in standard}), "senior_duplicate_target_key")
    results = []
    for doc, body, submit, submit_epoch in standard:
        # 日常病程只查是否同号，不读取其正文或时间。
        if native is None or not ready:
            reason = "binding_unconfirmed" if native is None else "cache_contract_not_ready"
            results.append(
                {
                    "document_id": doc,
                    "action": "review",
                    "reason": reason,
                    "proposed_record_time": None,
                    "proposed_record_time_source": None,
                }
            )
            continue
        keys = (*native, doc)
        sq.execute(
            "SELECT count(*) FROM public.daily_course_record WHERE institute_id=%s "
            "AND patient_id=%s AND visit_id=%s AND document_id=%s",
            keys,
        )
        daily_count = sq.fetchone()[0]
        sq.execute(
            "SELECT record_time,record_content,is_deleted,record_status,last_modified_time "
            "FROM public.senior_course_record WHERE institute_id=%s "
            "AND patient_id=%s AND visit_id=%s AND document_id=%s",
            keys,
        )
        seniors = [
            dict(
                zip(
                    (
                        "record_time",
                        "body",
                        "is_deleted",
                        "record_status",
                        "last_modified_time",
                    ),
                    row,
                    strict=True,
                )
            )
            for row in sq.fetchall()
        ]
        seniors.sort(key=lambda s: digest({k: normalize(v) for k, v in s.items()}))
        proof, problem = cache_proof(iq, cq, spec, (*case, doc), body, submit, epoch)
        action, reason, proposed = compare(seniors, daily_count)
        if problem:
            action, reason, proposed = "review", problem, None
        results.append(
            {
                "document_id": doc,
                "cache_submit_datetime": submit.isoformat() if submit else None,
                "cache_submit_epoch": str(submit_epoch) if submit_epoch is not None else None,
                "cache_body_sha256": sha256_hex(body) if body is not None else None,
                "receipt": proof,
                "clinical_senior_count": len(seniors),
                "clinical_daily_count": daily_count,
                "clinical_body_sha256": [
                    sha256_hex(s["body"]) if isinstance(s["body"], str) else None for s in seniors
                ],
                "clinical_evidence_sha256": digest(
                    [
                        list(keys),
                        [{k: normalize(v) for k, v in s.items()} for s in seniors],
                    ]
                ),
                "proposed_record_time_source": (CLINICAL_CLOCK if proposed else None),
                "action": action,
                "reason": reason,
                "proposed_record_time": proposed,
            }
        )
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-config", required=True, type=Path)
    parser.add_argument("--case-bindings", required=True, type=Path)
    parser.add_argument("--case-bindings-sha256", required=True)
    parser.add_argument("--visit-id", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        case, native = select_case(args.case_bindings, args.case_bindings_sha256, args.visit_id)
        runtime = ControlRuntime.load(args.worker_config, role="worker")
        binding = runtime.load_bindings()["clinical_primary_pilot"]
        require(binding.enabled, "senior_profile_disabled")
        rows = preview(binding, case, native)
        summary = {
            "count": len(rows),
            "actions": dict(Counter(r["action"] for r in rows)),
            "reasons": dict(Counter(r["reason"] for r in rows)),
        }
        report = {
            **summary,
            "case": case,
            "native": native,
            "rule": RULE,
            "binding_sha256": args.case_bindings_sha256,
            "items": rows,
        }
        encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        with os.fdopen(
            os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
            "w",
            encoding="utf-8",
            newline="\n",
        ) as out:
            out.write(encoded)
        print(json.dumps(summary))
    except Exception as exc:
        # 驱动异常可能包含 SQL 参数或正文，普通日志只输出静态错误码。
        code = exc.location if isinstance(exc, (IngestError, ControlError)) else type(exc).__name__
        print(
            json.dumps(
                {
                    "error": code,
                    "sqlstate": getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None),
                }
            )
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

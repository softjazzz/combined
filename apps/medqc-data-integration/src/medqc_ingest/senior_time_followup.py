"""成功发布的底册和上级查房按住院驱动目录映射更新。"""

import json
from collections import Counter
from contextlib import closing
from datetime import date
from uuid import UUID

from medqc_ingest import clinical_roster as roster
from medqc_ingest.clinical_daily import require
from medqc_ingest.control.daily_followup import binding_scope
from medqc_ingest.control.runner import UnitFailure
from medqc_ingest.control.senior_counts import DOCUMENT_COUNTS, FALLBACK_REASONS
from medqc_ingest.daily_dual_runner import _published_roster
from medqc_ingest.domain import ErrorKind, IngestError, canonical_json, sha256_hex
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.senior_time_formal import reconcile_visit
from medqc_ingest.surgery_standard_single import _endpoint


def _run_cases(db, binding, files, cases, scope):
    fingerprint = sha256_hex(canonical_json([scope, sorted(cases)]))
    previous = db.execute("SELECT fingerprint FROM manifest").fetchall()
    require(not previous or previous == [(fingerprint,)], "senior_directory_roster_changed")
    if not previous:
        with db:
            db.execute("INSERT INTO manifest VALUES(?)", (fingerprint,))
            db.executemany(
                "INSERT INTO units(phase,unit_key,payload,state) VALUES('directory',?,?,'pending')",
                (
                    (sha256_hex(canonical_json(case)), canonical_json(case))
                    for case in sorted(cases)
                ),
            )

    def work(_key, item):
        case = tuple(item)
        # 仅按已授权的机构及底册键提出候选。正式入口在目标锁内核对实时索引和双向关系。
        candidate = (files.visit_index.clinical_institute, case[1], case[2])
        _, counts = reconcile_visit(
            binding,
            case,
            candidate,
            execute=True,
            approval_ref=files.senior_approval_ref,
            index_policy=files.visit_index,
        )
        summary = {
            "senior_" + key: counts[key]
            for key in (*DOCUMENT_COUNTS, "binding_missing", "binding_conflicts")
        }
        summary.update(
            {
                "senior_fallback_" + key: n
                for key, n in counts["reasons"].items()
                if key in FALLBACK_REASONS and n
            }
        )
        return "succeeded", summary

    for retry in (True, False):
        roster.run_units(db, "directory", retry=retry, worker=work)
    totals = Counter({"senior_" + key: 0 for key in DOCUMENT_COUNTS})
    totals.update(
        {
            "senior_binding_conflicts": 0,
            "senior_binding_missing": 0,
            "senior_pending_retry": 0,
            "senior_technical_failures": 0,
        }
    )
    for state, result in db.execute("SELECT state,result FROM units WHERE phase='directory'"):
        if state == "succeeded":
            totals.update(json.loads(result))
        else:
            totals["senior_pending_retry"] += 1
            totals["senior_technical_failures"] += int(state == "failed")
    if totals["senior_pending_retry"]:
        raise _retry(dict(totals))
    return {"counts": dict(totals)}


def _retry(counts):
    return UnitFailure(
        "daily_technical_failure",
        "senior_directory_followup",
        result={
            "code": "daily_technical_failure",
            "location": "senior_directory_followup",
            "counts": counts,
        },
    )


def followup_senior(job, files, binding):
    request = job["request"]
    policy = files.visit_index
    # 审批中指定的目标禁止被替换成另一环境。
    verify = _endpoint if policy.target == "formal" else require_isolated_target
    try:
        verify(binding.ingest, "ingest")
        verify(binding.cdm, "cdm")
        day = date.fromisoformat(request["start_date"])
        evidence = request["daily_dual_evidence"]["dependencies"]
        roster_result = _published_roster(binding, day, evidence, {}, trial=True)
        cases = {case for case in roster_result.cases if case[0] == policy.business_institute}
        job_id = str(UUID(job["job_id"]))
        path = files.state_directory / f"senior-directory-{job_id}.sqlite3"
        with closing(roster._private_db(path.with_suffix(".lock.sqlite3"), timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with closing(roster.open_run(path)) as db:
                return _run_cases(db, binding, files, cases, binding_scope(request))
    except UnitFailure:
        raise
    except IngestError as error:
        if (
            error.kind
            not in {
                ErrorKind.LOCK,
                ErrorKind.SOURCE_CONNECT,
                ErrorKind.INGEST_CONNECT,
                ErrorKind.CDM_CONNECT,
            }
            and error.location != "standard_busy"
        ):
            raise UnitFailure(
                error.kind,
                error.location,
                result={"error_kind": error.kind, "error_location": error.location},
            ) from None
    except Exception:
        # 未取得底册时只能报告一个待重试的作业，不能推算文书量。
        pass
    raise _retry({"senior_pending_retry": 1, "senior_technical_failures": 1})

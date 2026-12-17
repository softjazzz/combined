"""只读复核已完成的旧四类作业会新增哪些住院，只输出计数和摘要。"""

import argparse
from datetime import date
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from medqc_ingest import daily_dual_runner as runner
from medqc_ingest import primary_store
from medqc_ingest import surgery_standard as standard
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_visit_index import binding_csv
from medqc_ingest.control.daily_followup import validate_request
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.postgres import PostgresJobRepository
from medqc_ingest.control.profiles import FOUR_DOCUMENT_SCHEDULE_INTERFACES
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.domain import IngestError, canonical_json


def inspect_scope(job, day, binding, policy, check_visit=None):
    require(
        job and job["status"] == "succeeded" and job["source"] == "schedule",
        "four_roster_prior_job",
    )
    request = job["request"]
    validate_request(request)
    plan = request["daily_dual_evidence"]
    require(
        request["start_date"] == day.isoformat()
        and plan.get("four_documents") is True
        and "roster_mode" not in plan
        and policy
        and plan.get("binding_policy_sha256") == policy.digest()
        and plan["dependencies"].keys() == FOUR_DOCUMENT_SCHEDULE_INTERFACES,
        "four_roster_prior_scope",
    )
    anchors, exclusions = {}, {}
    published = runner._published_roster(
        binding,
        day,
        plan["dependencies"],
        {},
        trial=True,
        discharge_anchors=anchors,
        discharge_exclusions=exclusions,
    )
    raw = binding_csv(binding.source, published.cases, policy)
    resolved, ambiguous = runner._parse_bindings(raw, sha256(raw).hexdigest())
    with standard.locked_snapshot(binding.cdm, "cdm", (), readonly=True) as cq:
        ambiguous.update(runner._binding_conflicts(cq, published.cases, resolved))
    eligible = (anchors.keys() & resolved.keys()) - ambiguous.keys()
    result = {
        "day": day.isoformat(),
        "mr_roster": published.catalog_counts["mr_roster"],
        "discharge_only": len(anchors),
        "combined": len(published.cases),
        "discharge_only_bound": len(eligible),
        "discharge_only_binding_review": len(anchors) - len(eligible),
        "excluded_discharge_document_rows": exclusions,
        "anchor_sha256": primary_store.digest(sorted(anchors.items())),
    }
    if check_visit is not None:
        result["requested_visit_unique_and_bound"] = (
            sum(case[2] == check_visit for case in eligible) == 1
        )
    return result, {key: resolved[key] for key in sorted(eligible)}


def inspect(job, day, binding, policy, check_visit=None):
    return inspect_scope(job, day, binding, policy, check_visit)[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-config", type=Path, required=True)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--prior-four-job", type=UUID, required=True)
    parser.add_argument("--check-visit")
    args = parser.parse_args(argv)
    try:
        runtime = ControlRuntime.load(args.worker_config, role="worker")
        bindings = runtime.load_bindings()
        job = PostgresJobRepository(runtime.postgres).get_job(str(args.prior_four_job))
        result = inspect(
            job,
            args.day,
            bindings["clinical_primary_pilot"],
            bindings["daily_dual"].visit_index,
            args.check_visit,
        )
    except (ControlError, IngestError) as error:
        print(canonical_json({"error": error.location}))
        return 1
    print(canonical_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""运行质控试评。只消费已授权、按来源隔离的底册快照，不回查正式库或写入正式评分。"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from .case_identity import CaseRef
from .validation_material_source import is_explicitly_invalid_document_status
from .discharge_time import HOSPITAL_TIMEZONE, hospital_business_time
from .luxian_0609.customer_renderer import ensure_seven_state_fields
from .luxian_0609.evaluation_horizon import build_record_evaluation_horizon_snapshot
from .luxian_0609.execution import (
    aggregate_luxian_0609_orchestrated_results,
    prepare_luxian_0609_execution,
)
from .luxian_0609.phase_scope import partition_luxian_0609_rule_scope
from .luxian_0609.source_evidence_reader import (
    SnapshotSourceRows,
    SourceEvidenceUnavailable,
)
from .luxian_0609_rule_master import load_luxian_0609_rule_master


# 仅安排检查。时限结论、语义和评分逻辑仍由已有执行器负责。
CONTENT = {
    "LX0609-01-01-02": ("admission_record", "admission_record_diagnosis"),
    "LX0609-01-02-02": ("first_course_record", "first_course_record_diagnosis"),
    "LX0609-12-01-01": ("admission_record", "first_course_record"),
}
TIMERS = {
    "LX0609-01-02-01": (8, "first_course_record"),
    "LX0609-01-01-01": (24, "admission_record"),
    "LX0609-02-01-01": (48, "senior_course_record"),
    "LX0609-02-01-02": (72, "senior_course_record"),
}
STATUSES = {"HIGH", "NEW", "POSSIBLE", "LEAVING", "OUT", "CONFLICT"}
DOCUMENTS = frozenset(
    {
        "admission_record",
        "first_course_record",
        "senior_course_record",
        "daily_course_record",
        "discharge_record",
        "admission_record_diagnosis",
        "first_course_record_diagnosis",
        "diagnosis",
    }
)


def _instant(raw):
    value = datetime.fromisoformat(raw)
    if (
        value.utcoffset() != timedelta(hours=8)
        or value.isoformat(timespec="seconds") != raw
    ):
        raise ValueError("expected local second precision")
    return value.astimezone(HOSPITAL_TIMEZONE)


def _native(value):
    if (
        not isinstance(value, list)
        or len(value) != 3
        or not all(isinstance(k, str) and k.strip() == k and k for k in value)
    ):
        raise ValueError("invalid roster identity")
    return tuple(value)


@dataclass(frozen=True)
class TrialCase:
    ref: CaseRef
    status: str
    cutoff: datetime
    admission: datetime | None
    documents: dict[str, list[dict]]
    complete: bool

    def schedule(self):
        if self.status not in {"HIGH", "NEW"}:
            return []
        checks = []
        for rule, sources in CONTENT.items():
            ready = self.status == "HIGH" and all(
                self.documents.get(key) for key in sources
            )
            checks.append(
                {"rule_id": rule, "phase": "ready" if ready else "need_document"}
            )
        for rule, (hours, _) in TIMERS.items():
            due = self.admission + timedelta(hours=hours) if self.admission else None
            if not due:
                phase = "need_clock"
            elif self.cutoff < due:
                phase = "not_due"
            else:
                phase = (
                    "ready"
                    if self.complete and self.status == "HIGH"
                    else "need_coverage"
                )
            checks.append(
                {
                    "rule_id": rule,
                    "phase": phase,
                    "due": due.isoformat() if due else None,
                }
            )
        return checks

    def read(self, *, source_key, institute_id, patient_id, visit_id, source_schema):
        if (
            institute_id,
            patient_id,
            visit_id,
        ) != self.ref or source_schema is not None:
            raise ValueError("cross-case trial read")
        if source_key == "inpat_registration" and self.admission:
            rows = [
                {
                    **self.ref.as_dict(),
                    "admission_datetime": hospital_business_time(self.admission),
                }
            ]
        elif source_key in DOCUMENTS and (
            source_key in self.documents or self.complete
        ):
            rows = self.documents.get(source_key, [])
        else:
            raise SourceEvidenceUnavailable()
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=max(1, len(rows)),
            material_scope={
                "status": "available" if rows else "empty",
                "coverage": "complete" if self.complete else "unknown",
                "can_judge_clinical_absence": self.complete,
            },
        )


def load_trial_case(snapshot: Mapping[str, Any], ref: CaseRef) -> TrialCase:
    """仅接受服务端快照。NEW/POSSIBLE 仅展示核验信息。身份歧义不得拼接材料。"""
    if snapshot.get("contract") != "clinical_roster_v1" or not all(ref):
        raise ValueError("invalid roster contract")
    cutoff = _instant(snapshot["as_of"])
    rows = snapshot["rows"]
    matches = [r for r in rows if all(r.get(k) == v for k, v in ref.as_dict().items())]
    if len(matches) != 1:
        raise ValueError("roster binding unavailable")
    row = matches[0]
    native = _native(row["native"])
    if sum(r.get("native") == row["native"] for r in rows) != 1:
        raise ValueError("ambiguous native binding")
    status = row["status"]
    if (
        status not in STATUSES
        or row.get("verified_inpatient") is not False
        or _instant(row["checked_at"]) != cutoff
    ):
        raise ValueError("invalid roster status")
    if status in {"OUT", "CONFLICT", "LEAVING"}:
        return TrialCase(ref, status, cutoff, None, {}, False)
    admission = (
        _instant(row["admission_at"])
        if row.get("admission_precision") == "second"
        else None
    )
    if admission and admission > cutoff:
        raise ValueError("future admission")
    documents = {}
    keys = set()
    unrecognized_clinical_material = False
    for material in row["materials"]:
        if (
            _native(material["native"]) != native
            or _instant(material["seen"]) > cutoff
            or _instant(material["at"]) > cutoff
            or material["state"] != "active"
        ):
            raise ValueError("invalid frozen material")
        key = (material["source"], material["key"])
        if not key[1] or not material.get("version") or key in keys:
            raise ValueError("ambiguous document version")
        keys.add(key)
        # admit/round/note 是活动线索，不能直接当作完整文书。
        kind = material["kind"]
        if material["source"] != "clinical":
            continue
        if kind not in DOCUMENTS:
            unrecognized_clinical_material = True
            continue
        data = material["data"]
        if is_explicitly_invalid_document_status(data.get("document_status")):
            raise ValueError("invalid document status")
        if kind == "discharge_record":
            raise ValueError("discharge evidence needs review")
        if not data or any(
            k in data and data[k] != v for k, v in ref.as_dict().items()
        ):
            raise ValueError("document identity mismatch")
        documents.setdefault(kind, []).append({**data, **ref.as_dict()})
    coverage = row["coverage"]["clinical"]
    # v1 尚不签发完整性证明。后续必须逐文书核验来源、范围和版本。
    complete = bool(
        coverage.get("completeness") == "complete"
        and coverage.get("through")
        and _instant(coverage["through"]) == cutoff
        and set(coverage.get("complete_sources", ())) == DOCUMENTS
    )
    if unrecognized_clinical_material:
        complete = False
    return TrialCase(ref, status, cutoff, admission, documents, complete)


async def evaluate_trial(case: TrialCase, *, llm_client, settings):
    """结果仅供本次预览，无 batch job、终末结果、扣分、跨院缓存。"""
    if case.status != "HIGH":
        raise ValueError("pending roster verification")
    checks = case.schedule()
    selected = tuple(item["rule_id"] for item in checks if item["phase"] == "ready")
    if not selected:
        return checks
    active, paused = partition_luxian_0609_rule_scope(selected)
    if paused or set(active) != set(selected):
        raise ValueError("trial scope drift")
    day = case.cutoff.date().isoformat()
    (horizon,) = build_record_evaluation_horizon_snapshot(
        [
            {
                **case.ref.as_dict(),
                "scope": "running",
                "admission_datetime": case.admission,
            }
        ],
        task_frozen_date=day,
    )
    horizon["running_as_of"] = case.cutoff.isoformat()
    other, context = await prepare_luxian_0609_execution(
        rule_set_key="luxian_0609_qc_v1",
        prepared_rules=[],
        **case.ref.as_dict(),
        selected_customer_rule_ids=selected,
        medical_text="",
        evidence_payload={},
        llm_client=llm_client,
        settings=settings,
        evaluation_as_of_date=day,
        evaluation_horizon_snapshot=horizon,
        trial_row_reader=case.read,
    )
    if other or not context.enabled or not context.unified_engine_used:
        raise ValueError("trial execution unavailable")
    result = aggregate_luxian_0609_orchestrated_results(
        orchestrated={},
        context=context,
        visit_id=case.ref.visit_id,
        model_name="",
        evidence_payload={},
        execution_rule_count=len(selected),
    )
    if Counter(row["rule_id"] for row in result["results"]) != Counter(selected):
        raise ValueError("incomplete trial result")
    states = {r["rule_id"]: ensure_seven_state_fields(r) for r in result["results"]}
    for item in checks:
        state = states.get(item["rule_id"])
        if state:
            item.update(
                phase="evaluated",
                code=state["business_status_code"],
                label=state["business_status_label"],
            )
    return checks


def trial_view(case: TrialCase, checks=None):
    names = {r.rule_id: r.qc_point for r in load_luxian_0609_rule_master()}
    return {
        "formal": False,
        "status": case.status,
        "as_of": case.cutoff.isoformat(),
        "checks": [
            dict(item, title=names[item["rule_id"]])
            for item in (case.schedule() if checks is None else checks)
        ],
    }

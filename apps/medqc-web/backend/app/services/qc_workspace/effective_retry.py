"""按冻结病例规则对合并独立补跑。只选已保存结果，不做临床判断或重新渲染。"""

from __future__ import annotations

from collections.abc import Mapping

from ..case_identity import CaseRef
from ..qc_execution_errors import SafeExecutionError
from .case_ledger import (
    batch_status_summary, has_exact_case_identity, reconcile_batch_accounting, rule_id_from_mapping,
)
from .failed_rule_retry import (
    FAILED_RULE_RETRY_FILTER_KEY, FAILED_RULE_RETRY_SCHEMA_VERSION,
    merge_failed_rule_retry_results, merge_failed_rule_retry_rule_results,
)
from .partial_record_read import resolve_frozen_batch_rule_scopes, saved_record_rule_scope


def _pair(entry):
    return CaseRef.from_mapping(entry), rule_id_from_mapping(entry)


def frozen_rule_versions(rule_ids):
    from ..luxian_0609_rule_catalog import load_luxian_0609_rules

    wanted = set(rule_ids)
    return {r["rule_id"]: r["rule_version"] for r in load_luxian_0609_rules() if r["rule_id"] in wanted}


def _frozen_versions_map(job) -> dict[str, str]:
    raw = (job.get("summary") or {}).get("frozen_rule_versions")
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, str] = {}
    for key, value in raw.items():
        rule_id = str(key or "").strip().upper()
        version = str(value or "").strip()
        if rule_id and version:
            result[rule_id] = version
    return result


def _attempt_pairs(
    job,
    material_ids,
    material_job_id,
    versions,
    *,
    legacy_versions: set[str] | None = None,
    require_item_version: bool = False,
):
    filters = job["filters"]
    refs = [CaseRef.from_mapping(r) for r in filters["record_refs"]]
    if not refs or len(set(refs)) != len(refs) or not all(all(ref) for ref in refs):
        raise ValueError("retry_case_identity_mismatch")
    order = [(ref, rule) for ref in refs for rule in saved_record_rule_scope(filters, ref)]
    actual = [*job["items"], *job["failed_records"]]
    if (not all(has_exact_case_identity(row) for row in actual) or not order
            or len(actual) != len(order) or set(map(_pair, actual)) != set(order)):
        raise SafeExecutionError("retry_result_scope_mismatch")

    # 首轮全部规则失败时也保留取材指纹。旧协议没有指纹时仅允许同一已核验材料链。
    provenance = (job.get("summary") or {}).get("material_provenance") or {}
    fingerprints = {ref: set() for ref in refs}
    for ref in refs:
        source = provenance.get(ref.as_key()) or {}
        if source.get("origin_batch_job_id") not in (None, material_job_id):
            raise SafeExecutionError("retry_material_identity_mismatch")
        if source.get("material_fingerprint"):
            fingerprints[ref].add(source["material_fingerprint"])
    item_count = len(job["items"])
    for idx, row in enumerate(actual):
        is_delivered_item = idx < item_count
        ref, rule_id = _pair(row)
        if row.get("record_key") not in (None, "", ref.as_key()):
            raise ValueError("retry_case_identity_mismatch")
        rule_version = str(row.get("rule_version") or "").strip()
        if versions:
            expected_version = versions.get(rule_id)
            if not expected_version:
                raise SafeExecutionError("retry_result_scope_mismatch")
            if is_delivered_item and require_item_version and not rule_version:
                raise SafeExecutionError("retry_result_scope_mismatch")
            if rule_version and rule_version != expected_version:
                raise SafeExecutionError("retry_result_scope_mismatch")
        elif legacy_versions is not None:
            if is_delivered_item and require_item_version:
                if not rule_version or not legacy_versions or rule_version not in legacy_versions:
                    raise SafeExecutionError("retry_result_scope_mismatch")
            elif rule_version:
                if require_item_version and (not legacy_versions or rule_version not in legacy_versions):
                    raise SafeExecutionError("retry_result_scope_mismatch")
                if not require_item_version:
                    legacy_versions.add(rule_version)
        receipt = row.get("applicability_receipt") or {}
        for value in (row.get("case_material_fingerprint"), receipt.get("material_fingerprint")):
            if value:
                fingerprints[ref].add(value)
    for ref, values in fingerprints.items():
        fingerprint = next(iter(values), None)
        if len(values) > 1 or material_ids.setdefault(ref, fingerprint) != fingerprint:
            raise SafeExecutionError("retry_material_identity_mismatch")
    return order


def effective_batch(attempts, *, material_job_id):
    """上游校验不可变派生关系。这里校验规则、材料和待恢复集合，按根范围核账。"""
    root = attempts[0]
    filters = root["filters"]
    material_ids = {}
    # 绝不回退读取当前实时规则目录冒充历史冻结版本；仅采信持久化冻结版本或根尝试实存版本。
    versions = _frozen_versions_map(root)
    legacy_versions: set[str] = set()
    order = _attempt_pairs(
        root, material_ids, material_job_id, versions,
        legacy_versions=legacy_versions, require_item_version=False,
    )
    refs = list(material_ids)
    items, failures = root["items"], root["failed_records"]
    templates = []
    for retry in attempts[1:]:
        new = retry["filters"]
        if (any(root.get(k) != retry.get(k) for k in ("scope", "scene", "created_by"))
                or any(filters.get(k) != new.get(k) for k in (
                    "rule_set_key", "rule_set_version", "lx0609_task_settings",
                    "sample_pool_id", "validation_mode", "lx0609_reference_catalogs",
                    "record_evaluation_snapshot", "evaluation_horizon", "query_scope",
                ))):
            raise SafeExecutionError("retry_result_scope_mismatch")
        scope = new[FAILED_RULE_RETRY_FILTER_KEY]
        if (not isinstance(scope, Mapping) or scope.get("schema_version") != FAILED_RULE_RETRY_SCHEMA_VERSION
                or any(scope.get(k) != new.get(k) for k in ("rule_ids", "record_refs", "record_rule_map"))):
            raise SafeExecutionError("retry_result_scope_mismatch")
        own = _frozen_versions_map(retry)
        retry_rule_ids = {str(r or "").strip().upper() for r in (new.get("rule_ids") or ()) if str(r or "").strip()}
        if versions:
            if not retry_rule_ids.issubset(own.keys()):
                raise SafeExecutionError("retry_result_scope_mismatch")
            if any(versions.get(key) != value for key, value in own.items()):
                raise SafeExecutionError("retry_result_scope_mismatch")
        elif own:
            if not legacy_versions or any(value not in legacy_versions for value in own.values()):
                raise SafeExecutionError("retry_result_scope_mismatch")
        pairs = _attempt_pairs(
            retry, material_ids, material_job_id, versions,
            legacy_versions=legacy_versions, require_item_version=True,
        )
        if len(pairs) != scope.get("pending_count"):
            raise SafeExecutionError("retry_result_scope_mismatch")
        items, failures = merge_failed_rule_retry_results(
            base_items=items, base_failures=failures,
            retry_items=retry["items"], retry_failures=retry["failed_records"],
        )
        templates.extend(retry["rule_results"])

    rank = {key: n for n, key in enumerate(order)}
    items.sort(key=lambda row: rank[_pair(row)])
    failures.sort(key=lambda row: rank[_pair(row)])
    scopes = resolve_frozen_batch_rule_scopes(filters, verified_refs=refs)
    ledger = reconcile_batch_accounting(
        batch_items=items, batch_failures=failures, expected_rules=scopes.default_rules,
        expected_rules_by_case=scopes.expected_rules_by_case or None, strict_per_case=scopes.strict_per_case,
        execution_rule_count=len(filters["rule_ids"]), customer_rule_count=len(scopes.default_rules),
    )
    if ledger.unreconciled_record_keys:
        raise SafeExecutionError("retry_result_scope_mismatch")
    rules = merge_failed_rule_retry_rule_results(
        base_rule_results=root["rule_results"], retry_rule_results=templates,
        merged_items=items, merged_failures=failures, total_records=len(refs),
    )
    stats = batch_status_summary(items, failures, len(refs))
    summary = dict(root["summary"])
    summary.update(stats, **ledger.as_summary_counts())
    status = "failed" if failures else "completed"
    latest = attempts[-1]
    summary.update(
        execution_status=("partial_failed" if items and failures else status),
        rule_results=rules, failed_rule_ids=list(dict.fromkeys(rule_id_from_mapping(r) for r in failures)),
        success_count=ledger.complete_record_count, failed_count=len(failures),
        failed_record_count=len(refs) - ledger.complete_record_count,
        confirmed_defect_count=ledger.confirmed_issue_count,
        stream_state={**(summary.get("stream_state") or {}), "partial_item_count": len(items),
                      "partial_rule_result_count": len(rules)},
    )
    for key in ("failure_diagnostics", "failure_stage", "failure_reason_code", "_storage_compaction"):
        summary.pop(key, None)
    plan = dict((latest.get("summary") or {}).get("automatic_failed_rule_retry") or {})
    if not failures:
        plan.update(status="completed", should_retry=False)
    elif not latest["failed_records"]:
        plan.update(status="not_retryable", should_retry=False)
    plan.update(
        remaining_failure_count=len(failures), successor_job_id=latest["id"], successor_status=latest["status"],
        recovered_record_count=len({_pair(r)[0] for r in root["failed_records"]} - {_pair(r)[0] for r in failures}),
        recovered_rule_count=len(items) - len(root["items"]),
    )
    summary["automatic_failed_rule_retry"] = plan
    return {
        **root, "_verified_retry_ids": tuple(job["id"] for job in attempts),
        "summary": summary, "items": items, "failed_records": failures, "rule_results": rules,
        "status": status, "error_message": latest["error_message"] if failures else "",
        "updated_at": latest["updated_at"], "finished_at": latest["finished_at"],
        **{k: summary[k] for k in ("success_count", "failed_count", "issue_records", "compliant_records")},
    }


def resolve_current(session, table, root_row, *, decode, committing=None, prefetched=None):
    """沿唯一后继键读取；旧轮和未落定轮均不提供新结果。写入验证失败交事务回滚。"""
    from sqlalchemy import select
    from ..material_job_lineage import resolve_material_job_id, retry_successor_id

    found = dict(prefetched) if prefetched else {}
    found[root_row["id"]] = root_row

    def lookup(job_id):
        if job_id not in found:
            if prefetched is not None:
                return None
            row = session.execute(select(table).where(table.c.id == job_id)).mappings().first()
            if row is None:
                return None
            found[job_id] = row
        return found[job_id]

    rows = [root_row]
    attempts = []
    root = None
    recovered = 0
    interrupted = None
    pending = None
    while len(rows) < 64 and (rows[-1]["status"] == "failed" or len(rows) > 1):
        successor = lookup(retry_successor_id(rows[-1]))
        if successor is None:
            break
        child = decode(dict(successor))
        if not child["filters"].get(FAILED_RULE_RETRY_FILTER_KEY):
            break
        if not child["filters"].get("retry_lineage"):
            raise ValueError("retry_lineage_invalid")
        summary = child.get("summary") or {}
        # 增量预览即使碰巧含全部条目，也没有终态事务的交付资格。
        expected = ("completed" if not child["failed_records"] else
                    "partial_failed" if child["items"] else "failed")
        if (summary.get("execution_status") != expected or summary.get("execution_error")
                or child["status"] != ("completed" if expected == "completed" else "failed")
                or not (child["items"] or child["failed_records"])):
            # 已终止且没有交付资格的轮次只参与身份链。它不能贡献预览，
            # 也不能占住手动补跑的入口。运行中的任务仍返回原后继。
            if child["status"] == "canceled" or (child["status"] == "failed" and
                    (summary.get("execution_error") or not (child["items"] or child["failed_records"]))):
                interrupted = child
                rows.append(successor)
                continue
            pending = child
            break
        root = root or decode(dict(root_row))
        rows.append(successor)
        interrupted = None
        attempts.append(child)
        recovered += len(child["items"])
        if not child["failed_records"] and recovered >= len(root["failed_records"]):
            break
        if committing == child["id"]:
            break
    if committing and (interrupted or committing != rows[-1]["id"]):
        raise ValueError("retry_result_chain_invalid")
    if len(rows) == 1 and not pending:
        return None
    origin = resolve_material_job_id(successor if pending else rows[-1], lookup)
    attempts.insert(0, root or decode(dict(root_row)))
    if len(rows) > 1 and not isinstance((attempts[0]["summary"] or {}).get("rule_results"), list):
        return None
    current = effective_batch(attempts, material_job_id=origin) if len(attempts) > 1 else attempts[0]
    if interrupted:
        current["_interrupted_retry_id"] = interrupted["id"]
    if pending or interrupted:
        _pending_plan(current, pending or interrupted)
    return current


def _pending_plan(current, pending):
    """只显示运行信息。没有可核账条目时，不得将后继的终态当作临床结果。"""
    lineage = pending["filters"]["retry_lineage"]
    if lineage.get("trigger") != "automatic" or not current.get("summary"):
        return
    plan = dict(current["summary"].get("automatic_failed_rule_retry") or {})
    status = pending["status"]
    active = status in {"queued", "running"}
    plan.update(status=status if active else "interrupted", should_retry=active,
                successor_job_id=pending["id"], successor_status=status,
                completed_attempts=lineage["attempt"] - int(active))
    if active:
        plan.update(next_attempt=lineage["attempt"])
    else:
        plan.pop("next_attempt", None)
        plan["reason_code"] = "retry_execution_interrupted"
    current["summary"]["automatic_failed_rule_retry"] = plan

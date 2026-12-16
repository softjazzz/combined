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


def _require_mapping(value, reason_code: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise SafeExecutionError(reason_code)
    return value


def _optional_mapping(value, reason_code: str) -> Mapping:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise SafeExecutionError(reason_code)
    return value


def _require_list(value, reason_code: str) -> list:
    if not isinstance(value, list):
        raise SafeExecutionError(reason_code)
    return value


def _optional_str(value, reason_code: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SafeExecutionError(reason_code)
    return value


def unrecovered_case_refs_for_delivery(job) -> set[CaseRef]:
    """根据当前权威有效交付返回不可采信完整信封（仍未完整恢复）的病例集合。

    1. 凡仍在 ``failed_records`` 中的病例一律视为未恢复；
    2. 若历史补跑链核验失信（``summary.retry_result_error`` 非空），或某病例在 ``items``
       中已有部分条目但未覆盖该病例冻结应交付规则范围 ``saved_record_rule_scope``，
       同样拒绝采信该病例对应的根 Canonical Envelope，防止清空/损坏 ``failed_records``
       后误采旧完整信封；
    3. 正常单次运行部分失败且无 ``retry_result_error`` 时，已完成病例（其 ``items_json``
       可能已按列表压缩为空，结果保存在独立 Canonical Envelope 中）不被误标为未恢复。
    """
    if not isinstance(job, Mapping):
        return set()
    raw_failures = job.get("failed_records")
    raw_items = job.get("items")
    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    summary = job.get("summary") if isinstance(job.get("summary"), Mapping) else {}
    chain_degraded = bool(summary.get("retry_result_error"))

    unrecovered: set[CaseRef] = set()
    all_case_refs: set[CaseRef] = set()

    if isinstance(raw_failures, list):
        for row in raw_failures:
            if isinstance(row, Mapping):
                ref = CaseRef.from_mapping(row)
                if all(ref):
                    unrecovered.add(ref)
                    all_case_refs.add(ref)

    delivered_rules_by_ref: dict[CaseRef, list[str]] = {}
    if isinstance(raw_items, list):
        for row in raw_items:
            if not isinstance(row, Mapping):
                continue
            ref = CaseRef.from_mapping(row)
            if not all(ref):
                continue
            all_case_refs.add(ref)
            rule_id = rule_id_from_mapping(row)
            if rule_id:
                delivered_rules_by_ref.setdefault(ref, []).append(rule_id)

    for field in ("record_refs", "result_record_refs"):
        raw_refs = filters.get(field)
        if isinstance(raw_refs, list):
            for entry in raw_refs:
                if isinstance(entry, Mapping):
                    ref = CaseRef.from_mapping(entry)
                    if all(ref):
                        all_case_refs.add(ref)

    for ref in all_case_refs:
        if ref in unrecovered:
            continue
        delivered = delivered_rules_by_ref.get(ref, [])
        if not chain_degraded and not delivered:
            continue
        try:
            expected_rules = saved_record_rule_scope(filters, ref)
        except (ValueError, TypeError):
            if chain_degraded:
                unrecovered.add(ref)
            continue
        if not expected_rules:
            if chain_degraded:
                unrecovered.add(ref)
            continue
        if len(delivered) != len(expected_rules) or set(delivered) != set(expected_rules):
            unrecovered.add(ref)

    return unrecovered


def frozen_rule_versions(rule_ids):
    from ..luxian_0609_rule_catalog import load_luxian_0609_rules

    wanted = set(rule_ids)
    return {r["rule_id"]: r["rule_version"] for r in load_luxian_0609_rules() if r["rule_id"] in wanted}


def _frozen_versions_map(job) -> dict[str, str]:
    summary = _optional_mapping(job.get("summary"), "retry_result_scope_mismatch")
    raw = summary.get("frozen_rule_versions")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise SafeExecutionError("retry_result_scope_mismatch")
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or (value is not None and not isinstance(value, str)):
            raise SafeExecutionError("retry_result_scope_mismatch")
        rule_id = key.strip().upper()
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
    require_item_version: bool = False,
):
    filters = _require_mapping(job.get("filters"), "retry_result_scope_mismatch")
    summary = _optional_mapping(job.get("summary"), "retry_result_scope_mismatch")
    raw_refs = filters.get("record_refs")
    if not isinstance(raw_refs, list) or any(not isinstance(r, Mapping) for r in raw_refs):
        raise ValueError("retry_case_identity_mismatch")
    refs = [CaseRef.from_mapping(r) for r in raw_refs]
    if not refs or len(set(refs)) != len(refs) or not all(all(ref) for ref in refs):
        raise ValueError("retry_case_identity_mismatch")
    order = [(ref, rule) for ref in refs for rule in saved_record_rule_scope(filters, ref)]
    raw_items = _require_list(job.get("items"), "retry_result_scope_mismatch")
    raw_failures = _require_list(job.get("failed_records"), "retry_result_scope_mismatch")
    actual = [*raw_items, *raw_failures]
    if (any(not isinstance(row, Mapping) for row in actual)
            or not all(has_exact_case_identity(row) for row in actual) or not order
            or len(actual) != len(order) or set(map(_pair, actual)) != set(order)):
        raise SafeExecutionError("retry_result_scope_mismatch")

    # 首轮全部规则失败时也保留取材指纹。旧协议没有指纹时仅允许同一已核验材料链。
    provenance = _optional_mapping(
        summary.get("material_provenance"), "retry_material_identity_mismatch"
    )
    fingerprints = {ref: set() for ref in refs}
    for ref in refs:
        source = _optional_mapping(
            provenance.get(ref.as_key()), "retry_material_identity_mismatch"
        )
        if source.get("origin_batch_job_id") not in (None, material_job_id):
            raise SafeExecutionError("retry_material_identity_mismatch")
        source_fp = _optional_str(
            source.get("material_fingerprint"), "retry_material_identity_mismatch"
        )
        if source_fp:
            fingerprints[ref].add(source_fp)
    item_count = len(raw_items)
    for idx, row in enumerate(actual):
        is_delivered_item = idx < item_count
        ref, rule_id = _pair(row)
        if row.get("record_key") not in (None, "", ref.as_key()):
            raise ValueError("retry_case_identity_mismatch")
        raw_rule_version = row.get("rule_version")
        if raw_rule_version is not None and not isinstance(raw_rule_version, str):
            raise SafeExecutionError("retry_result_scope_mismatch")
        rule_version = str(raw_rule_version or "").strip()
        if not require_item_version:
            # 根尝试：仅按本 rule_id 记录持久化版本，严禁跨规则共享版本集合或回退实时目录。
            if rule_version:
                existing_version = versions.get(rule_id)
                if existing_version and existing_version != rule_version:
                    raise SafeExecutionError("retry_result_scope_mismatch")
                versions[rule_id] = rule_version
        else:
            # 补跑尝试：对应 rule_id 必须在根尝试已有持久化版本证据且完全一致；无证据或冲突一律拒合。
            expected_version = versions.get(rule_id)
            if not expected_version:
                raise SafeExecutionError("retry_result_scope_mismatch")
            if is_delivered_item and not rule_version:
                raise SafeExecutionError("retry_result_scope_mismatch")
            if rule_version and rule_version != expected_version:
                raise SafeExecutionError("retry_result_scope_mismatch")
        receipt = _optional_mapping(
            row.get("applicability_receipt"), "retry_material_identity_mismatch"
        )
        for value in (
            _optional_str(row.get("case_material_fingerprint"), "retry_material_identity_mismatch"),
            _optional_str(receipt.get("material_fingerprint"), "retry_material_identity_mismatch"),
        ):
            if value:
                fingerprints[ref].add(value)
    for ref, values in fingerprints.items():
        fingerprint = next(iter(values), None)
        if len(values) > 1 or material_ids.setdefault(ref, fingerprint) != fingerprint:
            raise SafeExecutionError("retry_material_identity_mismatch")
    return order


def effective_batch(attempts, *, material_job_id, include_rule_results: bool = True):
    """上游校验不可变派生关系。这里校验规则、材料和待恢复集合，按根范围核账。"""
    root = _require_mapping(attempts[0], "retry_result_scope_mismatch")
    filters = _require_mapping(root.get("filters"), "retry_result_scope_mismatch")
    root_summary = _optional_mapping(root.get("summary"), "retry_result_scope_mismatch")
    material_ids = {}
    # 绝不回退读取当前实时规则目录，也绝不用跨规则版本集合背书；仅按 rule_id 采信根尝试持久化版本。
    root_frozen_versions = _frozen_versions_map(root)
    versions = dict(root_frozen_versions)
    order = _attempt_pairs(
        root, material_ids, material_job_id, versions,
        require_item_version=False,
    )
    refs = list(material_ids)
    items, failures = root["items"], root["failed_records"]
    templates = []
    for retry in attempts[1:]:
        retry = _require_mapping(retry, "retry_result_scope_mismatch")
        new = _require_mapping(retry.get("filters"), "retry_result_scope_mismatch")
        if (any(root.get(k) != retry.get(k) for k in ("scope", "scene", "created_by"))
                or any(filters.get(k) != new.get(k) for k in (
                    "rule_set_key", "rule_set_version", "lx0609_task_settings",
                    "sample_pool_id", "validation_mode", "lx0609_reference_catalogs",
                    "record_evaluation_snapshot", "evaluation_horizon", "query_scope",
                ))):
            raise SafeExecutionError("retry_result_scope_mismatch")
        scope = new.get(FAILED_RULE_RETRY_FILTER_KEY)
        if (not isinstance(scope, Mapping) or scope.get("schema_version") != FAILED_RULE_RETRY_SCHEMA_VERSION
                or any(scope.get(k) != new.get(k) for k in ("rule_ids", "record_refs", "record_rule_map"))):
            raise SafeExecutionError("retry_result_scope_mismatch")
        own = _frozen_versions_map(retry)
        raw_retry_rule_ids = new.get("rule_ids")
        if not isinstance(raw_retry_rule_ids, (list, tuple)):
            raise SafeExecutionError("retry_result_scope_mismatch")
        retry_rule_ids = {str(r or "").strip().upper() for r in raw_retry_rule_ids if str(r or "").strip()}
        if root_frozen_versions and not retry_rule_ids.issubset(own.keys()):
            raise SafeExecutionError("retry_result_scope_mismatch")
        if any(not versions.get(key) or versions.get(key) != value for key, value in own.items()):
            raise SafeExecutionError("retry_result_scope_mismatch")
        pairs = _attempt_pairs(
            retry, material_ids, material_job_id, versions,
            require_item_version=True,
        )
        if len(pairs) != scope.get("pending_count"):
            raise SafeExecutionError("retry_result_scope_mismatch")
        items, failures = merge_failed_rule_retry_results(
            base_items=items, base_failures=failures,
            retry_items=retry["items"], retry_failures=retry["failed_records"],
        )
        if include_rule_results:
            retry_rr = _require_list(retry.get("rule_results"), "retry_result_scope_mismatch")
            templates.extend(retry_rr)

    rank = {key: n for n, key in enumerate(order)}
    items.sort(key=lambda row: rank[_pair(row)])
    failures.sort(key=lambda row: rank[_pair(row)])
    scopes = resolve_frozen_batch_rule_scopes(filters, verified_refs=refs)
    root_rule_ids = filters.get("rule_ids")
    if not isinstance(root_rule_ids, (list, tuple)):
        raise SafeExecutionError("retry_result_scope_mismatch")
    ledger = reconcile_batch_accounting(
        batch_items=items, batch_failures=failures, expected_rules=scopes.default_rules,
        expected_rules_by_case=scopes.expected_rules_by_case or None, strict_per_case=scopes.strict_per_case,
        execution_rule_count=len(root_rule_ids), customer_rule_count=len(scopes.default_rules),
    )
    if ledger.unreconciled_record_keys:
        raise SafeExecutionError("retry_result_scope_mismatch")
    rules = (
        merge_failed_rule_retry_rule_results(
            base_rule_results=_require_list(root.get("rule_results"), "retry_result_scope_mismatch"),
            retry_rule_results=templates,
            merged_items=items, merged_failures=failures, total_records=len(refs),
        )
        if include_rule_results
        else []
    )
    stats = batch_status_summary(items, failures, len(refs))
    summary = dict(root_summary)
    summary.update(stats, **ledger.as_summary_counts())
    status = "failed" if failures else "completed"
    latest = attempts[-1]
    latest_summary = _optional_mapping(latest.get("summary"), "retry_result_scope_mismatch")
    raw_stream_state = summary.get("stream_state")
    stream_state = dict(raw_stream_state) if isinstance(raw_stream_state, Mapping) else {}
    summary.update(
        execution_status=("partial_failed" if items and failures else status),
        rule_results=rules, failed_rule_ids=list(dict.fromkeys(rule_id_from_mapping(r) for r in failures)),
        success_count=ledger.complete_record_count, failed_count=len(failures),
        failed_record_count=len(refs) - ledger.complete_record_count,
        confirmed_defect_count=ledger.confirmed_issue_count,
        stream_state={**stream_state, "partial_item_count": len(items),
                      "partial_rule_result_count": len(rules)},
    )
    for key in ("failure_diagnostics", "failure_stage", "failure_reason_code", "_storage_compaction"):
        summary.pop(key, None)
    raw_plan = latest_summary.get("automatic_failed_rule_retry")
    plan = dict(raw_plan) if isinstance(raw_plan, Mapping) else {}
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


def resolve_current(
    session, table, root_row, *, decode, committing=None, prefetched=None, include_rule_results: bool = True
):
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
        child_filters = _require_mapping(child.get("filters"), "retry_result_scope_mismatch")
        if not child_filters.get(FAILED_RULE_RETRY_FILTER_KEY):
            break
        if not isinstance(child_filters.get("retry_lineage"), Mapping):
            raise ValueError("retry_lineage_invalid")
        summary = _optional_mapping(child.get("summary"), "retry_result_scope_mismatch")
        child_items = _require_list(child.get("items"), "retry_result_scope_mismatch")
        child_failures = _require_list(child.get("failed_records"), "retry_result_scope_mismatch")
        # 增量预览即使碰巧含全部条目，也没有终态事务的交付资格。
        expected = ("completed" if not child_failures else
                    "partial_failed" if child_items else "failed")
        if (summary.get("execution_status") != expected or summary.get("execution_error")
                or child["status"] != ("completed" if expected == "completed" else "failed")
                or not (child_items or child_failures)):
            # 已终止且没有交付资格的轮次只参与身份链。它不能贡献预览，
            # 也不能占住手动补跑的入口。运行中的任务仍返回原后继。
            if child["status"] == "canceled" or (child["status"] == "failed" and
                    (summary.get("execution_error") or not (child_items or child_failures))):
                interrupted = child
                rows.append(successor)
                continue
            pending = child
            break
        root = root or decode(dict(root_row))
        rows.append(successor)
        interrupted = None
        attempts.append(child)
        recovered += len(child_items)
        if not child_failures and recovered >= len(root["failed_records"]):
            break
        if committing == child["id"]:
            break
    if committing and (interrupted or committing != rows[-1]["id"]):
        raise ValueError("retry_result_chain_invalid")
    if len(rows) == 1 and not pending:
        return None
    origin = resolve_material_job_id(successor if pending else rows[-1], lookup)
    attempts.insert(0, root or decode(dict(root_row)))
    root_summary = _optional_mapping(attempts[0].get("summary"), "retry_result_scope_mismatch")
    if len(rows) > 1 and not isinstance(root_summary.get("rule_results"), list):
        return None
    current = (
        effective_batch(
            attempts, material_job_id=origin, include_rule_results=include_rule_results
        )
        if len(attempts) > 1
        else attempts[0]
    )
    if interrupted:
        current["_interrupted_retry_id"] = interrupted["id"]
    if pending or interrupted:
        _pending_plan(current, pending or interrupted)
    return current


def _pending_plan(current, pending):
    """只显示运行信息。没有可核账条目时，不得将后继的终态当作临床结果。"""
    pending_filters = pending.get("filters") if isinstance(pending, Mapping) else None
    lineage = pending_filters.get("retry_lineage") if isinstance(pending_filters, Mapping) else None
    current_summary = current.get("summary") if isinstance(current, Mapping) else None
    if (not isinstance(lineage, Mapping) or lineage.get("trigger") != "automatic"
            or not isinstance(current_summary, dict) or not current_summary):
        return
    attempt_no = lineage.get("attempt")
    if not isinstance(attempt_no, int) or isinstance(attempt_no, bool):
        return
    raw_plan = current_summary.get("automatic_failed_rule_retry")
    plan = dict(raw_plan) if isinstance(raw_plan, Mapping) else {}
    status = pending["status"]
    active = status in {"queued", "running"}
    plan.update(status=status if active else "interrupted", should_retry=active,
                successor_job_id=pending["id"], successor_status=status,
                completed_attempts=attempt_no - int(active))
    if active:
        plan.update(next_attempt=attempt_no)
    else:
        plan.pop("next_attempt", None)
        plan["reason_code"] = "retry_execution_interrupted"
    current_summary["automatic_failed_rule_retry"] = plan

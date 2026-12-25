"""安全结果的角色投影。只筛选已保存的结论和证据，不参与执行、重试及临床判断。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Optional

from ...core.demo_policy import (
    can_view_full_qc_results,
    extract_normalized_roles,
    is_demo_production_mutation_blocked,
)
from ...core.roles import effective_roles
from ..luxian_0609.customer_renderer import (
    ensure_seven_state_fields,
    project_saved_item_for_role,
    summarize_seven_state_counts,
)

_DEMO_FULL_RESULT_ROLES = frozenset({"sync_admin", "super_admin", "developer"})
_CONFIRMED_ISSUES_FULL_RESULT_ROLES = frozenset(
    {"admin", "qc_manager", "qc_staff", "sync_admin", "super_admin", "developer"}
)


def extract_viewer_roles(current_user: Optional[Mapping[str, Any]]) -> set[str]:
    return extract_normalized_roles(current_user)


def is_restricted_demo_account(current_user: Optional[Mapping[str, Any]]) -> bool:
    """统一受限演示账号判定（破坏性写操作与内部排障保护边界）：
    显式 is_demo_account==True 且不具备全局运维角色（sync_admin/super_admin/developer）。
    """
    return is_demo_production_mutation_blocked(current_user)


def is_restricted_result_viewer(current_user: Optional[Mapping[str, Any]]) -> bool:
    """统一后端结果可见角色策略：
    - 超级管理员（super_admin/sync_admin/developer）与非演示正式管理/质控角色可查看全部七状态（S01-S07）及工程诊断；
    - 非超管功能演示账号（is_demo_account=True）仅返回客户面向已确认医疗结论（解耦业务全功能操作权与工程态结果可见性）；
    - 纯医生仍仅可看已确认问题（S02），不扩大普通医生权限。
    """
    if not isinstance(current_user, Mapping):
        return False
    if is_restricted_demo_account(current_user):
        return True
    roles = extract_viewer_roles(current_user)
    if "doctor" in roles and not can_view_full_qc_results(current_user):
        return True
    return False


_DIAGNOSTICS = (
    "retry_result_error", "result_ready_pending", "data_quality_gap_records", "data_gap_details",
    "delivery_contract_diagnostics", "model_failure_diagnostics",
    "record_status_breakdown", "missing_sources", "missing_fields",
    "debug", "error", "error_message", "execution_error", "review_report",
    "automatic_failed_rule_retry", "failed_rule_retry_material_failure",
    "material_failure", "semantic_extraction_failures",
    "material_provenance", "_storage_compaction", "_verified_retry_ids", "_interrupted_retry_id",
    "total_tokens", "tokens_total", "prompt_tokens", "completion_tokens",
    "token_usage", "token_profile", "performance_results",
    "filters", "record_ids", "record_refs", "record_evaluation_snapshot",
    "clinical_source", "lx0609_task_runtime", "lx0609_task_settings",
    "lx0609_reference_catalogs", "created_by",
)
_RESTRICTED_ITEM_PRIVATE_KEYS = (
    "patient_id", "patient_name", "visit_id", "institute_id",
    "record_key", "case_identity", "case_material_fingerprint", "applicability_receipt",
)
_RECORD_DETAILS = (
    "failed_rules", "failed_rule_ids", "missing_rule_ids",
    "conflicting_rule_ids", "unexpected_rule_ids",
)
_STATUS_COUNTS = ("status_counts", "status_breakdown", "display_status_counts")
_HIDDEN_COUNTS = (
    "uncertain_records", "data_quality_gap_count", "not_applicable_records",
    "not_executed_records", "rejected_by_system_count", "technical_error_internal_count",
)


def carry_safe_gap_details(raw: dict, projected: dict, *, is_safe) -> None:
    """批详情沿用信封的资料缺口说明。仅接受公开字段并复用客户文本脱敏校验。"""
    details = raw.get("data_gap_details")
    if not isinstance(details, dict) or details.get("reason_code") != projected["reason_code"]:
        # 旧导出只有未经结构化确认的 findings，仍按原合同返回通用文案。
        return

    def public(value):
        return isinstance(value, str) and value.strip() and is_safe(value, identity=raw)

    # 部分已保存结果只有 findings，通用 customer_message 不能替代该条的具体说明。
    findings = raw.get("findings")
    if not raw.get("conclusion") and not raw.get("customer_conclusion") and public(findings):
        projected.update(conclusion=findings, findings=findings, customer_conclusion=findings)

    safe = {"reason_code": projected["reason_code"]}
    for key in ("reason_label", "customer_message", "trigger_reason_code"):
        value = details.get(key)
        if public(value):
            safe[key] = value
    for key in (
        "missing_sources", "missing_fields", "required_document_types", "evaluation_window",
        "required_sources", "unavailable_sources", "missing_evidence",
    ):
        values = details.get(key, raw.get(key))
        if isinstance(values, list):
            safe[key] = [value for value in values if public(value)]
    count = details.get("window_available_count")
    if type(count) is int and count >= 0:
        safe["window_available_count"] = count
    if len(safe) > 1:
        projected["data_gap_details"] = safe
        for top_key in ("missing_sources", "missing_fields"):
            if safe.get(top_key) and not projected.get(top_key):
                projected[top_key] = list(safe[top_key])


def retry_material_counts(summary: dict) -> dict | None:
    """仅保留失败补跑的两个计数与历史结果可读标记，不传原始错误。"""
    raw = summary.get("failed_rule_retry_material_failure")
    if not isinstance(raw, dict) or type(raw.get("preserved_results_readable")) is not bool:
        return None
    keys = ("attempted_item_count", "material_failed_record_count")
    if any(type(raw.get(key)) is not int or raw[key] < 0 for key in keys):
        return None
    return {key: raw[key] for key in (*keys, "preserved_results_readable")}


def _confirmed(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    status = str(row.get("status") or row.get("result_status") or row.get("display_status") or "").strip().lower()
    # 兼容旧版只有布尔标记的摘要，标记与实际状态矛盾时不能输出给医生。
    flag = row.get("is_confirmed_issue")
    return (status == "non_compliant" and flag is not False) if status else flag is True


def _project_rows(container: dict, key: str, restricted: bool) -> None:
    rows = container.get(key)
    if not isinstance(rows, list):
        return
    projected = []
    for row in rows:
        if restricted and not _confirmed(row):
            continue
        item = project_saved_item_for_role(row, role="doctor" if restricted else "admin")
        if isinstance(item, dict) and restricted:
            _strip_diagnostics(item)
            for private_key in _RESTRICTED_ITEM_PRIVATE_KEYS:
                item.pop(private_key, None)
            if "data_gap_subcode" in item:
                item["data_gap_subcode"] = None
            if any(k in item for k in ("business_status_code", "business_status", "business_status_label", "business_reason_summary", "business_dimension")):
                item["business_status_code"] = "S02"
                item["business_status"] = "non_compliant"
                item["business_status_label"] = "不合规"
                item["business_reason_summary"] = "不合规"
                item["business_dimension"] = "clinical"
        projected.append(item)
    container[key] = projected


def _strip_diagnostics(container: dict) -> None:
    for key in _DIAGNOSTICS:
        container.pop(key, None)
    for key in (*_RECORD_DETAILS, "failed_records"):
        if key in container:
            container[key] = []
    for key in _HIDDEN_COUNTS:
        if key in container:
            container[key] = 0
    for key in _STATUS_COUNTS:
        counts = container.get(key)
        if isinstance(counts, dict):
            count = counts.get("non_compliant")
            container[key] = {"non_compliant": count} if type(count) is int and count > 0 else {}
    seven_counts = container.get("seven_state_counts")
    if isinstance(seven_counts, dict):
        s02_count = seven_counts.get("S02")
        container["seven_state_counts"] = {"S02": s02_count} if type(s02_count) is int and s02_count > 0 else {}


def _project_summary(summary: dict, *, restricted: bool, rows: list | None) -> dict:
    result = dict(summary)
    if restricted:
        _strip_diagnostics(result)
        retry_counts = retry_material_counts(summary)
        if retry_counts is not None:
            result["failed_rule_retry_material_failure"] = retry_counts
        result.pop("rule_results", None)
        result.pop("failed_rule_ids", None)
        # 列表紧凑响应没有明细，不能据此清零确定问题数。执行统计始终沿用原始账本。
        if rows is not None:
            count = len(rows)
            result["result_count"] = count
            refs = {
                str(row.get("record_ref") or row.get("record_id") or row.get("visit_id") or "").strip()
                for row in rows
            } - {""}
            if refs or "issue_records" in result:
                result["issue_records"] = len(refs) or count
            for key in _STATUS_COUNTS:
                if key in result:
                    result[key] = {"non_compliant": count} if count else {}
            if "seven_state_counts" in result:
                result["seven_state_counts"] = {"S02": count} if count else {}
    _project_rows(result, "history_issue_summaries", restricted)
    if isinstance(result.get("stream_state"), dict):
        stream = dict(result["stream_state"])
        if restricted:
            _strip_diagnostics(stream)
        for key in ("recent_results", "recent_items", "latest_results"):
            _project_rows(stream, key, restricted)
        result["stream_state"] = stream
    return result


def project_saved_result(payload: dict, *, restricted: bool, single_record: bool = False) -> dict:
    """任务、通知、单病历和历史入口共用同一份角色投影，不修改缓存及嵌套的保存对象。"""
    if not isinstance(payload, dict):
        return payload
    result = dict(payload)
    if restricted:
        _strip_diagnostics(result)
        if single_record:
            for key in _RECORD_DETAILS:
                result[key] = []
    _project_rows(result, "items", restricted)
    if isinstance(result.get("rule_results"), list):
        rules = []
        for raw in result["rule_results"]:
            if not isinstance(raw, dict):
                if not restricted:
                    rules.append(raw)
                continue
            rule = dict(raw)
            _project_rows(rule, "items", restricted)
            if restricted:
                if not rule.get("items"):
                    continue
                # 失败规则及分规则进度只在管理端展示。医生仍可读取任务级汇总。
                rule = {key: rule[key] for key in (
                    "id", "job_id", "rule_id", "rule_code", "rule_name", "items", "issue_records"
                ) if key in rule}
            rules.append(rule)
        result["rule_results"] = rules
    for key in ("children", "child_jobs"):
        children = payload.get(key)
        if isinstance(children, list):
            if key == "child_jobs" and children is payload.get("children"):
                result[key] = result["children"]
            else:
                result[key] = [project_saved_result(child, restricted=restricted) for child in children]
    if isinstance(result.get("summary"), dict):
        rows = result.get("items") if isinstance(payload.get("items"), list) and payload["items"] else None
        result["summary"] = _project_summary(result["summary"], restricted=restricted, rows=rows)
    return result


def project_workstation_summaries(payload: dict) -> dict:
    """受限病历池只保留提交进度和确定问题，不透出失败规则、部分失败统计及管理原因。"""
    if not isinstance(payload, dict):
        return payload

    def visible(summary: dict, *, is_aggregate: bool = False) -> dict:
        view = dict(summary)
        _strip_diagnostics(view)
        for key in ("failed_rule_ids", "failure_stage", "reason_code"):
            view.pop(key, None)
        if is_aggregate:
            partial_failed = int(view.get("partial_failed_records") or 0)
            if "partial_failed_records" in view:
                view["partial_failed_records"] = 0
            if "failed_records" in view:
                view["failed_records"] = 0
            if "technical_error_records" in view:
                view["technical_error_records"] = 0
            if partial_failed > 0 and isinstance(view.get("ready_records"), int):
                total = view.get("total_records")
                merged_ready = view["ready_records"] + partial_failed
                view["ready_records"] = min(total, merged_ready) if isinstance(total, int) and total >= 0 else merged_ready
        return view

    projected = dict(payload)
    if isinstance(payload.get("qc_summary"), dict):
        projected["qc_summary"] = visible(payload["qc_summary"], is_aggregate=True)
    if isinstance(payload.get("records"), list):
        projected["records"] = [
            {**row, "latest_qc_summary": visible(row["latest_qc_summary"])}
            if isinstance(row, dict) and isinstance(row.get("latest_qc_summary"), dict) else row
            for row in payload["records"]
        ]
    return projected

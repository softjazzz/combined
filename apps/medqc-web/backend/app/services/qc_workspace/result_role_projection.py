"""安全结果的角色投影。只筛选已保存的结论和证据，不参与执行、重试及临床判断。"""

from __future__ import annotations

from typing import Any

from ..luxian_0609.customer_renderer import project_saved_item_for_role


_DIAGNOSTICS = (
    "debug", "error", "error_message", "execution_error", "review_report",
    "automatic_failed_rule_retry", "failed_rule_retry_material_failure",
    "material_failure", "semantic_extraction_failures",
)
_RECORD_DETAILS = (
    "failed_rules", "failed_rule_ids", "missing_rule_ids",
    "conflicting_rule_ids", "unexpected_rule_ids",
)
_STATUS_COUNTS = ("status_counts", "status_breakdown", "display_status_counts")
_HIDDEN_COUNTS = (
    "uncertain_records", "data_quality_gap_count", "data_quality_gap_records",
    "not_applicable_records", "not_executed_records",
    "rejected_by_system_count", "technical_error_internal_count",
)
_ADMIN_GAP_FIELDS = (
    "data_gap_details", "missing_sources", "missing_fields", "required_document_types",
)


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


def _strip_admin_gap_fields(row: Any) -> Any:
    """医生端剥离管理侧缺口明细字段，不修改原始保存对象。"""
    if not isinstance(row, dict):
        return row
    return {key: value for key, value in row.items() if key not in _ADMIN_GAP_FIELDS}


def _project_rows(container: dict, key: str, restricted: bool) -> None:
    rows = container.get(key)
    if isinstance(rows, list):
        container[key] = [
            _strip_admin_gap_fields(project_saved_item_for_role(row, role="doctor"))
            if restricted
            else project_saved_item_for_role(row, role="admin")
            for row in rows if not restricted or _confirmed(row)
        ]


def _strip_diagnostics(container: dict) -> None:
    for key in (*_DIAGNOSTICS, *_ADMIN_GAP_FIELDS):
        container.pop(key, None)
    for key in (*_RECORD_DETAILS, "failed_records"):
        if key in container:
            container[key] = []
    for key in _HIDDEN_COUNTS:
        if key in container:
            container[key] = [] if isinstance(container[key], list) else 0
    for key in _STATUS_COUNTS:
        counts = container.get(key)
        if isinstance(counts, dict):
            count = counts.get("non_compliant")
            container[key] = {"non_compliant": count} if type(count) is int and count > 0 else {}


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
    """受限病历池只保留提交进度和确定问题，不透出失败规则及管理原因。"""
    if not isinstance(payload, dict):
        return payload

    def visible(summary: dict) -> dict:
        view = dict(summary)
        _strip_diagnostics(view)
        for key in ("failed_rule_ids", "failure_stage", "reason_code"):
            view.pop(key, None)
        return view

    projected = dict(payload)
    if "data_quality_gap_records" in projected:
        projected["data_quality_gap_records"] = (
            [] if isinstance(projected["data_quality_gap_records"], list) else 0
        )
    if isinstance(payload.get("qc_summary"), dict):
        projected["qc_summary"] = visible(payload["qc_summary"])
    if isinstance(payload.get("records"), list):
        projected["records"] = [
            {**row, "latest_qc_summary": visible(row["latest_qc_summary"])}
            if isinstance(row, dict) and isinstance(row.get("latest_qc_summary"), dict) else row
            for row in payload["records"]
        ]
    return projected

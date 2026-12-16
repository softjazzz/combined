"""仅供历史非 0609 任务使用的文件输出，正式结果始终走客户安全投影。"""
from __future__ import annotations

import csv
import html
import re
from datetime import datetime
from io import BytesIO, StringIO
from typing import Any, Dict, List, Mapping

from .export_service import (
    append_complete_workbook_row,
    map_item_status_label as _map_item_status_label,
    sanitize_spreadsheet_row as _sanitize_spreadsheet_row,
)
from .values import truncate_text, _safe_text, _safe_json_dumps, _to_float, _to_int


def _normalize_export_performance_profile(summary: Dict[str, Any], job: Dict[str, Any]) -> Dict[str, Any]:
    raw_profile = summary.get("performance_profile") if isinstance(summary.get("performance_profile"), dict) else {}
    tokens_total = _to_int(
        raw_profile.get("tokens_total"),
        _to_int(summary.get("total_tokens"), _to_int(job.get("total_tokens"))),
    )
    prompt_tokens = _to_int(raw_profile.get("prompt_tokens"))
    completion_tokens = _to_int(raw_profile.get("completion_tokens"))
    unattributed_tokens = _to_int(raw_profile.get("unattributed_tokens"))
    if unattributed_tokens <= 0 and tokens_total > 0:
        unattributed_tokens = max(0, tokens_total - prompt_tokens - completion_tokens)
    token_breakdown_complete = raw_profile.get("token_breakdown_complete")
    if token_breakdown_complete is None:
        token_breakdown_complete = unattributed_tokens == 0
    return {
        "tokens_total": tokens_total,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "unattributed_tokens": unattributed_tokens,
        "token_breakdown_complete": bool(token_breakdown_complete),
        "wall_clock_time_seconds": _to_float(raw_profile.get("wall_clock_time_seconds")),
        "total_processing_time_seconds": _to_float(
            raw_profile.get("total_processing_time_seconds"),
            _to_float(summary.get("total_processing_time"), _to_float(job.get("total_processing_time"))),
        ),
        "llm_call_count": _to_int(raw_profile.get("llm_call_count")),
        "actual_llm_pack_call_count": _to_int(raw_profile.get("actual_llm_pack_call_count")),
    }


def _format_export_integer(value: Any) -> str:
    return f"{_to_int(value):,}"


def _map_scene_label(scene: Any) -> str:
    mapping = {
        "running": "运行病历",
        "final": "终末病历",
        "all": "全病历",
    }
    key = _safe_text(scene).lower()
    return mapping.get(key, _safe_text(scene, "-"))


def _map_scope_label(scope: Any) -> str:
    return _map_scene_label(scope)


def _map_job_status_label(status: Any) -> str:
    mapping = {
        "queued": "排队中",
        "running": "执行中",
        "completed": "已完成",
        "failed": "执行失败",
        "canceled": "已取消",
    }
    key = _safe_text(status).lower()
    return mapping.get(key, _safe_text(status, "-"))


def _build_filter_text(filters: Dict[str, Any]) -> str:
    if not isinstance(filters, dict):
        return "未设置筛选条件"
    parts: List[str] = []
    department = _safe_text(filters.get("department"))
    doctor = _safe_text(filters.get("doctor"))
    keyword = _safe_text(filters.get("keyword"))
    start_date = _safe_text(filters.get("start_date"))
    end_date = _safe_text(filters.get("end_date"))
    date_field = _safe_text(filters.get("date_field"))

    if department:
        parts.append(f"科室：{department}")
    if doctor:
        parts.append(f"医生：{doctor}")
    if keyword:
        parts.append(f"关键字：{keyword}")
    if start_date or end_date:
        date_field_zh = {
            "visit": "入出院日期",
            "discharge": "出院日期",
        }.get(date_field, "入院日期")
        parts.append(f"{date_field_zh}：{start_date or '-'} ~ {end_date or '-'}")
    if not parts:
        return "未设置筛选条件"
    return "；".join(parts)


_HTML_EXPORT_SENSITIVE_TOKENS = {
    "prompt",
    "raw_response",
    "embedding",
    "medical_text",
    "record_content",
    "documents",
    "bundle",
    "llm_raw_output",
}

_HTML_EXPORT_INTERNAL_LABELS = (
    "LLM 语义规则",
    "LLM语义规则",
    "证据模板",
    "映射执行规则",
    "来源未标注",
    "raw_response",
    "prompt",
    "embedding",
    "medical_text",
    "record_content",
    "documents",
    "bundle",
    "llm_raw_output",
)


def _html_escape(value: Any) -> str:
    return html.escape(_safe_text(value), quote=True)


def _sanitize_export_text(value: Any, limit: int = 420) -> str:
    text_value = _safe_text(value)
    if not text_value:
        return ""
    # 旧证据字符串经常把内部模板、规则映射和可读证据拼在一起；导出时只保留客户可理解的证据段。
    for marker in ("执行证据：", "关键证据：", "证据："):
        if marker in text_value:
            text_value = text_value.split(marker, 1)[1]
            break
    text_value = text_value.replace("来源未标注 · evidence：", "")
    parts = re.split(r"[；;\n]+", text_value)
    kept: List[str] = []
    for part in parts:
        normalized = _safe_text(part)
        if not normalized:
            continue
        if any(label in normalized for label in _HTML_EXPORT_INTERNAL_LABELS):
            continue
        kept.append(normalized)
    if kept:
        text_value = "；".join(kept)
    for token in _HTML_EXPORT_SENSITIVE_TOKENS:
        text_value = re.sub(re.escape(token), "", text_value, flags=re.IGNORECASE)
    review_replacements = (
        ("待人工复核", "AI判断后建议确认"),
        ("待人工核对", "AI判断后建议确认"),
        ("建议人工复核", "建议结合原文确认"),
        ("建议人工核对", "建议结合原文确认"),
        ("需人工复核", "需结合原文确认"),
        ("需人工核对", "需结合原文确认"),
        ("需要人工复核", "需要结合原文确认"),
        ("需要人工核对", "需要结合原文确认"),
        ("人工复核", "结合原文确认"),
        ("人工核对", "结合原文确认"),
    )
    for source, target in review_replacements:
        text_value = text_value.replace(source, target)
    return truncate_text(text_value, limit=limit)


def _extract_export_customer_evidence_text(value: Any) -> str:
    raw = _safe_text(value)
    if not raw:
        return ""
    for marker in ("执行证据：", "关键证据：", "证据："):
        if marker in raw:
            raw = raw.split(marker, 1)[1]
            break
    return _sanitize_export_text(raw, limit=720)


def _normalize_export_evidence_label(value: str) -> str:
    label = _safe_text(value)
    label_map = {
        "authored_at": "记录时间",
        "record_time": "记录时间",
        "submit_time": "提交时间",
        "submitted_at": "提交时间",
        "admission_time": "入院时间",
        "discharge_time": "出院时间",
        "deadline": "截止时间",
        "elapsed": "间隔",
        "delta": "差值",
    }
    return label_map.get(label, label)


def _parse_export_evidence_parts(value: Any, *, limit: int = 8) -> List[Dict[str, str]]:
    text_value = _extract_export_customer_evidence_text(value)
    if not text_value:
        return []
    parts: List[Dict[str, str]] = []
    for raw_part in re.split(r"[；;\n]+", text_value):
        raw_part = _safe_text(raw_part)
        if len(raw_part) < 4 or "：" not in raw_part:
            continue
        segments = [segment.strip() for segment in raw_part.split("：") if segment.strip()]
        if len(segments) < 2:
            continue
        first = _normalize_export_evidence_label(segments[0])
        second_is_field = len(segments) >= 3 and re.match(r"^[a-z_]+$", segments[1] or "", flags=re.IGNORECASE)
        label = f"{first} · {_normalize_export_evidence_label(segments[1])}" if second_is_field else first
        value_text = "：".join(segments[2:] if second_is_field else segments[1:]).strip()
        if not label or not value_text:
            continue
        if any(internal in label for internal in _HTML_EXPORT_INTERNAL_LABELS):
            continue
        parts.append({"label": label, "value": truncate_text(value_text, 180)})
        if len(parts) >= limit:
            break
    return parts


def _export_item_status_key(item: Dict[str, Any]) -> str:
    status_key = _safe_text((item or {}).get("status")).lower()
    is_compliant = (item or {}).get("is_compliant")
    if status_key:
        if status_key == "failed":
            return "technical_error"
        return status_key
    if is_compliant is True:
        return "compliant"
    if is_compliant is False:
        return "non_compliant"
    return "uncertain"


def _status_tone_class(status_key: str) -> str:
    if status_key == "non_compliant":
        return "danger"
    if status_key in {
        "ai_suggested_non_compliant",
        "data_gap",
        "uncertain",
        "technical_error",
        "not_executed",
    }:
        return "warning"
    if status_key in {"compliant", "ai_suggested_compliant"}:
        return "success"
    if status_key == "not_applicable":
        return "neutral"
    return "muted"


def _extract_structured_evidence(item: Dict[str, Any]) -> List[Dict[str, str]]:
    evidence_candidates: List[Any] = []
    for key in ("evidence_items", "evidence_chain", "evidence_chains", "evidences", "evidence_details"):
        raw = item.get(key)
        if isinstance(raw, list):
            evidence_candidates.extend(raw)
    rows: List[Dict[str, str]] = []
    for raw in evidence_candidates:
        if not isinstance(raw, dict):
            continue
        quote = _sanitize_export_text(raw.get("quote") or raw.get("text") or raw.get("snippet") or raw.get("value"), 220)
        source = _safe_text(
            raw.get("source_document")
            or raw.get("source_table")
            or raw.get("document_type")
            or raw.get("source")
            or raw.get("source_field")
        )
        field = _safe_text(raw.get("source_field") or raw.get("field"))
        threshold = _safe_text(raw.get("threshold"))
        actual = _safe_text(raw.get("actual_value") or raw.get("actual"))
        delta = _safe_text(raw.get("delta") or raw.get("difference"))
        if not any([quote, source, field, threshold, actual, delta]):
            continue
        rows.append(
            {
                "source": source,
                "field": field,
                "quote": quote,
                "threshold": threshold,
                "actual": actual,
                "delta": delta,
            }
        )
    return rows[:4]


def _format_rule_code_list(values: Any, limit: int = 8) -> str:
    if not isinstance(values, list):
        return "-"
    cleaned = [_safe_text(item) for item in values if _safe_text(item)]
    if not cleaned:
        return "-"
    preview = "、".join(cleaned[:limit])
    if len(cleaned) > limit:
        preview += f" +{len(cleaned) - limit}"
    return preview


def _legacy_rule_names(summary: Mapping[str, Any]) -> Dict[str, str]:
    rule_name_map: Dict[str, str] = {}
    for rr in summary.get("rule_results") or []:
        if not isinstance(rr, dict):
            continue
        rule_code = _safe_text(rr.get("rule_code"))
        rule_name = _safe_text(rr.get("rule_name"))
        if rule_code and rule_name:
            rule_name_map[rule_code] = rule_name
    return rule_name_map


_ISSUE_COLUMNS = [
    "病历号", "患者姓名", "科室", "质控点编码", "质控点名称", "文书域", "规则族",
    "判定结果", "问题结论", "整改建议", "证据摘要", "置信度", "是否精审",
]
_FAILURE_COLUMNS = ["病历号", "患者姓名", "科室", "失败原因"]


def _details(job, summary):
    names = _legacy_rule_names(summary)
    for raw in job.get("items") or []:
        item = raw or {}
        issue = (_safe_text(item.get("status")).lower() in {"non_compliant", "ai_suggested_non_compliant", "uncertain"}
                 or item.get("is_compliant") is False)
        yield issue, item.get("is_compliant") is True, [
            item.get("record_id") or "",
            item.get("patient_name") or "",
            item.get("department") or "",
            item.get("rule_code") or "",
            item.get("rule_name") or names.get(_safe_text(item.get("rule_code")), ""),
            item.get("document_type") or "",
            item.get("rule_family") or "",
            _map_item_status_label(item.get("status"), item.get("is_compliant")),
            item.get("findings") or "",
            item.get("suggestion") or "",
            item.get("evidence") or "",
            _to_float(item.get("confidence"), 0.0),
            "是" if item.get("refined") is True else "否",
        ]


def _failures(job):
    for item in job.get("failed_records") or []:
        yield _sanitize_spreadsheet_row([item.get(k) or "" for k in ("record_id", "patient_name", "department", "error")])


def _summary(job, summary, *, workbook):
    rows = [
        ("任务编号", _safe_text(job.get("id"), "-")),
        ("任务名称", _safe_text(job.get("rule_name"), "终末病历批量质控任务")),
        ("规则集", _safe_text(summary.get("rule_set_name") or (job.get("filters") or {}).get("rule_set_name"), "手工选择规则")),
        ("执行策略", _safe_text(summary.get("quality_profile") or (job.get("filters") or {}).get("quality_profile"), "-")),
        ("分桶策略", _safe_text(summary.get("bucket_strategy") or (job.get("filters") or {}).get("bucket_strategy"), "-")),
        ("精审规则数", _to_int(summary.get("refined_rule_count"))),
        ("适用场景", _map_scene_label(job.get("scene"))),
        ("覆盖范围", _map_scope_label(job.get("scope"))),
        ("当前状态", _map_job_status_label(job.get("status"))),
    ]
    if workbook:
        rows.extend([
            ("发起时间", str(job.get("created_at") or "-")),
            ("开始执行时间", str(job.get("started_at") or "-")),
            ("完成时间", str(job.get("finished_at") or "-")),
            ("筛选范围说明", _build_filter_text(job.get("filters") or {})),
        ])
    rows.append(("纳入病历数", _to_int(summary.get("total_records"), _to_int(job.get("total_records")))))
    if workbook:
        rows.extend([
            ("完成病历数", _to_int(summary.get("success_count"), _to_int(job.get("success_count")))),
            ("执行失败病历数", _to_int(summary.get("failed_record_count"), _to_int(job.get("failed_count")))),
        ])
    # 历史 CSV 的 AI 计数不回退至状态分布。
    status_breakdown = (summary.get("status_breakdown") or {}) if workbook else {}
    rows.extend([
        ("发现问题病历数", _to_int(summary.get("issue_records"), _to_int(job.get("issue_records")))),
        ("AI判断病历数", _to_int(summary.get("uncertain_records"), _to_int(status_breakdown.get("uncertain")))),
        ("合规病历数", _to_int(summary.get("compliant_records"), _to_int(job.get("compliant_records")))),
        ("执行规则数", _to_int(summary.get("rule_count"), 1)),
    ])
    return map(_sanitize_spreadsheet_row, rows)


def workbook(job: Dict[str, Any]) -> BytesIO:
    from openpyxl import Workbook

    output = BytesIO()
    book = Workbook()
    summary = job.get("summary") or {}
    ws_summary = book.active
    ws_summary.title = "管理摘要"
    ws_summary.append(["报告项", "内容"])
    for row in _summary(job, summary, workbook=True):
        ws_summary.append(row)
    ws_summary.column_dimensions["A"].width = 24
    ws_summary.column_dimensions["B"].width = 80
    issues = book.create_sheet("问题明细")
    issues.append(_ISSUE_COLUMNS)
    # 两个工作表共享长文本分片页。先写完问题明细，保持原有页序和行号引用。
    details = []
    for issue, compliant, row in _details(job, summary):
        if issue:
            append_complete_workbook_row(issues, row)
        row.insert(8, "是" if compliant else "否")
        details.append(row)
    ws_all = book.create_sheet("全部明细")
    ws_all.append([*_ISSUE_COLUMNS[:8], "是否合规", *_ISSUE_COLUMNS[8:]])
    for row in details:
        append_complete_workbook_row(ws_all, row)
    failed = book.create_sheet("失败明细")
    failed.append(_FAILURE_COLUMNS)
    for row in _failures(job):
        failed.append(row)
    for sheet in (issues, ws_all, failed):
        sheet.freeze_panes = "A2"
    for sheet, widths in ((issues, [16, 14, 14, 12, 32, 16, 20, 10, 42, 38, 38, 10, 10]), (failed, [16, 14, 14, 64])):
        for col, width in zip("ABCDEFGHIJKLM", widths):
            sheet.column_dimensions[col].width = width

    # 5) 技术信息（默认不看，给研发定位问题）
    ws_tech = book.create_sheet("技术信息")
    ws_tech.append(["技术字段", "值"])
    performance_profile = _normalize_export_performance_profile(summary, job)
    tech_rows = [
        ("任务ID", _safe_text(job.get("id"), "-")),
        ("规则编码", _safe_text(job.get("rule_code"), "-")),
        ("规则集(raw)", _safe_text(summary.get("rule_set_key") or (job.get("filters") or {}).get("rule_set_key"), "-")),
        ("精审摘要(raw)", _safe_json_dumps(summary.get("refine_summary") or {})),
        ("场景(raw)", _safe_text(job.get("scene"), "-")),
        ("范围(raw)", _safe_text(job.get("scope"), "-")),
        ("状态(raw)", _safe_text(job.get("status"), "-")),
        ("总 token", performance_profile["tokens_total"]),
        ("输入 token", performance_profile["prompt_tokens"]),
        ("输出 token", performance_profile["completion_tokens"]),
        ("未归因 token", performance_profile["unattributed_tokens"]),
        ("token 拆分完整", "是" if performance_profile["token_breakdown_complete"] else "否"),
        ("总耗时(秒)", round(_to_float(summary.get("total_processing_time"), _to_float(job.get("total_processing_time"))), 4)),
        ("筛选条件(raw)", _safe_json_dumps(job.get("filters") or {})),
        ("summary(raw)", _safe_json_dumps(summary)),
    ]
    for label, value in tech_rows:
        ws_tech.append(_sanitize_spreadsheet_row([label, value]))
    ws_tech.column_dimensions["A"].width = 24
    ws_tech.column_dimensions["B"].width = 96

    book.save(output)
    output.seek(0)
    return output



def csv_report(job: Dict[str, Any]) -> StringIO:
    output = StringIO()
    writer = csv.writer(output)
    summary = job.get("summary") or {}
    writer.writerow(["管理摘要"])
    writer.writerows(_summary(job, summary, workbook=False))
    writer.writerow([])
    writer.writerow(["问题明细"])
    writer.writerow(_ISSUE_COLUMNS)
    writer.writerows(_sanitize_spreadsheet_row(row) for issue, _, row in _details(job, summary) if issue)
    writer.writerow([])
    writer.writerow(["失败明细"])
    writer.writerow(_FAILURE_COLUMNS)
    writer.writerows(_failures(job))
    output.seek(0)
    return output


def html_report(job: Dict[str, Any]) -> str:
    summary = job.get("summary") if isinstance(job.get("summary"), dict) else {}
    filters = job.get("filters") if isinstance(job.get("filters"), dict) else {}
    child_jobs = job.get("child_jobs") or job.get("children") or []
    export_jobs = [child for child in child_jobs if isinstance(child, dict)] or [job]

    all_items: List[Dict[str, Any]] = []
    failed_records: List[Dict[str, Any]] = []
    for source_job in export_jobs:
        for item in source_job.get("items") or []:
            if isinstance(item, dict):
                all_items.append(item)
        for item in source_job.get("failed_records") or []:
            if isinstance(item, dict):
                failed_records.append(item)

    status_counts: Dict[str, int] = {}
    for source in (
        summary.get("display_status_counts"),
        summary.get("status_breakdown"),
    ):
        if isinstance(source, dict):
            for key, value in source.items():
                status_counts[_safe_text(key).lower()] = status_counts.get(_safe_text(key).lower(), 0) + _to_int(value)
    if not status_counts:
        for item in all_items:
            key = _export_item_status_key(item)
            status_counts[key] = status_counts.get(key, 0) + 1

    record_groups: Dict[str, Dict[str, Any]] = {}
    for item in all_items:
        record_id = _safe_text(item.get("record_id") or item.get("visit_id") or item.get("mr_no") or "未返回病历号")
        group = record_groups.setdefault(
            record_id,
            {
                "record_id": record_id,
                "patient_name": _safe_text(item.get("patient_name"), "-"),
                "department": _safe_text(item.get("department"), "-"),
                "items": [],
                "status_counts": {},
            },
        )
        if group.get("patient_name") in {"", "-"} and _safe_text(item.get("patient_name")):
            group["patient_name"] = _safe_text(item.get("patient_name"))
        if group.get("department") in {"", "-"} and _safe_text(item.get("department")):
            group["department"] = _safe_text(item.get("department"))
        group["items"].append(item)
        status_key = _export_item_status_key(item)
        group["status_counts"][status_key] = group["status_counts"].get(status_key, 0) + 1

    status_order = [
        "non_compliant",
        "ai_suggested_non_compliant",
        "data_gap",
        "uncertain",
        "not_executed",
        "technical_error",
        "not_applicable",
        "ai_suggested_compliant",
        "compliant",
    ]
    status_cards = []
    for key in status_order:
        value = _to_int(status_counts.get(key))
        status_cards.append(
            f'<div class="metric metric-{_status_tone_class(key)}"><span>{_html_escape(_map_item_status_label(key, None))}</span><strong>{value}</strong></div>'
        )

    selected_rule_ids = (
        filters.get("selected_rule_ids")
        or filters.get("scoped_customer_rule_ids")
        or summary.get("selected_rule_ids")
        or summary.get("scoped_customer_rule_ids")
        or []
    )
    customer_rule_count = _to_int(
        job.get("customer_rule_count"),
        _to_int(summary.get("customer_rule_count"), _to_int(summary.get("rule_count"), _to_int(job.get("rule_count")))),
    )
    execution_rule_count = _to_int(
        job.get("execution_rule_count"),
        _to_int(summary.get("execution_rule_count"), _to_int(summary.get("rule_count"), _to_int(job.get("rule_count")))),
    )
    total_records = _to_int(summary.get("total_records"), _to_int(job.get("total_records"), len(record_groups)))
    rule_set_name = _safe_text(
        summary.get("rule_set_name") or filters.get("rule_set_name") or job.get("rule_set_name") or job.get("rule_name"),
        "质控任务",
    )
    generated_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    performance_profile = _normalize_export_performance_profile(summary, job)
    performance_block = (
        '<div class="performance-metrics">'
        f'<div class="performance-metric"><span>总 Token</span><strong>{_format_export_integer(performance_profile["tokens_total"])}</strong></div>'
        f'<div class="performance-metric"><span>输入 Token</span><strong>{_format_export_integer(performance_profile["prompt_tokens"])}</strong></div>'
        f'<div class="performance-metric"><span>输出 Token</span><strong>{_format_export_integer(performance_profile["completion_tokens"])}</strong></div>'
        f'<div class="performance-metric performance-metric-warn"><span>未归因 Token</span><strong>{_format_export_integer(performance_profile["unattributed_tokens"])}</strong></div>'
        f'<div class="performance-metric"><span>Token 拆分</span><strong>{"完整" if performance_profile["token_breakdown_complete"] else "有未归因"}</strong></div>'
        "</div>"
        '<p class="performance-note">未归因 Token 表示模型服务返回了总量，但未能拆分到输入或输出的部分；用于性能剖析和成本排查。</p>'
    )

    toc_rows = []
    record_sections = []
    for index, group in enumerate(record_groups.values(), start=1):
        anchor = f"record-{index}"
        issue_count = sum(
            _to_int(group["status_counts"].get(key))
            for key in (
                "non_compliant",
                "ai_suggested_non_compliant",
                "data_gap",
                "uncertain",
                "not_executed",
                "technical_error",
            )
        )
        toc_rows.append(
            "<tr>"
            f'<td><a href="#{anchor}">{_html_escape(group.get("record_id"))}</a></td>'
            f"<td>{_html_escape(group.get('patient_name'))}</td>"
            f"<td>{_html_escape(group.get('department'))}</td>"
            f"<td>{len(group.get('items') or [])}</td>"
            f"<td>{issue_count}</td>"
            "</tr>"
        )

        item_cards = []
        sorted_items = sorted(
            group.get("items") or [],
            key=lambda item: (
                0
                if _export_item_status_key(item)
                in {
                    "non_compliant",
                    "ai_suggested_non_compliant",
                    "data_gap",
                    "uncertain",
                    "technical_error",
                    "not_executed",
                }
                else 1,
                _safe_text(item.get("rule_code")),
            ),
        )
        for item in sorted_items:
            status_key = _export_item_status_key(item)
            status_label = _map_item_status_label(status_key, item.get("is_compliant"))
            conclusion = _sanitize_export_text(item.get("findings") or item.get("conclusion") or item.get("summary"), 520)
            suggestion = _sanitize_export_text(item.get("suggestion") or item.get("recommendation"), 360)
            evidence_part_rows = []
            for part in _parse_export_evidence_parts(item.get("evidence")):
                evidence_part_rows.append(
                    '<div class="evidence-fact">'
                    f"<span>{_html_escape(part.get('label') or '-')}</span>"
                    f"<strong>{_html_escape(part.get('value') or '-')}</strong>"
                    "</div>"
                )
            evidence_rows = []
            for evidence in _extract_structured_evidence(item):
                evidence_rows.append(
                    "<div class=\"evidence-row\">"
                    f"<div><span>来源</span><strong>{_html_escape(evidence.get('source') or '-')}</strong></div>"
                    f"<div><span>字段</span><strong>{_html_escape(evidence.get('field') or '-')}</strong></div>"
                    f"<div class=\"evidence-quote\"><span>片段</span><strong>{_html_escape(evidence.get('quote') or '-')}</strong></div>"
                    f"<div><span>阈值</span><strong>{_html_escape(evidence.get('threshold') or '-')}</strong></div>"
                    f"<div><span>实际</span><strong>{_html_escape(evidence.get('actual') or '-')}</strong></div>"
                    f"<div><span>差值</span><strong>{_html_escape(evidence.get('delta') or '-')}</strong></div>"
                    "</div>"
                )
            if not evidence_rows and not evidence_part_rows:
                legacy_evidence = _sanitize_export_text(
                    item.get("evidence")
                    or item.get("evidence_text")
                    or item.get("evidence_summary")
                    or item.get("quote"),
                    520,
                )
                if legacy_evidence:
                    evidence_rows.append(f'<p class="legacy-evidence">{_html_escape(legacy_evidence)}</p>')
                else:
                    evidence_rows.append('<p class="legacy-evidence muted">未返回可导出的证据摘要。</p>')
            missing_sources = item.get("missing_sources") or item.get("missing_fields") or item.get("data_gap")
            missing_text = ""
            if isinstance(missing_sources, list):
                missing_text = "、".join(_safe_text(value) for value in missing_sources if _safe_text(value))
            elif missing_sources:
                missing_text = _safe_text(missing_sources)
            missing_block = (
                f'<div class="missing-block">缺失字段/来源：{_html_escape(truncate_text(missing_text, 220))}</div>'
                if missing_text
                else ""
            )
            item_cards.append(
                f'<article class="issue-card issue-{_status_tone_class(status_key)}">'
                '<div class="issue-head">'
                f"<h4>{_html_escape(item.get('rule_code'))} · {_html_escape(item.get('rule_name'))}</h4>"
                f'<span class="status-pill status-{_status_tone_class(status_key)}">{_html_escape(status_label)}</span>'
                "</div>"
                '<div class="issue-meta">'
                f"<span>{_html_escape(item.get('document_type') or '文书未标注')}</span>"
                f"<span>{_html_escape(item.get('defect_level') or '缺陷等级未标注')}</span>"
                f"<span>复核状态：{_html_escape(item.get('review_status') or '未处理')}</span>"
                "</div>"
                '<div class="issue-grid">'
                f'<section><label>质控结论</label><p>{_html_escape(conclusion or "-")}</p></section>'
                f'<section><label>关键证据</label>{"".join(evidence_part_rows)}{"".join(evidence_rows)}{missing_block}</section>'
                f'<section><label>处理建议</label><p>{_html_escape(suggestion or "请结合病历原文确认。")}</p></section>'
                "</div>"
                "</article>"
            )

        record_sections.append(
            f'<section id="{anchor}" class="record-section">'
            '<div class="record-head">'
            "<div>"
            f"<h3>{_html_escape(group.get('record_id'))} · {_html_escape(group.get('patient_name'))}</h3>"
            f"<p>{_html_escape(group.get('department'))} · {len(group.get('items') or [])} 条质控结果</p>"
            "</div>"
            f'<span class="record-issue-count">需关注 {issue_count}</span>'
            "</div>"
            f"{''.join(item_cards)}"
            "</section>"
        )

    if not record_sections:
        record_sections.append('<section class="empty-state">当前任务暂无可导出的质控明细。</section>')

    review_block = ""
    review_report = summary.get("review_report") if isinstance(summary.get("review_report"), dict) else {}
    if review_report:
        review_summary = review_report.get("summary") if isinstance(review_report.get("summary"), dict) else {}
        review_findings = review_report.get("findings") if isinstance(review_report.get("findings"), list) else []
        review_rows = []
        for finding in review_findings[:12]:
            if not isinstance(finding, dict):
                continue
            review_rows.append(
                "<tr>"
                f"<td>{_html_escape(finding.get('severity') or '-')}</td>"
                f"<td>{_html_escape(finding.get('record_id') or '-')}</td>"
                f"<td>{_html_escape(finding.get('rule_id') or '-')}</td>"
                f"<td>{_html_escape(_sanitize_export_text(finding.get('customer_message') or finding.get('reason'), 220))}</td>"
                f"<td>{_html_escape(_map_item_status_label(finding.get('suggested_status'), None))}</td>"
                "</tr>"
            )
        review_table_html = (
            '<table class="review-table"><thead><tr><th>级别</th><th>病历</th><th>质控点</th><th>复核建议</th><th>建议口径</th></tr></thead>'
            f"<tbody>{''.join(review_rows)}</tbody></table>"
            if review_rows
            else '<p class="muted">已完成复核，暂无高风险复核建议。</p>'
        )
        review_block = (
            '<section class="panel review-section"><h2>结果复核建议</h2>'
            '<div class="review-summary">'
            f"<span>建议总数 <strong>{_to_int(review_summary.get('total_findings'))}</strong></span>"
            f"<span>P0 <strong>{_to_int(review_summary.get('p0'))}</strong></span>"
            f"<span>P1 <strong>{_to_int(review_summary.get('p1'))}</strong></span>"
            f"<span>P2 <strong>{_to_int(review_summary.get('p2'))}</strong></span>"
            "</div>"
            f"{review_table_html}</section>"
        )

    failed_block = ""
    if failed_records:
        failed_rows = []
        for item in failed_records:
            failed_rows.append(
                "<tr>"
                f"<td>{_html_escape(item.get('record_id') or item.get('visit_id'))}</td>"
                f"<td>{_html_escape(item.get('patient_name'))}</td>"
                f"<td>{_html_escape(item.get('department'))}</td>"
                f"<td>{_html_escape(_sanitize_export_text(item.get('error'), 240))}</td>"
                "</tr>"
            )
        failed_block = (
            '<section class="failed-section"><h2>执行失败病历</h2>'
            '<table><thead><tr><th>病历号</th><th>患者</th><th>科室</th><th>失败原因</th></tr></thead>'
            f"<tbody>{''.join(failed_rows)}</tbody></table></section>"
        )

    html_text = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{_html_escape(rule_set_name)} - 质控明细</title>
  <style>
    body {{ margin: 0; background: #f5f5f7; color: #1d1d1f; font-family: "Source Han Sans SC", "Microsoft YaHei UI", "Microsoft YaHei", system-ui, sans-serif; }}
    .page {{ max-width: 1180px; margin: 0 auto; padding: 28px; }}
    .hero, .panel, .record-section, .failed-section {{ border: 1px solid rgba(0,0,0,.08); border-radius: 18px; background: rgba(255,255,255,.94); box-shadow: 0 10px 30px rgba(15,23,42,.06); }}
    .hero {{ padding: 24px; }}
    .eyebrow {{ margin: 0 0 8px; color: rgba(29,29,31,.58); font-size: 13px; }}
    h1 {{ margin: 0; font-size: 26px; line-height: 34px; }}
    h2 {{ margin: 0 0 14px; font-size: 18px; }}
    h3 {{ margin: 0; font-size: 17px; }}
    h4 {{ margin: 0; font-size: 15px; line-height: 22px; }}
    .hero-meta, .issue-meta {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; color: rgba(29,29,31,.62); font-size: 13px; }}
    .hero-meta span, .issue-meta span {{ border-radius: 999px; background: #f3f6fb; padding: 5px 10px; }}
    .metrics {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 10px; margin-top: 18px; }}
    .metric {{ border-radius: 14px; border: 1px solid rgba(0,0,0,.08); padding: 12px; background: #fff; }}
    .metric span {{ display: block; color: rgba(29,29,31,.56); font-size: 12px; }}
    .metric strong {{ display: block; margin-top: 6px; font-size: 22px; }}
    .metric-danger strong {{ color: #dc2626; }} .metric-warning strong {{ color: #b45309; }} .metric-success strong {{ color: #0066cc; }}
    .performance-metrics {{ display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin-top: 14px; }}
    .performance-metric {{ border-radius: 14px; border: 1px solid #dbe5f3; background: #f8fafc; padding: 10px 12px; }}
    .performance-metric span {{ display: block; color: rgba(29,29,31,.56); font-size: 12px; }}
    .performance-metric strong {{ display: block; margin-top: 5px; font-size: 18px; }}
    .performance-metric-warn strong {{ color: #b45309; }}
    .performance-note {{ margin: 8px 0 0; color: rgba(29,29,31,.56); font-size: 12px; line-height: 20px; }}
    .panel, .failed-section {{ margin-top: 18px; padding: 18px; }}
    .review-section {{ border-color: #bfdbfe; background: #f8fbff; }}
    .review-summary {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }}
    .review-summary span {{ border-radius: 999px; background: #eff6ff; color: #1d4ed8; padding: 6px 10px; font-size: 13px; }}
    .review-summary strong {{ margin-left: 4px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ border-bottom: 1px solid rgba(0,0,0,.08); padding: 10px 8px; text-align: left; vertical-align: top; }}
    th {{ color: rgba(29,29,31,.58); font-weight: 700; }}
    a {{ color: #0066cc; text-decoration: none; }}
    .record-section {{ margin-top: 18px; padding: 18px; scroll-margin-top: 18px; }}
    .record-head {{ display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; margin-bottom: 14px; }}
    .record-head p {{ margin: 6px 0 0; color: rgba(29,29,31,.58); }}
    .record-issue-count {{ border-radius: 999px; background: #fff7ed; color: #b45309; padding: 6px 10px; font-size: 13px; font-weight: 700; }}
    .issue-card {{ border: 1px solid rgba(0,0,0,.08); border-left-width: 5px; border-radius: 14px; background: #fff; padding: 14px; margin-top: 12px; }}
    .issue-danger {{ border-left-color: #ef4444; }} .issue-warning {{ border-left-color: #f59e0b; }} .issue-success {{ border-left-color: #0066cc; }} .issue-neutral, .issue-muted {{ border-left-color: #94a3b8; }}
    .issue-head {{ display: flex; justify-content: space-between; gap: 12px; align-items: flex-start; }}
    .status-pill {{ flex: 0 0 auto; border-radius: 999px; padding: 4px 9px; font-size: 12px; font-weight: 700; }}
    .status-danger {{ background: #fef2f2; color: #dc2626; }} .status-warning {{ background: #fff7ed; color: #b45309; }} .status-success {{ background: #eaf2ff; color: #0066cc; }} .status-neutral, .status-muted {{ background: #f1f5f9; color: #475569; }}
    .issue-grid {{ display: grid; grid-template-columns: 1fr 1.25fr 1fr; gap: 12px; margin-top: 12px; }}
    section label {{ display: block; margin-bottom: 6px; color: rgba(29,29,31,.58); font-size: 12px; font-weight: 700; }}
    section p {{ margin: 0; font-size: 13px; line-height: 21px; }}
    .evidence-fact {{ display: grid; grid-template-columns: 96px minmax(0, 1fr); gap: 10px; align-items: center; border: 1px solid #d7e7ff; border-radius: 10px; background: #f3f8ff; padding: 8px 10px; font-size: 12px; }}
    .evidence-fact + .evidence-fact, .evidence-fact + .evidence-row, .evidence-fact + .legacy-evidence {{ margin-top: 8px; }}
    .evidence-fact span {{ color: #375f8f; font-weight: 600; }}
    .evidence-fact strong {{ color: #111827; font-weight: 700; line-height: 18px; }}
    .evidence-row {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; border-radius: 12px; background: #f8fafc; padding: 10px; font-size: 12px; }}
    .evidence-row + .evidence-row {{ margin-top: 8px; }}
    .evidence-row span {{ display: block; color: rgba(29,29,31,.52); }}
    .evidence-row strong {{ display: block; margin-top: 3px; font-weight: 600; line-height: 18px; }}
    .evidence-quote {{ grid-column: span 3; }}
    .legacy-evidence {{ border-radius: 12px; background: #f8fafc; padding: 10px; }}
    .missing-block {{ margin-top: 8px; border-radius: 10px; background: #fff7ed; color: #9a3412; padding: 8px 10px; font-size: 12px; }}
    .notice {{ margin-top: 18px; color: rgba(29,29,31,.58); font-size: 12px; line-height: 20px; }}
    .empty-state {{ margin-top: 18px; border-radius: 16px; background: #fff; padding: 28px; color: rgba(29,29,31,.58); text-align: center; }}
    @media print {{ .page {{ padding: 0; }} .hero, .panel, .record-section, .failed-section {{ box-shadow: none; }} }}
  </style>
</head>
<body>
  <main class="page">
    <section class="hero">
      <p class="eyebrow">质控明细导出 · 生成时间 {generated_at}</p>
      <h1>{_html_escape(rule_set_name)}</h1>
      <div class="hero-meta">
        <span>任务ID：{_html_escape(job.get("id"))}</span>
        <span>状态：{_html_escape(_map_job_status_label(job.get("status")))}</span>
        <span>病历数：{total_records}</span>
        <span>客户质控点数：{customer_rule_count}</span>
        <span>底层执行规则数：{execution_rule_count}</span>
        <span>选择质控点：{_html_escape(_format_rule_code_list(selected_rule_ids))}</span>
      </div>
      <div class="metrics">{"".join(status_cards)}</div>
      {performance_block}
      <p class="notice">本文件仅用于质控明细查看和质控确认，不作为病历归档、医保结算、绩效扣分或正式质控结论依据。文件不包含完整病历全文、模型原始输出或向量数据。</p>
    </section>

    <section class="panel">
      <h2>病历目录</h2>
      <table>
        <thead><tr><th>病历号</th><th>患者</th><th>科室</th><th>结果数</th><th>需关注</th></tr></thead>
        <tbody>{"".join(toc_rows) or '<tr><td colspan="5">暂无病历结果</td></tr>'}</tbody>
      </table>
    </section>

    {review_block}
    {"".join(record_sections)}
    {failed_block}
  </main>
</body>
</html>
"""
    return "\ufeff" + html_text

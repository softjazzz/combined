from __future__ import annotations

import html
from collections import Counter, defaultdict
from datetime import datetime
from io import BytesIO
from typing import Any, Mapping, Sequence

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from .qc_workspace.export_service import append_complete_workbook_row


_STATUS_LABELS = {
    "non_compliant": "不合规",
    "ai_suggested_non_compliant": "需人工复核",
    "data_gap": "数据不足",
    "uncertain": "需人工复核",
    "evaluation_unknown": "需人工复核",
    "technical_error": "技术异常",
    "not_executed": "未执行",
    "not_applicable": "不适用",
    "compliant": "合规",
    "ai_suggested_compliant": "需人工复核",
}
_ATTENTION_STATUSES = {
    "non_compliant",
    "ai_suggested_non_compliant",
    "data_gap",
    "uncertain",
    "evaluation_unknown",
    "technical_error",
    "not_executed",
}
_EVIDENCE_SOURCE_LABELS = {
    "admission_record": "入院记录",
    "anesthesia_record": "麻醉记录单",
    "consultation_record": "会诊记录",
    "daily_course_record": "日常病程记录",
    "discharge_record": "出院记录",
    "exam_item_report": "检查报告",
    "first_course_record": "首次病程记录",
    "inpat_drug_order": "药品医嘱",
    "inpat_nondrug_order": "非药品医嘱",
    "labtest_item_report": "检验报告",
    "mr_surgery": "手术记录",
    "postsurg_firstcourse_record": "术后首次病程记录",
    "rescue_record": "抢救记录",
    "senior_course_record": "上级医师查房记录",
}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _excel_text(value: Any) -> str:
    text = _text(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


def _status_label(value: Any) -> str:
    status = _text(value).lower()
    return _STATUS_LABELS.get(status, "待判断")


def _escape(value: Any) -> str:
    return html.escape(_text(value), quote=True)


def customer_evidence_summary(
    evidence_items: Sequence[Any], *, facts: Mapping[str, Any] | None = None,
) -> str:
    """将 Canonical 授权证据转换为客户可核查摘要，绝不展示内部引用键。"""

    from .luxian_0609.ct_order_course_consistency import validate_ct_display_facts

    ct_facts = validate_ct_display_facts(facts)
    values: list[str] = []
    seen: set[str] = set()
    reference_labels: dict[int, str] = {}
    for index, evidence in enumerate(evidence_items, 1):
        if not isinstance(evidence, Mapping):
            continue
        if ct_facts is not None:
            for position in evidence.get("decision_reference_positions", ()):
                reference_labels[position] = f"证据{index}"
        source_type = _text(evidence.get("source_type")).lower()
        label = _text(evidence.get("source_label")) or _EVIDENCE_SOURCE_LABELS.get(
            source_type,
            "来源文书",
        )
        record_time = _text(evidence.get("record_time"))
        excerpt = " ".join(_text(evidence.get("evidence_excerpt")).split())
        if len(excerpt) > 300:
            excerpt = excerpt[:300].rstrip() + "…"
        excerpt_kind = _text(evidence.get("excerpt_kind"))
        if excerpt_kind not in {"字段级依据", "文书级依据"}:
            excerpt_kind = ""
        context = "、".join(part for part in (record_time, excerpt_kind) if part)
        prefix = f"{label}（{context}）" if context else label
        value = f"{prefix}：{excerpt}" if excerpt else prefix
        if ct_facts is not None:
            value = f"证据{index}：{value}"
        if value and value not in seen:
            seen.add(value)
            values.append(value)
    if ct_facts is not None:
        for order in ct_facts["order_results"]:
            order_sources = "、".join(reference_labels.get(position, "定位缺失") for position in order["order_reference_positions"])
            locations = "、".join(
                f"{reference_labels.get(location['reference_position'], '定位缺失')}"
                f"[{location['field_path']}，字符{location['start']}至{location['end']}，从0起左闭右开]"
                for location in order["course_locations"]
            ) or "未形成可定位病程依据"
            values.append(
                f"检查事件{order['event_position']}/医嘱{order['order_position']}：{_status_label(order['status'])}；"
                f"医嘱依据：{order_sources}；病程依据：{locations}"
            )
    return "；".join(values)


def _evidence_text(item: Mapping[str, Any]) -> str:
    return customer_evidence_summary(list(item.get("evidence") or []), facts=item.get("customer_display_facts"))


def _item_seven_state(item: Mapping[str, Any]) -> dict[str, Any]:
    from .luxian_0609.customer_renderer import ensure_seven_state_fields

    return ensure_seven_state_fields(item)


def _extract_result_included_rule_ids(
    items: Sequence[Mapping[str, Any]],
    result: Mapping[str, Any] | None = None,
) -> list[str] | None:
    if not isinstance(result, Mapping):
        return None
    collected: list[str] = []
    seen: set[str] = set()
    found_explicit = False
    for key in (
        "included_rule_ids",
        "expected_rule_ids",
        "result_rule_scope",
        "job_rule_ids",
        "selected_rule_ids",
        "rule_ids",
    ):
        candidate = result.get(key)
        if isinstance(candidate, (list, tuple, set, frozenset)) and candidate:
            found_explicit = True
            for entry in candidate:
                rid = _text(entry).upper()
                if rid and rid not in seen:
                    seen.add(rid)
                    collected.append(rid)
            break
    extra_missing: list[str] = []
    for extra_key in ("missing_result_rule_ids", "missing_rule_ids", "failed_rule_ids"):
        extra = result.get(extra_key)
        if isinstance(extra, (list, tuple, set, frozenset)):
            for entry in extra:
                rid = _text(entry).upper()
                if rid and rid not in seen:
                    seen.add(rid)
                    extra_missing.append(rid)
    if found_explicit:
        collected.extend(extra_missing)
        return collected or None
    if extra_missing:
        for item in items:
            rid = _text(item.get("rule_id") or item.get("rule_code")).upper()
            if rid and rid not in seen:
                seen.add(rid)
                collected.append(rid)
        collected.extend(extra_missing)
        return collected or None
    return None


def _item_coverage_summary(
    items: Sequence[Mapping[str, Any]],
    result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from .scoring_service import evaluate_coverage_and_grade_protection

    included_rule_ids = _extract_result_included_rule_ids(items, result)
    local = evaluate_coverage_and_grade_protection(
        items, included_rule_ids=included_rule_ids
    )
    if not isinstance(result, Mapping):
        return local
    # 若后端评分摘要已返回权威评级保护结论，导出必须以权威结论为准，绝不被本地重算覆盖
    has_auth_withheld = type(result.get("grade_withheld")) is bool
    auth_reasons = (
        [str(r).strip() for r in result.get("grade_withheld_reasons") or [] if str(r).strip()]
        if isinstance(result.get("grade_withheld_reasons"), list)
        else None
    )
    auth_uneval_crit = (
        [str(r).strip().upper() for r in result.get("unevaluated_critical_rule_ids") or [] if str(r).strip()]
        if isinstance(result.get("unevaluated_critical_rule_ids"), list)
        else None
    )
    merged = dict(local)
    if isinstance(result.get("evaluable_numerator"), int):
        merged["evaluable_numerator"] = result["evaluable_numerator"]
    if isinstance(result.get("evaluable_denominator"), int):
        merged["evaluable_denominator"] = result["evaluable_denominator"]
    if isinstance(result.get("evaluable_coverage"), (int, float)):
        merged["evaluable_coverage"] = float(result["evaluable_coverage"])
    if isinstance(result.get("formal_included_count"), int):
        merged["formal_included_count"] = result["formal_included_count"]
    if isinstance(result.get("missing_result_count"), int):
        merged["missing_result_count"] = result["missing_result_count"]
    if isinstance(result.get("missing_result_rule_ids"), list):
        merged["missing_result_rule_ids"] = [
            _text(r).upper() for r in result["missing_result_rule_ids"] if _text(r)
        ]
    if isinstance(result.get("evaluation_scope_status"), str) and result["evaluation_scope_status"].strip():
        merged["evaluation_scope_status"] = result["evaluation_scope_status"].strip()
    if auth_uneval_crit is not None:
        merged["unevaluated_critical_rule_ids"] = auth_uneval_crit
    if auth_reasons is not None:
        merged["grade_withheld_reasons"] = list(auth_reasons)
        if auth_uneval_crit and "critical_rule_not_evaluated" not in merged["grade_withheld_reasons"]:
            merged["grade_withheld_reasons"].append("critical_rule_not_evaluated")
    if has_auth_withheld:
        merged["grade_withheld"] = bool(
            result.get("grade_withheld")
            or (auth_uneval_crit and len(auth_uneval_crit) > 0)
            or (auth_reasons and len(auth_reasons) > 0)
        )
    elif merged.get("unevaluated_critical_rule_ids"):
        merged["grade_withheld"] = True
        if "critical_rule_not_evaluated" not in merged["grade_withheld_reasons"]:
            merged["grade_withheld_reasons"] = [
                *merged["grade_withheld_reasons"],
                "critical_rule_not_evaluated",
            ]
    if isinstance(result.get("coverage_summary"), str) and result["coverage_summary"].strip():
        merged["coverage_summary"] = result["coverage_summary"].strip()
    elif merged.get("unevaluated_critical_rule_ids") and "关键/否决规则未完成评价" not in merged["coverage_summary"]:
        merged["coverage_summary"] = (
            f"{merged['coverage_summary']}，{len(merged['unevaluated_critical_rule_ids'])}项关键/否决规则未完成评价"
        )
    if isinstance(result.get("evaluable_coverage_pct"), (int, float)):
        merged["evaluable_coverage_pct"] = float(result["evaluable_coverage_pct"])
    if isinstance(result.get("score_display"), str) and result["score_display"].strip():
        merged["score_display"] = result["score_display"].strip()
    if isinstance(result.get("grade_display"), str) and result["grade_display"].strip():
        merged["grade_display"] = result["grade_display"].strip()
    return merged


def _item_event_dedup(
    items: Sequence[Mapping[str, Any]],
    result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    from .scoring_service import resolve_event_level_deduplication

    # 若后端评分结果已显式返回权威防重结论（如主责禁用时 suppressed_deductions=[]），
    # 导出严格遵循权威结论，绝不本地误标“已由主责规则扣分”。
    if isinstance(result, Mapping) and (
        isinstance(result.get("suppressed_deductions"), list)
        or isinstance(result.get("dedup_links"), Mapping)
    ):
        suppressed_events: dict[tuple[str, str], dict[str, Any]] = {}
        unproven_events: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in result.get("suppressed_deductions") or []:
            if not isinstance(entry, Mapping):
                continue
            rid = _text(entry.get("rule_id")).upper()
            ekey = _text(entry.get("event_key"))
            if rid:
                suppressed_events[(rid, ekey)] = dict(entry)
        if not suppressed_events and isinstance(result.get("dedup_links"), Mapping):
            for rid, link in result["dedup_links"].items():
                if not isinstance(link, Mapping):
                    continue
                norm_rid = _text(rid).upper()
                ekey = _text(link.get("event_key"))
                if norm_rid:
                    suppressed_events[(norm_rid, ekey)] = dict(link)
        if isinstance(result.get("dedup_evidence_notes"), Mapping):
            for rid, info in result["dedup_evidence_notes"].items():
                if not isinstance(info, Mapping):
                    continue
                norm_rid = _text(rid).upper()
                ekey = _text(info.get("event_key"))
                if norm_rid:
                    unproven_events[(norm_rid, ekey)] = dict(info)
        return {
            "suppressed_events": suppressed_events,
            "unproven_events": unproven_events,
            "authoritative": True,
        }

    normalized = [
        {
            **dict(item),
            "is_confirmed_issue": (
                item.get("is_confirmed_issue")
                if type(item.get("is_confirmed_issue")) is bool
                else _text(item.get("status")).lower() == "non_compliant"
            ),
        }
        for item in items
        if isinstance(item, Mapping)
    ]
    return resolve_event_level_deduplication(normalized)


def _dedup_note_for(item: Mapping[str, Any], event_dedup: Mapping[str, Any]) -> str:
    from .scoring_service import resolve_item_dedup_note

    suppression_note, evidence_note = resolve_item_dedup_note(item, event_dedup)
    if suppression_note:
        return suppression_note
    if evidence_note:
        return evidence_note
    return ""


def _status_counts(items: Sequence[Mapping[str, Any]]) -> Counter[str]:
    return Counter(_text(item.get("status")).lower() for item in items)


def export_single_record_result_html(
    *,
    result: Mapping[str, Any],
    record: Mapping[str, Any],
    confirmed_only: bool = False,
) -> str:
    if _text(result.get("state")) != "ready":
        raise ValueError("只有通过读取校验的已保存结果可以导出")
    raw_items = [item for item in result.get("items") or [] if isinstance(item, Mapping)]
    items = (
        [item for item in raw_items if _text(item.get("status")).lower() == "non_compliant"]
        if confirmed_only
        else raw_items
    )
    counts = _status_counts(items)
    coverage = _item_coverage_summary(items, result)
    seven_counts = coverage["seven_state_counts"]
    event_dedup = _item_event_dedup(items, result)
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for item in items:
        groups[_text(item.get("source_document")) or "其他质控点"].append(item)

    if confirmed_only:
        metrics = (
            f'<span class="metric"><strong>确定问题 {seven_counts["S02"]}</strong></span>'
            if seven_counts["S02"] > 0
            else '<span class="metric"><strong>未见确定问题</strong></span>'
        )
        score_badge = ""
    else:
        metrics = "".join(
            f'<span class="metric"><strong>{_escape(label)} {value}</strong></span>'
            for label, value in (
                ("确定问题", seven_counts["S02"]),
                ("数据不足", seven_counts["S04"]),
                ("需人工复核", seven_counts["S05"]),
                ("暂未到评价时点", seven_counts["S06"]),
                ("技术异常", seven_counts["S07"]),
                ("不适用", seven_counts["S03"]),
                ("合规", seven_counts["S01"]),
            )
        )
        score_badge = ""
        if coverage["grade_withheld"]:
            raw_score = result.get("score")
            score_prefix = _text(coverage.get("score_display")) or (
                f"暂计{raw_score:g}分｜暂未评级"
                if isinstance(raw_score, (int, float))
                else "暂未评级"
            )
            score_badge = (
                f'<p class="coverage-banner" role="status"><b>{_escape(score_prefix)}</b>'
                f' · {_escape(coverage["coverage_summary"])}</p>'
            )
        else:
            auth_score_display = _text(coverage.get("score_display"))
            score_badge = (
                f'<p class="coverage-banner"><b>{_escape(auth_score_display)}</b> · {_escape(coverage["coverage_summary"])}</p>'
                if auth_score_display
                else f'<p class="coverage-banner"><b>{_escape(coverage["coverage_summary"])}</b></p>'
            )
    sections: list[str] = []
    for source_document, group_items in groups.items():
        cards: list[str] = []
        for item in group_items:
            status = _text(item.get("status")).lower()
            seven = _item_seven_state(item)
            badge_text = "确定问题" if confirmed_only else (seven["business_reason_summary"] or seven["business_status_label"])
            dedup_note = _dedup_note_for(item, event_dedup)
            evidence = _evidence_text(item)
            facts = "".join(
                f'<div><span>{_escape(label)}</span><strong>{_escape(value)}</strong></div>'
                for label, value in (
                    ("实际情况", item.get("actual")),
                    ("判定标准", item.get("standard")),
                )
                if _text(value)
            )
            cards.append(
                '<article class="result-card">'
                f'<header><span class="status status-{_escape(status)}">{_escape(badge_text)}</span>'
                f'<code>{_escape(item.get("rule_id"))}</code></header>'
                f'<h3>{_escape(item.get("qc_point") or item.get("rule_name"))}</h3>'
                f'<p class="conclusion">{_escape(item.get("conclusion") or item.get("detail")) or "—"}</p>'
                + (f'<p class="dedup-note"><b>联动扣分说明：</b>{_escape(dedup_note)}</p>' if dedup_note else "")
                + (f'<div class="facts">{facts}</div>' if facts else "")
                + (f'<p><b>关键证据：</b>{_escape(evidence)}</p>' if evidence else "")
                + (
                    f'<p><b>处理建议：</b>{_escape(item.get("suggestion"))}</p>'
                    if _text(item.get("suggestion"))
                    else ""
                )
                + "</article>"
            )
        sections.append(
            f'<section><h2>{_escape(source_document)}</h2>{"".join(cards)}</section>'
        )
    if confirmed_only and not sections:
        sections.append('<section><p class="conclusion">本次未发现已确认的质控问题。</p></section>')

    execution_notice = ""
    if not confirmed_only:
        if result.get("execution_status") in {"partial_failed", "failed"}:
            execution_notice = (
                '<p role="alert"><b>本次质控未全部完成</b>；'
                f'已保留 {len(items)} 项有效结果；{_escape(result.get("failed_rule_count", 0))} 项执行失败，未形成质控结论。'
                f'失败项：{_escape("、".join(result.get("failed_rule_ids") or []))}</p>'
            )
        elif result.get("result_scope") == "targeted":
            execution_notice = '<p role="status">当前为定向质控结果，仅覆盖本次选择的质控点。</p>'
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    document = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>单病历质控结果</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; background: #f5f7fa; color: #172033; font: 14px/1.65 "Microsoft YaHei", sans-serif; }}
    main {{ width: min(1120px, calc(100% - 32px)); margin: 24px auto 48px; }}
    .hero, section {{ margin-bottom: 16px; padding: 22px; border: 1px solid #e3e8ef; border-radius: 16px; background: #fff; }}
    h1 {{ margin: 0 0 8px; font-size: 25px; }} h2 {{ margin: 0 0 14px; font-size: 18px; }}
    .meta {{ color: #667085; }} .metrics {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }}
    .metric {{ padding: 6px 11px; border-radius: 999px; background: #f2f5f8; }}
    .result-card {{ padding: 16px 0; border-top: 1px solid #edf0f4; }} .result-card:first-of-type {{ border-top: 0; }}
    header {{ display: flex; gap: 8px; align-items: center; }} code {{ color: #7b8494; }}
    .status {{ padding: 3px 9px; border-radius: 999px; background: #fff1f1; color: #d9363e; font-weight: 700; }}
    h3 {{ margin: 9px 0 5px; font-size: 16px; }} p {{ margin: 6px 0; }} .conclusion {{ font-size: 15px; }}
    .facts {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 10px 0; }}
    .facts div {{ padding: 9px 11px; border-radius: 9px; background: #f7f9fb; }} .facts span {{ margin-right: 12px; color: #778195; }}
    @media print {{ body {{ background: #fff; }} main {{ width: 100%; margin: 0; }} .hero, section {{ break-inside: avoid; box-shadow: none; }} }}
  </style>
</head>
<body><main>
  <div class="hero">
    <h1>单病历质控结果</h1>
    <div class="meta">{_escape(record.get("patient_name") or "患者信息待核实")} · {_escape(record.get("department") or "未分科室")} · 住院号 {_escape(record.get("visit_id") or "-")}</div>
    <div class="meta">规则版本 {_escape(result.get("rule_set_version") or "-")} · 导出时间 {_escape(generated_at)}</div>
    {execution_notice}
    {score_badge}
    <div class="metrics">{metrics}</div>
  </div>
  {"".join(sections)}
</main></body></html>"""
    return "\ufeff" + document


def _result_summary(result: Mapping[str, Any], *, confirmed_only: bool = False) -> tuple[str, Counter[str]]:
    state = _text(result.get("state"))
    if confirmed_only:
        if state == "not_found" or not state:
            return "未质控", Counter()
        items = [
            item
            for item in result.get("items") or []
            if isinstance(item, Mapping) and _text(item.get("status")).lower() == "non_compliant"
        ]
        counts = _status_counts(items)
        if counts.get("non_compliant", 0) > 0:
            return "需优先复核", counts
        if state == "ready":
            return "已合规", counts
        return "本次结果暂不可查看", counts
    if state != "ready":
        return ("未质控" if state == "not_found" else "结果校验异常", Counter())
    items = [item for item in result.get("items") or [] if isinstance(item, Mapping)]
    counts = _status_counts(items)
    if result.get("execution_status") in {"partial_failed", "failed"}:
        failed_count = max(0, int(result.get("failed_rule_count") or 0))
        return f"本轮未全部完成（{failed_count}项失败）", counts
    from .luxian_0609.customer_renderer import summarize_seven_state_counts
    seven = summarize_seven_state_counts(items)
    if seven.get("S02", 0):
        return "需优先复核", counts
    if seven.get("S07", 0):
        return "存在技术异常", counts
    if seven.get("S05", 0):
        return "需人工复核", counts
    if seven.get("S04", 0):
        return "存在数据不足", counts
    if seven.get("S06", 0):
        return "暂未到评价时点", counts
    return "已完成", counts


def _style_workbook(workbook: Workbook) -> None:
    header_fill = PatternFill("solid", fgColor="EAF2FF")
    for worksheet in workbook.worksheets:
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions
        for cell in worksheet[1]:
            cell.font = Font(bold=True, color="1D4F91")
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center")
        for column in worksheet.columns:
            values = [_text(cell.value) for cell in column[:120]]
            width = min(42, max(10, max((len(value) for value in values), default=8) + 2))
            worksheet.column_dimensions[column[0].column_letter].width = width


def export_filtered_record_results_workbook(
    *,
    records: Sequence[Mapping[str, Any]],
    results: Mapping[tuple[str, str, str], Mapping[str, Any]],
    filters: Mapping[str, Any],
    confirmed_only: bool = False,
) -> BytesIO:
    output = BytesIO()
    workbook = Workbook()
    intro = workbook.active
    intro.title = "导出说明"
    intro.append(["项目", "内容"])
    export_mode = _text(filters.get("export_mode"))
    if confirmed_only:
        intro_scope_text = (
            "已勾选病历的最新已确认质控结论"
            if export_mode == "selected"
            else "当前筛选范围内病历的最新已确认质控结论"
        )
    else:
        intro_scope_text = (
            "已勾选病历的最新持久质控结果（含本轮部分成功与失败提示）"
            if export_mode == "selected"
            else "当前服务器筛选范围内病历的最新持久质控结果（含本轮部分成功与失败提示）"
        )
    intro.append(["导出口径", intro_scope_text])
    intro.append(["导出时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    intro.append(["病历数量", len(records)])
    for key, value in filters.items():
        if key != "export_mode" and _text(value):
            intro.append([f"筛选-{key}", _excel_text(value)])

    summary = workbook.create_sheet("病历汇总")
    if confirmed_only:
        summary.append(
            [
                "患者",
                "住院号",
                "科室",
                "主管医师",
                "入院日期",
                "出院日期",
                "最新质控结果",
                "确定问题",
            ]
        )
        issues = workbook.create_sheet("需处理明细")
        detail_headers = [
            "患者",
            "住院号",
            "科室",
            "质控点编码",
            "核对文书",
            "质控要求",
            "判定结果",
            "质控结论",
            "实际情况",
            "判定标准",
            "关键证据",
            "处理建议",
            "联动扣分说明",
        ]
        issues.append(detail_headers)
        details = None
    else:
        summary.append(
            [
                "患者",
                "住院号",
                "科室",
                "主管医师",
                "入院日期",
                "出院日期",
                "最新质控结果",
                "确定问题",
                "数据不足",
                "需人工复核",
                "合规",
                "不适用",
                "暂未到评价时点",
                "技术异常",
                "可评价覆盖率",
                "评级状态",
                "覆盖与保护说明",
            ]
        )
        issues = workbook.create_sheet("需处理明细")
        details = workbook.create_sheet("全部规则结果")
        detail_headers = [
            "患者",
            "住院号",
            "科室",
            "质控点编码",
            "核对文书",
            "质控要求",
            "判定结果",
            "质控结论",
            "实际情况",
            "判定标准",
            "关键证据",
            "处理建议",
            "七态分类",
            "具体原因说明",
            "联动扣分说明",
        ]
        issues.append(detail_headers)
        details.append(detail_headers)

    for record in records:
        identity = (
            _text(record.get("institute_id")),
            _text(record.get("patient_id")),
            _text(record.get("visit_id")),
        )
        result = results.get(identity, {"state": "not_found", "items": []})
        label, counts = _result_summary(result, confirmed_only=confirmed_only)
        raw_items = [item for item in result.get("items") or [] if isinstance(item, Mapping)]
        items = (
            [item for item in raw_items if _text(item.get("status")).lower() == "non_compliant"]
            if confirmed_only
            else raw_items
        )
        event_dedup = _item_event_dedup(items, result)
        if confirmed_only:
            summary.append(
                [
                    _excel_text(record.get("patient_name")),
                    _excel_text(identity[2]),
                    _excel_text(record.get("department")),
                    _excel_text(record.get("doctor")),
                    _excel_text(record.get("admission_date")),
                    _excel_text(record.get("discharge_date")),
                    label,
                    counts.get("non_compliant", 0),
                ]
            )
            for item in items:
                dedup_note = _dedup_note_for(item, event_dedup)
                row = [
                    _excel_text(record.get("patient_name")),
                    _excel_text(identity[2]),
                    _excel_text(record.get("department")),
                    _excel_text(item.get("rule_id")),
                    _excel_text(item.get("source_document")),
                    _excel_text(item.get("qc_point") or item.get("rule_name")),
                    "确定问题",
                    _excel_text(item.get("conclusion") or item.get("detail")),
                    _excel_text(item.get("actual")),
                    _excel_text(item.get("standard")),
                    _excel_text(_evidence_text(item)),
                    _excel_text(item.get("suggestion")),
                    _excel_text(dedup_note),
                ]
                append_complete_workbook_row(issues, row)
            continue

        coverage = _item_coverage_summary(items, result)
        seven_counts = coverage["seven_state_counts"]
        grade_state = (
            "暂未评级"
            if coverage["grade_withheld"]
            else (_text(coverage.get("grade_display")) or _text(result.get("grade")) or "具备评级条件")
        )
        summary.append(
            [
                _excel_text(record.get("patient_name")),
                _excel_text(identity[2]),
                _excel_text(record.get("department")),
                _excel_text(record.get("doctor")),
                _excel_text(record.get("admission_date")),
                _excel_text(record.get("discharge_date")),
                label,
                seven_counts["S02"],
                seven_counts["S04"],
                seven_counts["S05"],
                seven_counts["S01"],
                seven_counts["S03"],
                seven_counts["S06"],
                seven_counts["S07"],
                f'{coverage["evaluable_coverage_pct"]:.1f}%',
                grade_state,
                _excel_text(coverage["coverage_summary"]),
            ]
        )
        for item in items:
            seven = _item_seven_state(item)
            dedup_note = _dedup_note_for(item, event_dedup)
            row = [
                _excel_text(record.get("patient_name")),
                _excel_text(identity[2]),
                _excel_text(record.get("department")),
                _excel_text(item.get("rule_id")),
                _excel_text(item.get("source_document")),
                _excel_text(item.get("qc_point") or item.get("rule_name")),
                seven["business_status_label"],
                _excel_text(item.get("conclusion") or item.get("detail")),
                _excel_text(item.get("actual")),
                _excel_text(item.get("standard")),
                _excel_text(_evidence_text(item)),
                _excel_text(item.get("suggestion")),
                _excel_text(
                    f'{seven["business_status_code"]} {seven["business_status_label"]}'
                    if seven["business_status_code"]
                    else seven["business_status_label"]
                ),
                _excel_text(seven["business_reason_summary"]),
                _excel_text(dedup_note),
            ]
            assert details is not None
            append_complete_workbook_row(details, row)
            if _text(item.get("status")).lower() in _ATTENTION_STATUSES:
                append_complete_workbook_row(issues, row)

    _style_workbook(workbook)
    workbook.save(output)
    output.seek(0)
    return output

"""运行病历质控每日统计分析 8-Sheet Excel 导出服务（纯内存生成、零 LLM 调用）。

严格保证：
1. 与统计分析页面、接口及下钻明细共用同一套聚合结果，数值 100% 一致；
2. 全量单元格经过防公式注入转义与超长文本溢出保护；
3. 严格区分正式统计与推定在院试评隔离视图，并在首行明确标注口径与权限范围；
4. 完整输出客户要求的 8 个工作表：
   - 全院汇总
   - 科室统计
   - 医生统计
   - 规则及高频问题统计
   - 新增问题明细
   - 持续未整改明细
   - 已整改问题明细
   - 质控未完成及数据异常汇总
"""

from __future__ import annotations

from io import BytesIO
from typing import Any, Mapping, Sequence

from .qc_workspace.export_service import (
    append_complete_workbook_row,
    sanitize_spreadsheet_row,
)
from .running_qc_analytics import (
    AGING_BUCKET_LABELS,
    UNVERIFIABLE_CAUSE_LABELS,
)


RUNNING_QC_EXCEL_SHEET_NAMES: tuple[str, ...] = (
    "全院汇总",
    "科室统计",
    "医生统计",
    "规则及高频问题统计",
    "新增问题明细",
    "持续未整改明细",
    "已整改问题明细",
    "质控未完成及数据异常汇总",
)


def _fmt_pct(value: Any) -> str:
    if value is None:
        return "不可计算"
    return f"{round(float(value) * 100, 2):.2f}%"


def _fmt_delta(value: Any, *, is_pct: bool = False) -> str:
    if value is None:
        return "—"
    num = float(value)
    if is_pct:
        pct = round(num * 100, 2)
        return f"+{pct:.2f}pp" if pct > 0 else f"{pct:.2f}pp"
    iv = int(round(num))
    return f"+{iv}" if iv > 0 else str(iv)


def _style_header_row(ws: Any, col_count: int) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    header_fill = PatternFill(start_color="EFF5FF", end_color="EFF5FF", fill_type="solid")
    header_font = Font(bold=True, color="1D1D1F")
    for col in range(1, col_count + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)
    ws.freeze_panes = "A2"


def _auto_fit_columns(ws: Any, *, min_w: int = 12, max_w: int = 44) -> None:
    from openpyxl.utils import get_column_letter

    for col_idx, col_cells in enumerate(ws.columns, 1):
        max_len = min_w
        for cell in col_cells[:200]:
            text = str(cell.value or "")
            # 中文字符按 1.8 宽估算，保证阅读体验
            est = sum(1.8 if ord(ch) > 127 else 1.0 for ch in text[:120])
            if est + 3 > max_len:
                max_len = int(est + 3)
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max_w, max(min_w, max_len))


def render_running_qc_analytics_workbook(
    *,
    dashboard: Mapping[str, Any],
    new_issues: Sequence[Mapping[str, Any]],
    persisting_issues: Sequence[Mapping[str, Any]],
    rectified_issues: Sequence[Mapping[str, Any]],
    unverifiable_issues: Sequence[Mapping[str, Any]],
    abnormal_cases: Sequence[Mapping[str, Any]],
    restricted_viewer: bool = False,
) -> BytesIO:
    """将已鉴权、已按 13 条口径聚合的运行质控统计结果渲染为 8-Sheet .xlsx 字节流。"""
    from openpyxl import Workbook

    wb = Workbook()
    scope = dashboard.get("scope") or {}
    overview = dashboard.get("overview") or {}
    yc = overview.get("yesterday_comparison") or {}
    rs = overview.get("range_summary") or {}
    trial_iso = dashboard.get("trial_isolation") or {}
    metric_defs = dashboard.get("metric_definitions") or {}
    aging = dashboard.get("aging") or {}

    trial_view = scope.get("cohort_mode") == "trial"
    batch_name = "试评" if trial_view else "正式"
    batch_id = scope.get("representative_run_id") if trial_view else scope.get("official_run_id")
    cohort_label = (
        "推定在院试评隔离视图（不纳入绩效考核及正式排名）"
        if trial_view
        else "正式在院运行质控统计（严格隔离试评与终末质控）"
    )

    # Sheet 1: 全院汇总
    ws1 = wb.active
    ws1.title = RUNNING_QC_EXCEL_SHEET_NAMES[0]
    ws1.append(["指标项", "当前值", "较昨日同口径变化", "分子/分母与统计口径说明"])
    _style_header_row(ws1, 4)

    summary_rows = [
        ("统计场景与队列", cohort_label, "—", str(trial_iso.get("notice") or "")),
        ("统计业务日期范围", f"{scope.get('start_date') or '—'} 至 {scope.get('end_date') or '—'}", f"锚点日 {scope.get('anchor_date') or '—'}", f"按当日冻结名单与评价截止时刻，仅统计每日代表批次内的{batch_name}病例"),
        ("冻结评价截止时刻", str(scope.get("evaluation_cutoff") or "—"), "—", f"{batch_name}批次编号：{batch_id or '—'}"),
        ("在院病历数", int(overview.get("inpatient_cases") or 0), _fmt_delta(yc.get("inpatient_cases_delta")), "冻结名单中所属队列在院病历总数"),
        ("应质控病历数", int(overview.get("should_qc_cases") or 0), _fmt_delta(yc.get("should_qc_cases_delta")), "排除已出院/冲突/疑似离院后的应评病历数"),
        ("已完成病历数", int(overview.get("completed_cases") or 0), "—", "全部适用规则完成评价的病历数"),
        ("部分完成病历数", "受限视角隐藏" if restricted_viewer else int(overview.get("partial_completed_cases") or 0), "—", "部分规则完成评价的病历数（不计入覆盖率分子）"),
        ("失败病历数", "受限视角隐藏" if restricted_viewer else int(overview.get("failed_cases") or 0), "—", "整例执行失败病历数（不纳入问题率分母）"),
        ("已有效质控病历数", int(overview.get("effective_evaluated_cases") or 0), "—", "已完成 + 部分完成病历数（确定问题病历占比分母）"),
        ("质控覆盖率", _fmt_pct(overview.get("qc_coverage_rate")), _fmt_delta(yc.get("qc_coverage_rate_delta"), is_pct=True), (metric_defs.get("qc_coverage_rate") or {}).get("formula", "")),
        ("存在确定问题病历数", int(overview.get("confirmed_issue_cases") or 0), _fmt_delta(yc.get("confirmed_issue_cases_delta")), "仅计 S02 确定问题"),
        ("确定问题病历占比", _fmt_pct(overview.get("confirmed_issue_case_rate")), _fmt_delta(yc.get("confirmed_issue_case_rate_delta"), is_pct=True), (metric_defs.get("confirmed_issue_case_rate") or {}).get("formula", "")),
        ("确定问题总数（锚点日存量）", int(overview.get("confirmed_issue_total") or 0), _fmt_delta(yc.get("confirmed_issue_total_delta")), "锚点日 S02 确定问题总数（新增 + 持续）"),
        ("今日新增问题", int(overview.get("today_new_issues") or 0), _fmt_delta(yc.get("today_new_issues_delta")), "锚点日首次发现或复发的 S02 问题，持续存在不重复计新增"),
        ("持续未整改问题", int(overview.get("persisting_issues") or 0), _fmt_delta(yc.get("persisting_issues_delta")), "前序已发现且锚点日复核仍为 S02 的问题"),
        ("今日已整改问题", int(overview.get("today_rectified_issues") or 0), _fmt_delta(yc.get("today_rectified_issues_delta")), "明确复核转为 S01 合规的问题（出院/转科/缺数据不计已整改）"),
        ("暂时无法复核问题", "受限视角隐藏" if restricted_viewer else int(overview.get("unverifiable_issues") or 0), "—" if restricted_viewer else _fmt_delta(yc.get("unverifiable_issues_delta")), "因出院、转科、数据缺失、规则暂停或技术异常暂无法确认整改"),
        ("可复核待整改问题总数", int(overview.get("reviewable_issues") or 0), "—", "明确已整改 + 持续未整改"),
        ("可复核整改率", _fmt_pct(overview.get("rectification_rate")), _fmt_delta(yc.get("rectification_rate_delta"), is_pct=True), (metric_defs.get("rectification_rate") or {}).get("formula", "")),
        ("区间期末未整改存量", int(rs.get("daily_stock_open_issues") or 0), "—", "所选区间结束日当日未整改 S02 存量"),
        ("区间新增问题数", int(rs.get("range_new_issues") or 0), "—", "所选区间内新增的唯一问题期次数"),
        ("区间去重问题数", int(rs.get("range_dedup_issues") or 0), "—", "所选区间内出现过 S02 的唯一问题期次数"),
        ("区间整改问题数", int(rs.get("range_rectified_issues") or 0), "—", "所选区间内明确复核整改的唯一问题期次数"),
        ("区间可复核整改率", _fmt_pct(rs.get("range_rectification_rate")), "—", f"区间可复核 {int(rs.get('range_reviewable_issues') or 0)} 项；暂无法复核 {int(rs.get('range_unverifiable_issues') or 0)} 项"),
    ]
    if not restricted_viewer:
        returned = overview.get("rule_returned_count")
        decided = overview.get("rule_decided_count")
        summary_rows.append((
            "合规或确认缺陷占比",
            _fmt_pct(overview.get("rule_decided_rate")),
            "—",
            f"{decided} / {returned} 项，S01 + S02 占已返回七态项，S03 不作失败处理"
            if returned is not None and decided is not None else "未取得完整七态明细",
        ))
    for r in summary_rows:
        ws1.append(sanitize_spreadsheet_row(r))

    ws1.append([])
    ws1.append(sanitize_spreadsheet_row(["整改时长分布（按首次发现日期）", "未整改问题数", "涉及患者数", "占比"]))
    for b in aging.get("buckets") or []:
        ws1.append(
            sanitize_spreadsheet_row(
                [
                    b.get("label") or AGING_BUCKET_LABELS.get(str(b.get("bucket") or ""), ""),
                    int(b.get("issue_count") or 0),
                    int(b.get("patient_count") or 0),
                    _fmt_pct(b.get("ratio")),
                ]
            )
        )
    _auto_fit_columns(ws1)

    # Sheet 2: 科室统计
    ws2 = wb.create_sheet(RUNNING_QC_EXCEL_SHEET_NAMES[1])
    ws2.append(
        [
            "试评序号" if trial_view else "正式排名",
            "科室名称",
            "归属核验状态",
            "质控病历数",
            "问题病历数",
            "问题率",
            "确定问题总数(存量)",
            "区间去重问题数",
            "新增问题",
            "持续未整改",
            "已整改",
            "可复核问题数",
            "暂无法复核",
            "整改率",
        ]
    )
    _style_header_row(ws2, 14)
    for row in dashboard.get("departments") or []:
        ws2.append(
            sanitize_spreadsheet_row(
                [
                    row.get("rank"),
                    row.get("department"),
                    "已核实",
                    int(row.get("qc_cases") or 0),
                    int(row.get("issue_cases") or 0),
                    _fmt_pct(row.get("issue_rate")),
                    int(row.get("confirmed_issue_total") or 0),
                    int(row.get("range_dedup_issues") or 0),
                    int(row.get("new_issues") or 0),
                    int(row.get("persisting_issues") or 0),
                    int(row.get("rectified_issues") or 0),
                    int(row.get("reviewable_issues") or 0),
                    0 if restricted_viewer else int(row.get("unverifiable_issues") or 0),
                    _fmt_pct(row.get("rectification_rate")),
                ]
            )
        )
    unver_dept = dashboard.get("unverified_department")
    if unver_dept:
        ws2.append(
            sanitize_spreadsheet_row(
                [
                    "不参与排名",
                    unver_dept.get("department"),
                    "未核实归属",
                    int(unver_dept.get("qc_cases") or 0),
                    int(unver_dept.get("issue_cases") or 0),
                    _fmt_pct(unver_dept.get("issue_rate")),
                    int(unver_dept.get("confirmed_issue_total") or 0),
                    int(unver_dept.get("range_dedup_issues") or 0),
                    int(unver_dept.get("new_issues") or 0),
                    int(unver_dept.get("persisting_issues") or 0),
                    int(unver_dept.get("rectified_issues") or 0),
                    int(unver_dept.get("reviewable_issues") or 0),
                    0 if restricted_viewer else int(unver_dept.get("unverifiable_issues") or 0),
                    _fmt_pct(unver_dept.get("rectification_rate")),
                ]
            )
        )
    _auto_fit_columns(ws2)

    # Sheet 3: 医生统计
    ws3 = wb.create_sheet(RUNNING_QC_EXCEL_SHEET_NAMES[2])
    ws3.append(
        [
            "序号",
            "主管医生",
            "所属科室",
            "归属核验状态",
            "管床患者数",
            "问题病历数",
            "问题率",
            "新增问题",
            "持续未整改",
            "已整改",
            "可复核问题数",
            "暂无法复核",
            "整改率",
            "高频缺陷 TOP3",
        ]
    )
    _style_header_row(ws3, 14)
    for row in dashboard.get("doctors") or []:
        top_text = "；".join(
            f"{d.get('rule_id')}({d.get('count')}次)" for d in (row.get("top_defects") or [])
        ) or "—"
        ws3.append(
            sanitize_spreadsheet_row(
                [
                    row.get("rank"),
                    row.get("doctor"),
                    "、".join(row.get("departments") or []) or "—",
                    "已核实",
                    int(row.get("qc_cases") or 0),
                    int(row.get("issue_cases") or 0),
                    _fmt_pct(row.get("issue_rate")),
                    int(row.get("new_issues") or 0),
                    int(row.get("persisting_issues") or 0),
                    int(row.get("rectified_issues") or 0),
                    int(row.get("reviewable_issues") or 0),
                    0 if restricted_viewer else int(row.get("unverifiable_issues") or 0),
                    _fmt_pct(row.get("rectification_rate")),
                    top_text,
                ]
            )
        )
    unver_doc = dashboard.get("unverified_doctor")
    if unver_doc:
        top_text = "；".join(
            f"{d.get('rule_id')}({d.get('count')}次)" for d in (unver_doc.get("top_defects") or [])
        ) or "—"
        ws3.append(
            sanitize_spreadsheet_row(
                [
                    "不参与归责",
                    unver_doc.get("doctor"),
                    "—",
                    "未核实归属",
                    int(unver_doc.get("qc_cases") or 0),
                    int(unver_doc.get("issue_cases") or 0),
                    _fmt_pct(unver_doc.get("issue_rate")),
                    int(unver_doc.get("new_issues") or 0),
                    int(unver_doc.get("persisting_issues") or 0),
                    int(unver_doc.get("rectified_issues") or 0),
                    int(unver_doc.get("reviewable_issues") or 0),
                    0 if restricted_viewer else int(unver_doc.get("unverifiable_issues") or 0),
                    _fmt_pct(unver_doc.get("rectification_rate")),
                    top_text,
                ]
            )
        )
    _auto_fit_columns(ws3)

    # Sheet 4: 规则及高频问题统计
    ws4 = wb.create_sheet(RUNNING_QC_EXCEL_SHEET_NAMES[3])
    ws4.append(
        [
            "高频排名",
            "TOP10",
            "规则编号",
            "原始质控点",
            "文书类型",
            "实际适用且有效评价次数",
            "确定问题次数(S02)",
            "涉及患者数量",
            "问题发生率",
            "不适用(S03)",
            "数据不足(S04)",
            "人工复核(S05)",
            "未到时点(S06)",
            "技术异常(S07)",
            "涉及科室分布",
            "较上周期变化(次数)",
        ]
    )
    _style_header_row(ws4, 16)
    for r in dashboard.get("rules") or []:
        dept_text = "、".join(
            f"{d.get('department')}({d.get('confirmed_defect_count')})"
            for d in (r.get("department_distribution") or [])[:6]
        ) or "—"
        ws4.append(
            sanitize_spreadsheet_row(
                [
                    r.get("rank"),
                    "TOP10" if r.get("is_top10") else "",
                    r.get("rule_id"),
                    r.get("qc_point") or r.get("rule_name"),
                    r.get("source_document"),
                    int(r.get("applicable_evaluated_count") or 0),
                    int(r.get("confirmed_defect_count") or 0),
                    int(r.get("affected_patient_count") or 0),
                    _fmt_pct(r.get("defect_rate")),
                    int(r.get("not_applicable_count") or 0),
                    0 if restricted_viewer else int(r.get("data_gap_count") or 0),
                    0 if restricted_viewer else int(r.get("manual_review_count") or 0),
                    int(r.get("not_due_count") or 0),
                    0 if restricted_viewer else int(r.get("technical_error_count") or 0),
                    dept_text,
                    _fmt_delta(r.get("delta_confirmed_defect_count")),
                ]
            )
        )
    _auto_fit_columns(ws4)

    # Sheet 5: 新增问题明细
    ws5 = wb.create_sheet(RUNNING_QC_EXCEL_SHEET_NAMES[4])
    detail_headers = [
        "质控业务日",
        "患者姓名",
        "住院号",
        "床号",
        "科室（当日冻结）",
        "主管医生（当日冻结）",
        "规则编号",
        "质控点",
        "文书类型",
        "缺陷对象",
        "状态",
        "首次发现日期",
        "结论摘要",
        "原文证据",
        "整改建议",
    ]
    ws5.append(detail_headers)
    _style_header_row(ws5, len(detail_headers))
    for item in new_issues:
        append_complete_workbook_row(
            ws5,
            [
                item.get("qc_date") or "",
                item.get("patient_name") or "",
                item.get("inpat_no") or item.get("visit_id") or "",
                item.get("bed_no") or "未同步",
                item.get("department_display") or item.get("department") or "",
                item.get("doctor_display") or item.get("attending_doctor") or "",
                item.get("rule_id") or "",
                item.get("rule_name") or "",
                item.get("source_document") or "",
                item.get("issue_object_key") or "",
                "复发新增" if item.get("issue_state") == "recurred" else "今日新增",
                item.get("first_seen_date") or "",
                item.get("summary_text") or "",
                item.get("evidence_excerpt") or "",
                item.get("remediation_suggestion") or "",
            ],
        )
    _auto_fit_columns(ws5)

    # Sheet 6: 持续未整改明细
    ws6 = wb.create_sheet(RUNNING_QC_EXCEL_SHEET_NAMES[5])
    pers_headers = [
        "质控业务日",
        "患者姓名",
        "住院号",
        "床号",
        "科室（当日冻结）",
        "主管医生（当日冻结）",
        "规则编号",
        "质控点",
        "文书类型",
        "首次发现日期",
        "连续检出质控日数",
        "距首次发现天数",
        "整改时长分桶",
        "结论摘要",
        "原文证据",
        "整改建议",
    ]
    ws6.append(pers_headers)
    _style_header_row(ws6, len(pers_headers))
    for item in persisting_issues:
        append_complete_workbook_row(
            ws6,
            [
                item.get("qc_date") or "",
                item.get("patient_name") or "",
                item.get("inpat_no") or item.get("visit_id") or "",
                item.get("bed_no") or "未同步",
                item.get("department_display") or item.get("department") or "",
                item.get("doctor_display") or item.get("attending_doctor") or "",
                item.get("rule_id") or "",
                item.get("rule_name") or "",
                item.get("source_document") or "",
                item.get("first_seen_date") or "",
                max(1, int(item.get("consecutive_days") or 1)),
                max(0, int(item.get("age_days") or 0)),
                item.get("aging_bucket_label") or AGING_BUCKET_LABELS.get(str(item.get("aging_bucket") or ""), ""),
                item.get("summary_text") or "",
                item.get("evidence_excerpt") or "",
                item.get("remediation_suggestion") or "",
            ],
        )
    _auto_fit_columns(ws6)

    # Sheet 7: 已整改问题明细
    ws7 = wb.create_sheet(RUNNING_QC_EXCEL_SHEET_NAMES[6])
    rect_headers = [
        "整改确认日",
        "患者姓名",
        "住院号",
        "床号",
        "科室（当日冻结）",
        "主管医生（当日冻结）",
        "规则编号",
        "质控点",
        "文书类型",
        "首次发现日期",
        "整改确认时间",
        "曾超时补写标注",
        "结论摘要",
    ]
    ws7.append(rect_headers)
    _style_header_row(ws7, len(rect_headers))
    for item in rectified_issues:
        append_complete_workbook_row(
            ws7,
            [
                item.get("qc_date") or "",
                item.get("patient_name") or "",
                item.get("inpat_no") or item.get("visit_id") or "",
                item.get("bed_no") or "未同步",
                item.get("department_display") or item.get("department") or "",
                item.get("doctor_display") or item.get("attending_doctor") or "",
                item.get("rule_id") or "",
                item.get("rule_name") or "",
                item.get("source_document") or "",
                item.get("first_seen_date") or "",
                item.get("rectified_at") or item.get("qc_date") or "",
                "是（保留历史超时事实）" if item.get("historical_timeliness_defect") else "否",
                item.get("summary_text") or "",
            ],
        )
    _auto_fit_columns(ws7)

    # Sheet 8: 质控未完成及数据异常汇总
    ws8 = wb.create_sheet(RUNNING_QC_EXCEL_SHEET_NAMES[7])
    ws8.append(["分类", "业务日期", "住院号/标识", "科室", "主管医生", "状态/原因", "说明"])
    _style_header_row(ws8, 7)
    if restricted_viewer:
        ws8.append(
            sanitize_spreadsheet_row(
                ["受限视角说明", scope.get("anchor_date") or "", "—", "—", "—", "仅展示确认结果", "医生/受限视角隐藏内部工程异常与暂无法复核明细"]
            )
        )
    else:
        seven = overview.get("seven_state_totals") or {}

        def _state_count(key: str) -> int | str:
            if not overview.get("seven_state_breakdown_available") or seven.get(key) is None:
                return "不可计算"
            return int(seven[key])

        ws8.append(sanitize_spreadsheet_row(["七态分布-S04 数据不足", scope.get("anchor_date") or "", "全范围汇总", "—", "—", _state_count("S04_data_gap"), "不混计为合规，也不计入确定问题"]))
        ws8.append(sanitize_spreadsheet_row(["七态分布-S05 人工复核", scope.get("anchor_date") or "", "全范围汇总", "—", "—", _state_count("S05_manual_review"), "待人工确认，不计入确定问题"]))
        ws8.append(sanitize_spreadsheet_row(["七态分布-S06 未到评价时点", scope.get("anchor_date") or "", "全范围汇总", "—", "—", _state_count("S06_not_due"), "尚未到达时限截止点"]))
        ws8.append(sanitize_spreadsheet_row(["七态分布-S07 技术异常", scope.get("anchor_date") or "", "全范围汇总", "—", "—", _state_count("S07_technical_error"), "执行器或模型异常，不降级为合规"]))
        ws8.append(sanitize_spreadsheet_row(["未执行规则数", scope.get("anchor_date") or "", "全范围汇总", "—", "—", int(seven.get("not_executed") or 0), "暂停规则或阻塞项"]))

        for c in abnormal_cases:
            append_complete_workbook_row(
                ws8,
                [
                    "未完成/失败病历",
                    c.get("qc_date") or "",
                    c.get("inpat_no") or c.get("visit_id") or "",
                    c.get("department") or "未核实科室归属",
                    c.get("attending_doctor") or "未核实主管医生",
                    c.get("qc_execution_status") or "",
                    c.get("abnormal_reason") or "未完整执行所有适用规则",
                ],
            )
        for item in unverifiable_issues:
            cause = str(item.get("unverifiable_cause") or "other").lower()
            append_complete_workbook_row(
                ws8,
                [
                    "暂无法复核问题",
                    item.get("qc_date") or "",
                    f"{item.get('inpat_no') or item.get('visit_id') or ''} / {item.get('rule_id') or ''}",
                    item.get("department_display") or item.get("department") or "",
                    item.get("doctor_display") or item.get("attending_doctor") or "",
                    UNVERIFIABLE_CAUSE_LABELS.get(cause, UNVERIFIABLE_CAUSE_LABELS["other"]),
                    item.get("summary_text") or "严禁自动视为已整改",
                ],
            )
    _auto_fit_columns(ws8)

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output

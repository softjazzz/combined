#!/usr/bin/env python3
"""只读巡检脚本：LX0609 底表材料体检 + 52 条正式规则健康度分析。

安全与脱敏约束：
1. 仅执行只读 SELECT 查询，不修改任何数据库表，不调用大模型。
2. 严禁读取或输出患者姓名、住院号、医生姓名及病历原文（ZERO PHI）。
3. 所有 schema/table/column 标识符在拼接前经过白名单或严格正则校验。
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


@dataclass(frozen=True)
class TableAuditSpec:
    table: str
    kind: str  # "narrative" | "structured"
    time_columns: tuple[str, ...] = ()
    check_record_content: bool = False


DEFAULT_TABLE_SPECS: tuple[TableAuditSpec, ...] = (
    # 核心叙述类文书表（空正文属于高危异常）
    TableAuditSpec("admission_record", "narrative", ("record_time",), True),
    TableAuditSpec("first_course_record", "narrative", ("record_time",), True),
    TableAuditSpec("daily_course_record", "narrative", ("record_time",), True),
    TableAuditSpec("senior_course_record", "narrative", ("record_time",), True),
    TableAuditSpec("consultation_record", "narrative", ("record_time",), True),
    TableAuditSpec("discharge_record", "narrative", ("record_time",), True),
    TableAuditSpec("death_record", "narrative", ("record_time", "death_time"), True),
    TableAuditSpec("death_discussion", "narrative", ("record_time", "discussion_time"), True),
    TableAuditSpec("rescue_record", "narrative", ("record_time",), True),
    TableAuditSpec("presurg_summary", "narrative", ("record_time",), True),
    TableAuditSpec("presurg_discussion", "narrative", ("record_time",), True),
    TableAuditSpec("surgery_record", "narrative", ("record_time", "surgery_time"), True),
    TableAuditSpec("anesthesia_record", "narrative", ("record_time",), True),
    TableAuditSpec("postsurg_firstcourse_record", "narrative", ("record_time",), True),
    TableAuditSpec("transfer_in_record", "narrative", ("record_time",), True),
    TableAuditSpec("transfer_out_record", "narrative", ("record_time",), True),
    TableAuditSpec("summary_record", "narrative", ("record_time",), True),
    TableAuditSpec("diffcase_discussion_record", "narrative", ("record_time",), True),
    TableAuditSpec("handoff_record", "narrative", ("record_time",), True),
    TableAuditSpec("handover_record", "narrative", ("record_time",), True),
    TableAuditSpec("crisis_value_record", "narrative", ("record_time",), True),
    # 核心结构化表（重点检查整表为空、覆盖率与关键时间列）
    TableAuditSpec("inpat_drug_order", "structured", ("prescribed_datetime", "planned_start_datetime"), False),
    TableAuditSpec("inpat_nondrug_order", "structured", ("prescribed_datetime", "planned_start_datetime"), False),
    TableAuditSpec("exam_master", "structured", ("exam_time", "record_time"), False),
    TableAuditSpec("exam_item_report", "structured", ("report_time", "record_time"), False),
    TableAuditSpec("labtest_master", "structured", ("report_time", "record_time"), False),
    TableAuditSpec("labtest_item_report", "structured", ("report_time", "record_time"), False),
)


def _require_safe_ident(name: str, label: str) -> str:
    cleaned = str(name or "").strip()
    if not _IDENT_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid SQL identifier for {label}: {cleaned!r}")
    return cleaned


def _visit_label(visit_id: Any, visit_label_map: Mapping[str, str] | None) -> str:
    vid = str(visit_id or "").strip()
    if not vid:
        return "#unknown"
    if visit_label_map and vid in visit_label_map:
        return visit_label_map[vid]
    return vid[:16]


def analyze_batch_rule_health(
    items: Sequence[Mapping[str, Any]],
    *,
    visit_label_map: Mapping[str, str] | None = None,
    high_dg_min_count: int = 2,
    high_nc_min_count: int = 3,
    high_nc_min_ratio: float = 0.6,
    slow_latency_seconds: float = 20.0,
) -> dict[str, Any]:
    """对批次任务 items_json 进行纯函数规则健康度统计（零 PHI）。"""
    by_rule: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    by_visit_rule_counts: dict[str, Counter[str]] = defaultdict(Counter)
    all_visits: set[str] = set()

    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        rule_code = str(raw.get("rule_code") or raw.get("rule_id") or "").strip()
        visit_id = str(raw.get("visit_id") or "").strip()
        if not rule_code:
            continue
        by_rule[rule_code].append(raw)
        if visit_id:
            all_visits.add(visit_id)
            by_visit_rule_counts[visit_id][rule_code] += 1

    total_visits = len(all_visits)
    active_rules: list[dict[str, Any]] = []
    placeholder_rule_count = 0

    for rule_code in sorted(by_rule):
        rlist = by_rule[rule_code]
        statuses = Counter(
            str(it.get("result_status") or it.get("status") or "unknown").strip()
            for it in rlist
        )
        if statuses.get("not_executed", 0) == len(rlist):
            placeholder_rule_count += 1
            continue

        rule_name = str(rlist[0].get("rule_name") or "").strip()
        dg_reasons: Counter[str] = Counter()
        te_reasons: Counter[str] = Counter()
        dg_cases: list[str] = []
        nc_cases: list[str] = []
        te_cases: list[str] = []
        retry_total = 0
        refined_count = 0
        fallback_count = 0
        provider_error_count = 0
        timeout_count = 0
        latencies: list[float] = []

        for it in rlist:
            st = str(it.get("result_status") or it.get("status") or "unknown").strip()
            vlabel = _visit_label(it.get("visit_id"), visit_label_map)
            reason = str(it.get("reason_code") or "none").strip() or "none"
            if st == "data_gap":
                dg_reasons[reason] += 1
                dg_cases.append(vlabel)
            elif st == "non_compliant":
                nc_cases.append(vlabel)
            elif st == "technical_error":
                te_reasons[reason] += 1
                te_cases.append(vlabel)

            retry_total += int(it.get("pack_retry_attempts") or 0)
            if it.get("refined"):
                refined_count += 1
            if it.get("pack_fallback"):
                fallback_count += 1
            provider_error_count += int(it.get("provider_error_count") or 0)
            timeout_count += int(it.get("timeout_count") or 0)
            lat = it.get("first_result_latency")
            if isinstance(lat, (int, float)) and not isinstance(lat, bool):
                latencies.append(float(lat))

        nc = statuses.get("non_compliant", 0)
        comp = statuses.get("compliant", 0)
        na = statuses.get("not_applicable", 0)
        dg = statuses.get("data_gap", 0)
        unc = statuses.get("uncertain", 0)
        te = statuses.get("technical_error", 0)
        effective_total = nc + comp
        nc_ratio = round(nc / effective_total, 4) if effective_total > 0 else 0.0

        active_rules.append(
            {
                "rule_code": rule_code,
                "rule_name": rule_name,
                "total": len(rlist),
                "non_compliant": nc,
                "compliant": comp,
                "not_applicable": na,
                "data_gap": dg,
                "uncertain": unc,
                "technical_error": te,
                "effective_total": effective_total,
                "nc_ratio_of_effective": nc_ratio,
                "dg_reasons": dict(sorted(dg_reasons.items())),
                "dg_cases": sorted(dg_cases),
                "nc_cases": sorted(nc_cases),
                "te_reasons": dict(sorted(te_reasons.items())),
                "te_cases": sorted(te_cases),
                "retry_total": retry_total,
                "refined_count": refined_count,
                "fallback_count": fallback_count,
                "provider_error_count": provider_error_count,
                "timeout_count": timeout_count,
                "max_latency_s": round(max(latencies), 2) if latencies else 0.0,
                "avg_latency_s": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
            }
        )

    high_data_gap_rules = sorted(
        [r for r in active_rules if r["data_gap"] >= high_dg_min_count],
        key=lambda r: (-r["data_gap"], r["rule_code"]),
    )
    zero_effective_rules = sorted(
        [r for r in active_rules if r["effective_total"] == 0 and r["data_gap"] > 0],
        key=lambda r: (-r["data_gap"], r["rule_code"]),
    )
    high_non_compliant_rules = sorted(
        [
            r
            for r in active_rules
            if r["non_compliant"] >= high_nc_min_count
            and r["nc_ratio_of_effective"] >= high_nc_min_ratio
        ],
        key=lambda r: (
            0 if r["compliant"] == 0 else 1,
            -r["non_compliant"],
            r["rule_code"],
        ),
    )
    never_triggered_rules = sorted(
        [
            r
            for r in active_rules
            if r["effective_total"] == 0
            and r["data_gap"] == 0
            and r["technical_error"] == 0
            and r["not_applicable"] == r["total"]
        ],
        key=lambda r: r["rule_code"],
    )
    technical_error_rules = sorted(
        [r for r in active_rules if r["technical_error"] > 0],
        key=lambda r: (-r["technical_error"], r["rule_code"]),
    )
    unstable_or_slow_rules = sorted(
        [
            r
            for r in active_rules
            if (
                r["retry_total"] > 0
                or r["refined_count"] > 0
                or r["fallback_count"] > 0
                or r["provider_error_count"] > 0
                or r["timeout_count"] > 0
                or r["max_latency_s"] >= slow_latency_seconds
            )
        ],
        key=lambda r: (
            -(r["retry_total"] + r["refined_count"] + r["fallback_count"] + r["timeout_count"]),
            -r["max_latency_s"],
            r["rule_code"],
        ),
    )

    # 逐病例规则数核账检查（检查同病例重复规则或规则数偏离众数）
    per_visit_totals = {
        vid: sum(counter.values()) for vid, counter in by_visit_rule_counts.items()
    }
    expected_per_visit = (
        Counter(per_visit_totals.values()).most_common(1)[0][0]
        if per_visit_totals
        else 0
    )
    case_accounting_mismatches: list[dict[str, Any]] = []
    for vid in sorted(by_visit_rule_counts):
        counter = by_visit_rule_counts[vid]
        dups = sorted(rc for rc, cnt in counter.items() if cnt > 1)
        total_for_vid = sum(counter.values())
        if dups or total_for_vid != expected_per_visit:
            case_accounting_mismatches.append(
                {
                    "case": _visit_label(vid, visit_label_map),
                    "total_items": total_for_vid,
                    "expected_items": expected_per_visit,
                    "duplicate_rules": dups,
                }
            )

    return {
        "total_items": len(items),
        "total_visits": total_visits,
        "active_rule_count": len(active_rules),
        "placeholder_rule_count": placeholder_rule_count,
        "status_totals": {
            "non_compliant": sum(r["non_compliant"] for r in active_rules),
            "compliant": sum(r["compliant"] for r in active_rules),
            "not_applicable": sum(r["not_applicable"] for r in active_rules),
            "data_gap": sum(r["data_gap"] for r in active_rules),
            "uncertain": sum(r["uncertain"] for r in active_rules),
            "technical_error": sum(r["technical_error"] for r in active_rules),
        },
        "high_data_gap_rules": high_data_gap_rules,
        "zero_effective_rules": zero_effective_rules,
        "high_non_compliant_rules": high_non_compliant_rules,
        "never_triggered_rules": never_triggered_rules,
        "technical_error_rules": technical_error_rules,
        "unstable_or_slow_rules": unstable_or_slow_rules,
        "case_accounting_mismatches": case_accounting_mismatches,
        "active_rules": active_rules,
    }


def audit_material_tables(
    conn: Any,
    *,
    source_schema: str,
    visit_ids: Sequence[str] | None = None,
    visit_label_map: Mapping[str, str] | None = None,
    specs: Sequence[TableAuditSpec] = DEFAULT_TABLE_SPECS,
) -> dict[str, Any]:
    """对目标 schema 执行只读材料体检（严禁读取任何 PHI 文本字段）。"""
    from sqlalchemy import text

    schema = _require_safe_ident(source_schema, "source_schema")
    existing_tables = {
        str(row[0])
        for row in conn.execute(
            text(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = :s AND table_type = 'BASE TABLE'
                """
            ),
            {"s": schema},
        ).fetchall()
    }

    scoped_vids = [str(v).strip() for v in (visit_ids or ()) if str(v).strip()]
    table_reports: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []

    for spec in specs:
        tbl = _require_safe_ident(spec.table, "table")
        if tbl not in existing_tables:
            table_reports.append(
                {
                    "table": tbl,
                    "kind": spec.kind,
                    "exists": False,
                    "row_count": 0,
                    "visit_count": 0,
                    "warnings": ["table_missing"],
                }
            )
            findings.append({"severity": "warning", "code": "table_missing", "table": tbl})
            continue

        cols = {
            str(row[0])
            for row in conn.execute(
                text(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = :s AND table_name = :t
                    """
                ),
                {"s": schema, "t": tbl},
            ).fetchall()
        }
        if "visit_id" not in cols:
            continue

        where_clause = "WHERE visit_id = ANY(:vids)" if scoped_vids else ""
        params: dict[str, Any] = {"vids": scoped_vids} if scoped_vids else {}

        cnt_row = conn.execute(
            text(f"SELECT COUNT(*), COUNT(DISTINCT visit_id) FROM {schema}.{tbl} {where_clause}"),
            params,
        ).fetchone()
        row_count = int(cnt_row[0] or 0)
        visit_count = int(cnt_row[1] or 0)
        warnings: list[str] = []
        detail: dict[str, Any] = {}

        if row_count == 0:
            warnings.append("empty_table")
            findings.append(
                {
                    "severity": "warning",
                    "code": "empty_table",
                    "table": tbl,
                    "kind": spec.kind,
                }
            )
            table_reports.append(
                {
                    "table": tbl,
                    "kind": spec.kind,
                    "exists": True,
                    "row_count": 0,
                    "visit_count": 0,
                    "warnings": warnings,
                    "detail": detail,
                }
            )
            continue

        # 1. 叙述类文书表：检测空正文，并区分孤立缺正文 vs 重复空行
        if spec.check_record_content and "record_content" in cols:
            empty_rows = conn.execute(
                text(
                    f"""
                    SELECT visit_id,
                           COUNT(*) FILTER (WHERE record_content IS NULL OR btrim(record_content) = '') AS empty_cnt,
                           COUNT(*) FILTER (WHERE record_content IS NOT NULL AND btrim(record_content) <> '') AS full_cnt
                    FROM {schema}.{tbl}
                    {where_clause}
                    GROUP BY visit_id
                    HAVING COUNT(*) FILTER (WHERE record_content IS NULL OR btrim(record_content) = '') > 0
                    """
                ),
                params,
            ).mappings().all()
            orphan_cases: list[str] = []
            dup_cases: list[str] = []
            empty_total = 0
            for er in empty_rows:
                empty_total += int(er["empty_cnt"])
                label = _visit_label(er["visit_id"], visit_label_map)
                if int(er["full_cnt"]) > 0:
                    dup_cases.append(label)
                else:
                    orphan_cases.append(label)
            if empty_total > 0:
                warnings.append(f"empty_record_content={empty_total}/{row_count}")
                detail["empty_record_content"] = {
                    "total": empty_total,
                    "orphan_cases": sorted(orphan_cases),
                    "duplicate_with_full_sibling_cases": sorted(dup_cases),
                }
                if orphan_cases:
                    findings.append(
                        {
                            "severity": "critical",
                            "code": "orphan_empty_record_content",
                            "table": tbl,
                            "cases": sorted(orphan_cases),
                        }
                    )
                if dup_cases:
                    findings.append(
                        {
                            "severity": "warning",
                            "code": "duplicate_empty_record_content",
                            "table": tbl,
                            "cases": sorted(dup_cases),
                        }
                    )

        # 2. 权威时间列缺失与无时间重复行检测
        null_time_stats: dict[str, Any] = {}
        for tcol in spec.time_columns:
            safe_col = _require_safe_ident(tcol, "time_column")
            if safe_col not in cols:
                continue
            t_rows = conn.execute(
                text(
                    f"""
                    SELECT visit_id,
                           COUNT(*) FILTER (WHERE {safe_col} IS NULL) AS null_cnt,
                           COUNT(*) FILTER (WHERE {safe_col} IS NOT NULL) AS nonnull_cnt
                    FROM {schema}.{tbl}
                    {where_clause}
                    GROUP BY visit_id
                    HAVING COUNT(*) FILTER (WHERE {safe_col} IS NULL) > 0
                    """
                ),
                params,
            ).mappings().all()
            null_total = sum(int(r["null_cnt"]) for r in t_rows)
            if null_total > 0:
                untimed_dup_cases = sorted(
                    _visit_label(r["visit_id"], visit_label_map)
                    for r in t_rows
                    if int(r["nonnull_cnt"]) > 0
                )
                untimed_only_cases = sorted(
                    _visit_label(r["visit_id"], visit_label_map)
                    for r in t_rows
                    if int(r["nonnull_cnt"]) == 0
                )
                warnings.append(f"null_{safe_col}={null_total}/{row_count}")
                null_time_stats[safe_col] = {
                    "null_rows": null_total,
                    "untimed_duplicate_cases": untimed_dup_cases,
                    "untimed_only_cases": untimed_only_cases,
                }
                if untimed_dup_cases:
                    findings.append(
                        {
                            "severity": "warning",
                            "code": "untimed_duplicate_with_timed_sibling",
                            "table": tbl,
                            "column": safe_col,
                            "cases": untimed_dup_cases,
                        }
                    )
        if null_time_stats:
            detail["null_timestamps"] = null_time_stats

        table_reports.append(
            {
                "table": tbl,
                "kind": spec.kind,
                "exists": True,
                "row_count": row_count,
                "visit_count": visit_count,
                "warnings": warnings,
                "detail": detail,
            }
        )

    return {
        "source_schema": schema,
        "scoped_visit_count": len(scoped_vids) if scoped_vids else None,
        "tables": table_reports,
        "findings": findings,
    }


def render_markdown_report(
    *,
    material_report: Mapping[str, Any] | None,
    rule_report: Mapping[str, Any] | None,
    meta: Mapping[str, Any] | None = None,
) -> str:
    """将体检与规则健康度结果渲染为脱敏 Markdown 报告。"""
    lines: list[str] = ["# LX0609 底表材料与规则健康度只读巡检报告", ""]
    if meta:
        meta_parts = [f"{k}={v}" for k, v in meta.items() if v is not None and v != ""]
        if meta_parts:
            lines.append("巡检范围：" + "，".join(meta_parts))
            lines.append("")

    if material_report:
        lines.append("## 一、底表材料体检")
        lines.append("")
        findings = material_report.get("findings") or []
        if not findings:
            lines.append("未检出空正文、无时间重复或缺失表异常。")
        else:
            lines.append("| 级别 | 异常类型 | 表名 | 脱敏病例 / 字段 |")
            lines.append("| --- | --- | --- | --- |")
            for f in findings:
                cases = f.get("cases") or []
                col = f.get("column")
                extra_parts = []
                if col:
                    extra_parts.append(f"列={col}")
                if cases:
                    extra_parts.append("病例=" + ", ".join(cases[:12]) + ("..." if len(cases) > 12 else ""))
                extra = "；".join(extra_parts) if extra_parts else "-"
                lines.append(f"| {f.get('severity')} | `{f.get('code')}` | `{f.get('table')}` | {extra} |")
        lines.append("")
        warn_tables = [t for t in (material_report.get("tables") or []) if t.get("warnings")]
        if warn_tables:
            lines.append("### 存在告警的底层表汇总")
            lines.append("")
            lines.append("| 表名 | 类型 | 行数 | 覆盖病例数 | 告警 |")
            lines.append("| --- | --- | --- | --- | --- |")
            for t in warn_tables:
                lines.append(
                    f"| `{t['table']}` | {t['kind']} | {t['row_count']} | {t['visit_count']} | {'; '.join(t['warnings'])} |"
                )
            lines.append("")

    if rule_report:
        lines.append("## 二、正式规则健康度巡检")
        lines.append("")
        st = rule_report.get("status_totals") or {}
        lines.append(
            f"正式规则 {rule_report.get('active_rule_count', 0)} 条"
            f"（占位 {rule_report.get('placeholder_rule_count', 0)} 条），"
            f"覆盖 {rule_report.get('total_visits', 0)} 份病例："
            f"确定问题 {st.get('non_compliant', 0)}，合规 {st.get('compliant', 0)}，"
            f"不适用 {st.get('not_applicable', 0)}，资料待核实 {st.get('data_gap', 0)}，"
            f"技术失败 {st.get('technical_error', 0)}。"
        )
        lines.append("")

        def _append_rule_table(title: str, rows: Sequence[Mapping[str, Any]], extra_key: str) -> None:
            lines.append(f"### {title}（{len(rows)} 条）")
            lines.append("")
            if not rows:
                lines.append("无。")
                lines.append("")
                return
            lines.append("| 规则编号 | 不合规 / 合规 / 待核 / 不适用 / 失败 | 关键说明 | 规则名称 |")
            lines.append("| --- | --- | --- | --- |")
            for r in rows:
                counts = f"{r['non_compliant']} / {r['compliant']} / {r['data_gap']} / {r['not_applicable']} / {r['technical_error']}"
                if extra_key == "dg":
                    extra = ", ".join(f"{k}:{v}" for k, v in (r.get("dg_reasons") or {}).items()) or "-"
                elif extra_key == "nc":
                    ratio = round(float(r.get("nc_ratio_of_effective") or 0) * 100, 1)
                    zero_tag = "（0 合规）" if r["compliant"] == 0 else ""
                    extra = f"有效命中率 {ratio}%{zero_tag}"
                elif extra_key == "te":
                    extra = ", ".join(f"{k}:{v}" for k, v in (r.get("te_reasons") or {}).items()) or "-"
                elif extra_key == "unstable":
                    extra = (
                        f"retry={r['retry_total']}, refine={r['refined_count']}, "
                        f"fb={r['fallback_count']}, max={r['max_latency_s']}s"
                    )
                else:
                    extra = "全部不适用（当前样本未实测）"
                lines.append(f"| `{r['rule_code']}` | {counts} | {extra} | {r['rule_name'][:48]} |")
            lines.append("")

        _append_rule_table("1. 技术失败规则", rule_report.get("technical_error_rules") or [], "te")
        _append_rule_table("2. 零有效判定规则（仅 data_gap / na）", rule_report.get("zero_effective_rules") or [], "dg")
        _append_rule_table("3. 高 data_gap 规则", rule_report.get("high_data_gap_rules") or [], "dg")
        _append_rule_table("4. 高命中率 / 0 合规口径复核榜", rule_report.get("high_non_compliant_rules") or [], "nc")
        _append_rule_table("5. 从未触发规则（全 not_applicable）", rule_report.get("never_triggered_rules") or [], "na")
        _append_rule_table("6. 高重试或高耗时规则", rule_report.get("unstable_or_slow_rules") or [], "unstable")

        mismatches = rule_report.get("case_accounting_mismatches") or []
        if mismatches:
            lines.append(f"### 7. 逐病例规则数核账异常（{len(mismatches)} 例）")
            lines.append("")
            for m in mismatches:
                lines.append(
                    f"- {m['case']}: 实存 {m['total_items']}（众数 {m['expected_items']}），重复规则={m['duplicate_rules']}"
                )
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _resolve_db_inputs(
    conn: Any,
    *,
    source_schema: str | None,
    pool_id: str | None,
    job_id: str | None,
    batch_1_only: bool,
) -> tuple[str | None, list[str], dict[str, str], str | None, list[dict[str, Any]]]:
    from sqlalchemy import text

    visit_ids: list[str] = []
    visit_label_map: dict[str, str] = {}
    resolved_schema = source_schema

    if pool_id:
        if not resolved_schema and pool_id.startswith("pdfset-"):
            candidate_schema = f"pdfmat_{pool_id.removeprefix('pdfset-')[:12]}"
            if _IDENT_RE.fullmatch(candidate_schema):
                exists = conn.execute(
                    text(
                        """
                        SELECT 1
                        FROM information_schema.schemata
                        WHERE schema_name = :s
                        """
                    ),
                    {"s": candidate_schema},
                ).scalar()
                if exists:
                    resolved_schema = candidate_schema

        batch_filter = "AND include_in_batch_1 = true" if batch_1_only else ""
        pool_items = conn.execute(
            text(
                f"""
                SELECT row_no, matched_visit_id
                FROM qc.manual_problem_sample_pool_items
                WHERE pool_id = :pid {batch_filter}
                ORDER BY row_no
                """
            ),
            {"pid": pool_id},
        ).mappings().all()
        for pi in pool_items:
            vid = str(pi.get("matched_visit_id") or "").strip()
            if vid:
                visit_ids.append(vid)
                visit_label_map[vid] = f"#{int(pi['row_no']):02d}"

    resolved_job_id = job_id
    job_items: list[dict[str, Any]] = []
    if not resolved_job_id:
        latest_job = conn.execute(
            text(
                """
                SELECT id
                FROM qc.custom_qc_batch_jobs
                WHERE job_kind = 'leaf'
                  AND status IN ('completed', 'failed')
                  AND items_json IS NOT NULL
                  AND total_records > 1
                ORDER BY created_at DESC
                LIMIT 1
                """
            )
        ).first()
        if latest_job:
            resolved_job_id = str(latest_job[0])

    if resolved_job_id:
        raw_items = conn.execute(
            text("SELECT items_json FROM qc.custom_qc_batch_jobs WHERE id = :jid"),
            {"jid": resolved_job_id},
        ).scalar()
        if raw_items:
            parsed = json.loads(raw_items)
            if isinstance(parsed, list):
                job_items = [x for x in parsed if isinstance(x, dict)]
                if not visit_ids:
                    visit_ids = sorted(
                        {str(x.get("visit_id") or "").strip() for x in job_items if x.get("visit_id")}
                    )

    return resolved_schema, visit_ids, visit_label_map, resolved_job_id, job_items


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="LX0609 底表材料体检与 52 条正式规则健康度只读巡检（零 PHI）。"
    )
    parser.add_argument("--schema", default="", help="目标材料 schema（如 pdfmat_... 或 cdm_prod）")
    parser.add_argument("--pool-id", default="", help="可选样本池 ID（自动映射脱敏 #行号与 schema）")
    parser.add_argument("--job-id", default="", help="可选批次任务 ID（省略时自动取最近多病例 leaf 任务）")
    parser.add_argument(
        "--all-pool-rows",
        action="store_true",
        help="传 --pool-id 时扫描样本池全部行（默认仅扫描 include_in_batch_1=true）",
    )
    parser.add_argument("--skip-materials", action="store_true", help="跳过底表材料体检")
    parser.add_argument("--skip-rules", action="store_true", help="跳过批次规则健康度统计")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--out", default="", help="可选输出文件路径")
    parser.add_argument(
        "--fail-on-critical",
        action="store_true",
        help="若检出孤立空正文、规则技术失败或病例规则核账异常，返回退出码 2",
    )
    args = parser.parse_args(argv)

    from app.database.connection import engine

    with engine.connect() as conn:
        resolved_schema, visit_ids, visit_label_map, resolved_job_id, job_items = _resolve_db_inputs(
            conn,
            source_schema=args.schema.strip() or None,
            pool_id=args.pool_id.strip() or None,
            job_id=args.job_id.strip() or None,
            batch_1_only=not args.all_pool_rows,
        )

        material_report = None
        if not args.skip_materials and resolved_schema:
            material_report = audit_material_tables(
                conn,
                source_schema=resolved_schema,
                visit_ids=visit_ids or None,
                visit_label_map=visit_label_map,
            )

    rule_report = None
    if not args.skip_rules and job_items:
        rule_report = analyze_batch_rule_health(
            job_items,
            visit_label_map=visit_label_map,
        )

    payload = {
        "meta": {
            "source_schema": resolved_schema,
            "pool_id": args.pool_id.strip() or None,
            "job_id": resolved_job_id,
        },
        "material_report": material_report,
        "rule_report": rule_report,
    }

    output_text = (
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if args.format == "json"
        else render_markdown_report(
            material_report=material_report,
            rule_report=rule_report,
            meta=payload["meta"],
        )
    )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output_text, encoding="utf-8")
    else:
        sys.stdout.write(output_text)

    if args.fail_on_critical:
        has_critical_material = bool(
            material_report
            and any(f.get("severity") == "critical" for f in material_report.get("findings") or [])
        )
        has_te = bool(rule_report and (rule_report.get("technical_error_rules") or []))
        has_mismatch = bool(rule_report and (rule_report.get("case_accounting_mismatches") or []))
        if has_critical_material or has_te or has_mismatch:
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

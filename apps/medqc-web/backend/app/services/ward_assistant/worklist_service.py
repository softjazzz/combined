"""AI 管床助手 V1.1 三类确定性工作清单引擎（0 LLM）。

1. 早查房清单（Morning Rounds）：覆盖全量授权在院患者（上限 200），支持按重要程度/床号/住院号排序与仅星标过滤；
   当 `signal_status == "unavailable"` 时返回 `blocked=True` 阻断空白列表，避免误判“无新动态”。
2. 值班交班清单（SBAR）：默认纳入 `is_starred OR shift_included`，按 `shift_sort_order` 排序；
   S/B/A 由确定性事实拼装，R 栏完全尊重医生手写 `shift_handover_note`（未填留空，绝不编造建议）。
3. 明日工作清单（Tomorrow Worklist）：聚合明日待办（及可选逾期/待回项），按 6 类事项分组输出。
三类清单均同时提供结构化 JSON 与适合复制/打印的 `plain_text`。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence

from .roster_aggregator import collect_ward_roster
from .state_store import (
    VALID_TODO_CATEGORIES,
    hospital_now,
    hospital_today,
    list_todos,
)

TODO_CATEGORY_META: tuple[tuple[str, str], ...] = (
    ("review", "复查评估"),
    ("pending_report", "待回报告"),
    ("consult", "会诊跟进"),
    ("pre_op", "术前准备"),
    ("discharge", "出院准备"),
    ("memo", "个人备忘"),
)
TODO_CATEGORY_LABELS: dict[str, str] = dict(TODO_CATEGORY_META)


def _bed_label(bed_no: str | None) -> str:
    clean = str(bed_no or "").strip()
    return f"{clean}床" if clean and not clean.endswith("床") else (clean or "床号未同步")


def _format_dynamics_brief(
    patient: Mapping[str, Any],
    *,
    metric_availability: Mapping[str, bool],
) -> str:
    parts: list[str] = []
    crit_val = patient.get("new_critical_count")
    if not metric_availability.get("new_critical") or crit_val is None:
        parts.append("危急值暂不可用")
    elif crit_val > 0:
        parts.append(f"危急值 {crit_val} 条")

    con_val = patient.get("new_consultation_count")
    if not metric_availability.get("new_consultation") or con_val is None:
        parts.append("会诊暂不可用")
    elif con_val > 0:
        parts.append(f"新会诊 {con_val} 条")

    rpt_val = patient.get("new_report_count")
    if not metric_availability.get("new_report") or rpt_val is None:
        parts.append("报告暂不可用")
    elif rpt_val > 0:
        parts.append(f"新报告 {rpt_val} 份")

    if patient.get("is_late_sync") and (patient.get("late_sync_count") or 0) > 0:
        parts.append(f"含迟到同步 {patient['late_sync_count']} 条")

    if not parts:
        return "窗口内暂无新增动态"
    return "；".join(parts)


def build_morning_worklist(
    *,
    engine: Any = None,
    actor: Mapping[str, Any],
    case_scope: Any,
    clinical_source_id: str,
    window: str = "24h",
    custom_since: str | None = None,
    sort: str = "priority",
    starred_only: bool = False,
    now: datetime | None = None,
    session: Any = None,
    roster_override: Mapping[str, Any] | None = None,
    todos_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """生成早查房清单（0 LLM）；全源不可用时返回 blocked=True 阻断假空白。"""
    roster = (
        dict(roster_override)
        if roster_override is not None
        else collect_ward_roster(
            engine=engine,
            actor=actor,
            case_scope=case_scope,
            clinical_source_id=clinical_source_id,
            window=window,
            custom_since=custom_since,
            sort=sort,
            filter_mode="starred" if starred_only else "all",
            now=now,
            session=session,
        )
    )
    generated_at = (now or hospital_now()).isoformat(timespec="seconds")
    signal_status = str(roster.get("signal_status") or "ok")
    unavailable_sources = list(roster.get("unavailable_sources") or [])
    metric_availability = dict(roster.get("metric_availability") or {})

    if signal_status == "unavailable":
        return {
            "worklist_type": "morning",
            "title": "早查房工作清单",
            "generated_at": generated_at,
            "scope_title": roster.get("scope_title") or "在院患者速览",
            "blocked": True,
            "block_reason": "临床动态数据源全部暂不可用，已阻断生成空白早查房清单，避免将缺失数据误判为无新动态",
            "signal_status": "unavailable",
            "unavailable_sources": unavailable_sources,
            "metric_availability": metric_availability,
            "truncated": bool(roster.get("truncated")),
            "total_authorized": int(roster.get("total_authorized") or 0),
            "cap": int(roster.get("cap") or 200),
            "items": [],
            "total_count": 0,
            "plain_text": "",
        }

    actor_id = str(actor["actor_id"])
    actor_inst = str(actor.get("institute_id") or "")
    todos_payload = (
        dict(todos_override)
        if todos_override is not None
        else list_todos(
            actor_id=actor_id,
            institute_id=actor_inst if not actor.get("is_global_institute") else None,
            clinical_source_id=clinical_source_id,
            today=(now.date() if isinstance(now, datetime) else hospital_today()),
            session=session,
        )
    )
    todos_by_case: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for td in todos_payload.get("items", []):
        if td.get("status") in {"open", "deferred"} and td.get("bucket") in {"overdue", "today"}:
            tri = (td["institute_id"], td["patient_id"], td["visit_id"])
            todos_by_case.setdefault(tri, []).append(td)

    raw_items = list(roster.get("items") or [])
    if starred_only:
        raw_items = [x for x in raw_items if x.get("is_starred")]

    items: list[dict[str, Any]] = []
    text_blocks: list[str] = [
        f"【早查房清单】{generated_at[:10]} · {roster.get('scope_title') or '在院患者速览'}（共 {len(raw_items)} 例）"
    ]
    if signal_status == "partial" and unavailable_sources:
        text_blocks.append(f"※ 数据完整度提示：以下来源暂不可用（{'、'.join(unavailable_sources)}），未计入新动态。")
    if roster.get("truncated"):
        text_blocks.append(
            f"※ 数量提示：授权在院共 {roster.get('total_authorized')} 例，已按上限 {roster.get('cap')} 例展示。"
        )
    text_blocks.append("")

    for idx, p in enumerate(raw_items, start=1):
        tri = (p["institute_id"], p["patient_id"], p["visit_id"])
        bed_str = _bed_label(p.get("bed_no"))
        days_parts: list[str] = []
        if p.get("admission_days") is not None:
            days_parts.append(f"住院第{p['admission_days']}天")
        if p.get("post_op_days") is not None:
            days_parts.append(f"术后第{p['post_op_days']}天")
        days_text = " / ".join(days_parts) if days_parts else "住院天数待同步"
        star_prefix = "[重点] " if p.get("is_starred") else ""
        diag = str(p.get("main_diagnosis") or "").strip() or "主诊断待核实"
        header = f"{idx}. {star_prefix}{bed_str} {p.get('name') or p['patient_id']}（{p.get('sex') or '-'} {p.get('age') or '-'}）| {days_text} | {diag}"

        dynamics_line = f"   新动态：{_format_dynamics_brief(p, metric_availability=metric_availability)}"
        case_todos = todos_by_case.get(tri, [])
        todo_texts = [
            f"{'[逾期]' if td.get('is_overdue') else ''}{td['content']}" for td in case_todos[:3]
        ]
        todo_line = f"   今日待办：{'；'.join(todo_texts)}" if todo_texts else "   今日待办：无"
        lines = [header, dynamics_line, todo_line]
        memo = str(p.get("personal_memo") or "").strip()
        if memo:
            lines.append(f"   个人备忘：{memo}")

        items.append(
            {
                "case_key": p["case_key"],
                "institute_id": p["institute_id"],
                "patient_id": p["patient_id"],
                "visit_id": p["visit_id"],
                "bed_no": p.get("bed_no") or "",
                "name": p.get("name") or "",
                "sex": p.get("sex") or "",
                "age": p.get("age") or "",
                "department": p.get("department") or "",
                "main_diagnosis": p.get("main_diagnosis") or "",
                "admission_days": p.get("admission_days"),
                "post_op_days": p.get("post_op_days"),
                "is_starred": bool(p.get("is_starred")),
                "new_report_count": p.get("new_report_count"),
                "new_consultation_count": p.get("new_consultation_count"),
                "new_critical_count": p.get("new_critical_count"),
                "is_late_sync": bool(p.get("is_late_sync")),
                "today_todos": [
                    {
                        "todo_id": td["todo_id"],
                        "content": td["content"],
                        "category": td["category"],
                        "is_overdue": td["is_overdue"],
                    }
                    for td in case_todos
                ],
                "personal_memo": memo,
                "lines": lines,
            }
        )
        text_blocks.extend(lines)
        text_blocks.append("")

    return {
        "worklist_type": "morning",
        "title": "早查房工作清单",
        "generated_at": generated_at,
        "scope_title": roster.get("scope_title") or "在院患者速览",
        "blocked": False,
        "block_reason": "",
        "signal_status": signal_status,
        "unavailable_sources": unavailable_sources,
        "metric_availability": metric_availability,
        "truncated": bool(roster.get("truncated")),
        "total_authorized": int(roster.get("total_authorized") or 0),
        "cap": int(roster.get("cap") or 200),
        "items": items,
        "total_count": len(items),
        "plain_text": "\n".join(text_blocks).strip(),
    }


def build_sbar_worklist(
    *,
    engine: Any = None,
    actor: Mapping[str, Any],
    case_scope: Any,
    clinical_source_id: str,
    window: str = "24h",
    custom_since: str | None = None,
    include_all_starred: bool = True,
    now: datetime | None = None,
    session: Any = None,
    roster_override: Mapping[str, Any] | None = None,
    todos_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """生成值班交班清单（SBAR，0 LLM）。R 栏严格使用医生手写 shift_handover_note，绝不编造。"""
    roster = (
        dict(roster_override)
        if roster_override is not None
        else collect_ward_roster(
            engine=engine,
            actor=actor,
            case_scope=case_scope,
            clinical_source_id=clinical_source_id,
            window=window,
            custom_since=custom_since,
            sort="priority",
            filter_mode="all",
            now=now,
            session=session,
        )
    )
    generated_at = (now or hospital_now()).isoformat(timespec="seconds")
    signal_status = str(roster.get("signal_status") or "ok")
    unavailable_sources = list(roster.get("unavailable_sources") or [])
    metric_availability = dict(roster.get("metric_availability") or {})

    actor_id = str(actor["actor_id"])
    actor_inst = str(actor.get("institute_id") or "")
    todos_payload = (
        dict(todos_override)
        if todos_override is not None
        else list_todos(
            actor_id=actor_id,
            institute_id=actor_inst if not actor.get("is_global_institute") else None,
            clinical_source_id=clinical_source_id,
            today=(now.date() if isinstance(now, datetime) else hospital_today()),
            session=session,
        )
    )
    active_todos_by_case: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for td in todos_payload.get("items", []):
        if td.get("status") in {"open", "deferred"}:
            tri = (td["institute_id"], td["patient_id"], td["visit_id"])
            active_todos_by_case.setdefault(tri, []).append(td)

    all_patients = list(roster.get("items") or [])
    selected = [
        p
        for p in all_patients
        if p.get("shift_included") or (include_all_starred and p.get("is_starred"))
    ]
    selected.sort(
        key=lambda x: (
            int(x.get("shift_sort_order", 1000)),
            -int(x.get("importance_score", 0)),
            x.get("bed_no") or "ZZZ",
            x["patient_id"],
        )
    )

    items: list[dict[str, Any]] = []
    text_lines: list[str] = [
        f"【值班交班清单（SBAR）】{generated_at[:10]} · 共 {len(selected)} 例"
    ]
    if signal_status != "ok" and unavailable_sources:
        text_lines.append(f"※ 数据完整度提示：以下来源暂不可用（{'、'.join(unavailable_sources)}）。")
    text_lines.append("")

    for idx, p in enumerate(selected, start=1):
        tri = (p["institute_id"], p["patient_id"], p["visit_id"])
        bed_str = _bed_label(p.get("bed_no"))
        days_parts: list[str] = []
        if p.get("admission_days") is not None:
            days_parts.append(f"住院第{p['admission_days']}天")
        if p.get("post_op_days") is not None:
            days_parts.append(f"术后第{p['post_op_days']}天")
        diag = str(p.get("main_diagnosis") or "").strip() or "诊断待核实"
        s_text = f"{bed_str} {p.get('name') or p['patient_id']}（{p.get('sex') or '-'} {p.get('age') or '-'}），{diag}" + (
            f"，{'、'.join(days_parts)}" if days_parts else ""
        )

        b_parts: list[str] = []
        if p.get("department"):
            b_parts.append(f"科室：{p['department']}")
        if p.get("admission_datetime"):
            b_parts.append(f"入院：{str(p['admission_datetime'])[:10]}")
        if p.get("is_starred"):
            b_parts.append("重点关注患者")
        if p.get("personal_memo"):
            b_parts.append(f"备忘：{p['personal_memo']}")
        b_text = "；".join(b_parts) if b_parts else "无额外背景备注"

        a_parts = [_format_dynamics_brief(p, metric_availability=metric_availability)]
        case_todos = active_todos_by_case.get(tri, [])
        if case_todos:
            a_parts.append(
                "未完成待办：" + "；".join(td["content"] for td in case_todos[:3])
            )
        a_text = "；".join(a_parts)

        # R 栏完全尊重医生手写，未填留空
        r_text = str(p.get("shift_handover_note") or "")

        items.append(
            {
                "case_key": p["case_key"],
                "institute_id": p["institute_id"],
                "patient_id": p["patient_id"],
                "visit_id": p["visit_id"],
                "bed_no": p.get("bed_no") or "",
                "name": p.get("name") or "",
                "department": p.get("department") or "",
                "main_diagnosis": p.get("main_diagnosis") or "",
                "admission_days": p.get("admission_days"),
                "post_op_days": p.get("post_op_days"),
                "is_starred": bool(p.get("is_starred")),
                "shift_included": bool(p.get("shift_included")),
                "shift_sort_order": int(p.get("shift_sort_order", 1000)),
                "situation": s_text,
                "background": b_text,
                "assessment": a_text,
                "recommendation": r_text,
            }
        )
        text_lines.append(f"{idx}. {bed_str} {p.get('name') or p['patient_id']}")
        text_lines.append(f"   S（现状）：{s_text}")
        text_lines.append(f"   B（背景）：{b_text}")
        text_lines.append(f"   A（评估）：{a_text}")
        text_lines.append(f"   R（交班建议）：{r_text if r_text else '（待值班/管床医生填写）'}")
        text_lines.append("")

    candidates = [
        {
            "case_key": p["case_key"],
            "institute_id": p["institute_id"],
            "patient_id": p["patient_id"],
            "visit_id": p["visit_id"],
            "bed_no": p.get("bed_no") or "",
            "name": p.get("name") or "",
            "department": p.get("department") or "",
            "is_starred": bool(p.get("is_starred")),
            "shift_included": bool(p.get("shift_included")),
            "shift_sort_order": int(p.get("shift_sort_order", 1000)),
        }
        for p in all_patients
    ]

    return {
        "worklist_type": "sbar",
        "title": "值班交班清单（SBAR）",
        "generated_at": generated_at,
        "scope_title": roster.get("scope_title") or "在院患者速览",
        "signal_status": signal_status,
        "unavailable_sources": unavailable_sources,
        "metric_availability": metric_availability,
        "items": items,
        "total_count": len(items),
        "candidates": candidates,
        "plain_text": "\n".join(text_lines).strip(),
    }


def build_tomorrow_worklist(
    *,
    engine: Any = None,
    actor: Mapping[str, Any],
    case_scope: Any,
    clinical_source_id: str,
    target_date: date | str | None = None,
    categories: Sequence[str] | None = None,
    include_overdue: bool = True,
    now: datetime | None = None,
    session: Any = None,
    roster_override: Mapping[str, Any] | None = None,
    todos_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """生成明日工作清单（0 LLM），按 6 类事项分组输出。"""
    ref_now = now or hospital_now()
    ref_today = ref_now.date()
    if target_date is None or (isinstance(target_date, str) and not target_date.strip()):
        tgt_date = ref_today + timedelta(days=1)
    elif isinstance(target_date, date):
        tgt_date = target_date
    else:
        tgt_date = date.fromisoformat(str(target_date).strip()[:10])

    selected_cats = (
        [c for c in categories if c in VALID_TODO_CATEGORIES]
        if categories
        else [k for k, _ in TODO_CATEGORY_META]
    )
    selected_cat_set = set(selected_cats)

    actor_id = str(actor["actor_id"])
    actor_inst = str(actor.get("institute_id") or "")
    todos_payload = (
        dict(todos_override)
        if todos_override is not None
        else list_todos(
            actor_id=actor_id,
            institute_id=actor_inst if not actor.get("is_global_institute") else None,
            clinical_source_id=clinical_source_id,
            today=ref_today,
            session=session,
        )
    )
    roster = (
        dict(roster_override)
        if roster_override is not None
        else collect_ward_roster(
            engine=engine,
            actor=actor,
            case_scope=case_scope,
            clinical_source_id=clinical_source_id,
            window="24h",
            sort="bed",
            now=now,
            session=session,
        )
    )
    patient_lookup = {
        (p["institute_id"], p["patient_id"], p["visit_id"]): p
        for p in roster.get("items", [])
    }

    grouped: dict[str, list[dict[str, Any]]] = {k: [] for k, _ in TODO_CATEGORY_META}
    tgt_iso = tgt_date.isoformat()
    for td in todos_payload.get("items", []):
        if td.get("status") not in {"open", "deferred"}:
            continue
        if td.get("category") not in selected_cat_set:
            continue
        due_str = str(td.get("due_date") or "")[:10]
        is_target = due_str == tgt_iso
        is_overdue_item = include_overdue and bool(td.get("is_overdue"))
        if not (is_target or is_overdue_item):
            continue
        tri = (td["institute_id"], td["patient_id"], td["visit_id"])
        p = patient_lookup.get(tri, {})
        enriched = {
            **td,
            "bed_no": p.get("bed_no") or "",
            "patient_name": p.get("name") or "",
            "inpat_no": p.get("inpat_no") or "",
            "department": p.get("department") or "",
            "category_label": TODO_CATEGORY_LABELS.get(td["category"], td["category"]),
        }
        grouped[td["category"]].append(enriched)

    groups_out: list[dict[str, Any]] = []
    total_count = 0
    text_lines: list[str] = [f"【明日工作清单】目标日期：{tgt_iso}"]
    text_lines.append("")

    for cat_key, cat_label in TODO_CATEGORY_META:
        if cat_key not in selected_cat_set:
            continue
        cat_items = grouped[cat_key]
        total_count += len(cat_items)
        groups_out.append(
            {
                "category": cat_key,
                "label": cat_label,
                "count": len(cat_items),
                "items": cat_items,
            }
        )
        if cat_items:
            text_lines.append(f"■ {cat_label}（{len(cat_items)} 项）")
            for idx, item in enumerate(cat_items, start=1):
                bed_str = _bed_label(item.get("bed_no"))
                pname = item.get("patient_name") or item["patient_id"]
                overdue_tag = "[逾期顺延] " if item.get("is_overdue") else ""
                text_lines.append(f"  {idx}. {overdue_tag}{bed_str} {pname}：{item['content']}")
            text_lines.append("")

    if total_count == 0:
        text_lines.append("暂无已排期的明日工作事项。")

    return {
        "worklist_type": "tomorrow",
        "title": "明日工作清单",
        "generated_at": ref_now.isoformat(timespec="seconds"),
        "target_date": tgt_iso,
        "total_count": total_count,
        "groups": groups_out,
        "plain_text": "\n".join(text_lines).strip(),
    }


__all__ = [
    "TODO_CATEGORY_LABELS",
    "TODO_CATEGORY_META",
    "build_morning_worklist",
    "build_sbar_worklist",
    "build_tomorrow_worklist",
]

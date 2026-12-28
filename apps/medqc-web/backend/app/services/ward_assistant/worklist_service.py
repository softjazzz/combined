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
import hashlib
import re
from typing import Any, Mapping, Sequence

from sqlalchemy import text as sql_text

from ..clinical_read import clinical_read_schema
from . import roster_aggregator as _roster_mod
from .access import build_case_authorizer
from .roster_aggregator import (
    MAX_ROSTER_CAP,
    UNCONFIRMED_MAIN_DIAGNOSIS_LABEL,
    _TRI_KEY_CHUNK_SIZE,
    _active_clinical_engine,
    _build_tri_key_where,
    _inactive_filter_clauses,
    _probe_readable_columns,
    _table_sql,
    collect_ward_patients_by_refs,
    collect_ward_roster,
    parse_time,
)
from .state_store import (
    VALID_TODO_CATEGORIES,
    hospital_now,
    hospital_today,
    list_todos,
)

_PLAN_LINE_SPLIT_RE = re.compile(r"[\r\n]+|(?<=[。；;])")
_PLAN_SECTION_HEADER_RE = re.compile(
    r"(?:诊疗计划|下一步(?:诊疗|处理|治疗)?(?:计划|方案|意见)?|处理意见|查房意见|治疗计划|后续计划)[：:\s]*(.+)"
)
_PLAN_LEADING_HEADER_RE = re.compile(
    r"^(?:诊疗计划|下一步(?:诊疗|处理|治疗)?(?:计划|方案|意见)?|处理意见|查房意见|治疗计划|后续计划)\s*[：:]\s*"
)
_PLAN_LIST_INDEX_PREFIX_RE = re.compile(
    r"^(?:"
    r"[\(（]\s*\d{1,2}\s*[\)）]"
    r"|\d{1,2}\s*[、\)）]"
    r"|\d{1,2}\s*[.．](?!\d)"
    r"|[一二三四五六七八九十]{1,2}\s*[、.．\)）]"
    r"|[-•·●▪]\s*"
    r")\s*"
)
_CANDIDATE_PREFIX_RE = re.compile(r"^(?:排期医嘱|待回检验报告|待回检查报告|待回病理报告|待完成会诊)\s*[：:]\s*")
_PLAN_TOMORROW_CUE_RE = re.compile(
    r"(?:明日|明天|明晨|明早|次日|后天|后日|大后天|大后日|\d+|[一二两三四五六七八九十]{1,3}\s*[天日周]|"
    r"复查|完善|预约|择期|拟行|拟于|术前|备血|禁食|会诊|出院前|随访|待回|追踪)"
)
_PLAN_RELATIVE_DATE_RE = re.compile(
    r"(?P<weeks>\d+|[一二两三四五六七八九十]{1,3})\s*(?:个)?(?:周|星期|礼拜)(?:后|之后|以后)|"
    r"(?P<days>\d+|[一二两三四五六七八九十]{1,3})\s*[天日](?:后|之后|以后)|"
    r"(?P<d3>大后天|大后日)|"
    r"(?P<d2>后天|后日)|"
    r"(?P<d1>明日|明天|明晨|明早|次日)|"
    r"(?P<d0>今日|今天|今晚|今晨|今夜|当天|当日|即刻|立即)"
)
_PLAN_EXPLICIT_YMD_RE = re.compile(
    r"(?<!\d)(?P<y>(?:19|20)\d{2})[-/.年](?P<m>1[0-2]|0?[1-9])[-/.月](?P<d>[12]\d|3[01]|0?[1-9])日?(?!\d)"
)
_PLAN_EXPLICIT_MD_RE = re.compile(r"(?<!\d)(?P<m>1[0-2]|0?[1-9])月(?P<d>[12]\d|3[01]|0?[1-9])日")
_CN_SMALL_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_PRE_OP_CUE_RE = re.compile(r"(?:手术|术前|备血|禁食|备皮|麻醉|拟行|择期)")
_CONSULT_CUE_RE = re.compile(r"(?:会诊)")
_DISCHARGE_CUE_RE = re.compile(r"(?:出院|带药|随访|结账)")
_PENDING_REPORT_CUE_RE = re.compile(r"(?:待回|待出|结果回报|追踪.*结果|复查结果)")
_SCHEDULED_ORDER_CUE_RE = re.compile(
    r"(?:手术|术前|备血|备皮|麻醉|拟行|预约|会诊|CT|MRI|磁共振|彩超|超声|心超|胃镜|肠镜|支气管镜|穿刺|造影|复查)"
)
_DONE_ORDER_STATUS_TOKENS = ("完成", "已完成", "已执行", "已停止", "停止", "停用", "已停用", "终止", "已终止", "取消", "已取消", "撤销", "已撤销", "作废", "已作废")
_REPORT_DONE_STATUS_TOKENS = ("已报告", "已审核", "已发布", "完成", "已完成", "取消", "已取消", "撤销", "已撤销", "作废", "已作废")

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
    if crit_val is None or (not metric_availability.get("new_critical") and crit_val <= 0):
        parts.append("危急值暂不可用")
    elif crit_val > 0:
        parts.append(f"危急值 {crit_val} 条")

    con_val = patient.get("new_consultation_count")
    if con_val is None or (not metric_availability.get("new_consultation") and con_val <= 0):
        parts.append("会诊暂不可用")
    elif con_val > 0:
        parts.append(f"新会诊 {con_val} 条")

    rpt_val = patient.get("new_report_count")
    if rpt_val is None or (not metric_availability.get("new_report") and rpt_val <= 0):
        parts.append("报告暂不可用")
    elif rpt_val > 0:
        parts.append(f"新报告 {rpt_val} 份")

    if patient.get("is_late_sync") and (patient.get("late_sync_count") or 0) > 0:
        parts.append(f"含迟到同步 {patient['late_sync_count']} 条")

    if not parts:
        return "窗口内暂无新增动态"
    return "；".join(parts)


def _filter_todos_by_scope(
    todos_payload: Mapping[str, Any],
    *,
    case_scope: Any,
    actor: Mapping[str, Any],
    engine: Any = None,
) -> list[dict[str, Any]]:
    items = list(todos_payload.get("items") or [])
    if case_scope is None and actor.get("is_global_institute"):
        return items
    authorizer = build_case_authorizer(
        case_scope=case_scope,
        actor=actor,
        engine=engine,
    )
    return [
        td
        for td in items
        if authorizer(
            str(td.get("institute_id") or ""),
            str(td.get("patient_id") or ""),
            str(td.get("visit_id") or ""),
        )
    ]


def _classify_candidate_category(text_val: str, default: str = "review") -> str:
    if _PRE_OP_CUE_RE.search(text_val):
        return "pre_op"
    if _CONSULT_CUE_RE.search(text_val):
        return "consult"
    if _DISCHARGE_CUE_RE.search(text_val):
        return "discharge"
    if _PENDING_REPORT_CUE_RE.search(text_val):
        return "pending_report"
    return default


def _candidate_id(
    tri: tuple[str, str, str],
    source_type: str,
    category: str,
    content: str,
    ref_id: str = "",
    target_date_iso: str = "",
) -> str:
    key = (
        f"{tri[0]}|{tri[1]}|{tri[2]}|{source_type}|{category}|"
        f"{content.strip()}|{ref_id.strip()}|{target_date_iso.strip()}"
    )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _parse_small_cn_int(raw: str) -> int | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        tens = 1 if not parts[0] else _CN_SMALL_DIGITS.get(parts[0])
        ones = 0 if not parts[1] else _CN_SMALL_DIGITS.get(parts[1])
        if tens is not None and ones is not None:
            return tens * 10 + ones
        return None
    return _CN_SMALL_DIGITS.get(s)


def _resolve_plan_clause_date(clause: str, *, anchor_date: date | None) -> date | None:
    """以文书/医嘱事实日期为锚点解析计划语句对应的目标日期；缺锚点或无明确时间词返回 None。"""
    if anchor_date is None:
        return None
    text_val = str(clause or "").strip()
    if not text_val:
        return None
    m_rel = _PLAN_RELATIVE_DATE_RE.search(text_val)
    if m_rel:
        if m_rel.group("d0"):
            return anchor_date
        if m_rel.group("d1"):
            return anchor_date + timedelta(days=1)
        if m_rel.group("d2"):
            return anchor_date + timedelta(days=2)
        if m_rel.group("d3"):
            return anchor_date + timedelta(days=3)
        if m_rel.group("days"):
            n = _parse_small_cn_int(m_rel.group("days"))
            if n is not None and 0 <= n <= 30:
                return anchor_date + timedelta(days=n)
        if m_rel.group("weeks"):
            w = _parse_small_cn_int(m_rel.group("weeks"))
            if w is not None and 1 <= w <= 4:
                return anchor_date + timedelta(days=w * 7)
    m_ymd = _PLAN_EXPLICIT_YMD_RE.search(text_val)
    if m_ymd:
        try:
            return date(int(m_ymd.group("y")), int(m_ymd.group("m")), int(m_ymd.group("d")))
        except ValueError:
            return None
    m_md = _PLAN_EXPLICIT_MD_RE.search(text_val)
    if m_md:
        try:
            cand = date(anchor_date.year, int(m_md.group("m")), int(m_md.group("d")))
            if (cand - anchor_date).days < -180:
                cand = date(anchor_date.year + 1, cand.month, cand.day)
            return cand
        except ValueError:
            return None
    return None


def _clean_plan_clause(raw: str) -> str:
    s = str(raw or "").strip(" \t\u3000")
    s = _PLAN_LEADING_HEADER_RE.sub("", s).strip(" \t\u3000")
    # 仅剥离明确列表项目序号（如 "1. "、"2、"、"（1）"、"- "），绝不误删 "4月5日"/"2026-04-05"/"2天后" 开头数字
    while True:
        next_s = _PLAN_LIST_INDEX_PREFIX_RE.sub("", s, count=1).strip(" \t\u3000")
        if next_s == s:
            break
        s = next_s
    s = s.rstrip("。；;，,！!？? \t\u3000")
    return s.strip()


def _normalize_candidate_compare_key(text_val: str) -> str:
    s = str(text_val or "").strip()
    s = _PLAN_LEADING_HEADER_RE.sub("", s)
    s = _CANDIDATE_PREFIX_RE.sub("", s)
    s = re.sub(r"[\s\u3000。；;，,！!？?:：]+", "", s)
    return s.lower()


def _extract_course_plan_clauses(text_val: str) -> list[str]:
    cleaned = str(text_val or "").strip()
    if not cleaned:
        return []
    clauses: list[str] = []
    # 1. 优先提取显式「诊疗计划/下一步/查房意见」段落后的内容（统一剥离标题前缀）
    for m in _PLAN_SECTION_HEADER_RE.finditer(cleaned):
        tail = m.group(1).strip()
        for part in _PLAN_LINE_SPLIT_RE.split(tail):
            s = _clean_plan_clause(part)
            if 3 <= len(s) <= 120 and _PLAN_TOMORROW_CUE_RE.search(s):
                clauses.append(s)
    # 2. 同时捕获文中显式含相对/明确日期词的独立语句（同样剥离标题前缀后与步骤1统一去重）
    for part in _PLAN_LINE_SPLIT_RE.split(cleaned):
        s = _clean_plan_clause(part)
        if 3 <= len(s) <= 120 and (
            _PLAN_RELATIVE_DATE_RE.search(s)
            or _PLAN_EXPLICIT_YMD_RE.search(s)
            or _PLAN_EXPLICIT_MD_RE.search(s)
        ):
            clauses.append(s)
    deduped: list[str] = []
    seen: set[str] = set()
    for c in clauses:
        norm = _normalize_candidate_compare_key(c)
        if norm and norm not in seen:
            seen.add(norm)
            deduped.append(c)
    return deduped[:5]


def _collect_tomorrow_candidates(
    *,
    engine: Any,
    patients: Sequence[Mapping[str, Any]],
    tgt_date: date,
    ref_now: datetime,
    selected_cat_set: set[str],
    confirmed_todos: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """基于可证临床事实确定性汇总明日工作候选事项（0 LLM，与医生已确认待办严格分离并去重）。"""
    active_engine = _active_clinical_engine(engine)
    if active_engine is None or not patients:
        return []

    patient_lookup = {
        (p["institute_id"], p["patient_id"], p["visit_id"]): p
        for p in patients
    }
    cases = list(patient_lookup.keys())
    is_pg = getattr(getattr(active_engine, "dialect", None), "name", "") == "postgresql"
    schema = clinical_read_schema()
    tgt_iso = tgt_date.isoformat()
    now_naive = ref_now.replace(tzinfo=None, microsecond=0)
    course_since = now_naive - timedelta(hours=72)
    order_since = now_naive - timedelta(days=7)
    path_since = now_naive - timedelta(days=14)

    # 已确认加入待办的去重集合（严格结合住院三键、来源事件、事项内容及目标日期）：
    # - 精确来源（source_ref_hash）在同住院+同目标日期下保持幂等；
    # - 正文兜底去重限定同住院+同目标日期（due_date == tgt_iso），前一天已完成/未完成的同类事项绝不阻断次日新增
    confirmed_hashes: set[tuple[tuple[str, str, str], str, str]] = set()
    confirmed_contents: set[tuple[tuple[str, str, str], str, str]] = set()
    for td in confirmed_todos:
        if td.get("status") == "archived":
            continue
        tri = (
            str(td.get("institute_id") or "").strip(),
            str(td.get("patient_id") or "").strip(),
            str(td.get("visit_id") or "").strip(),
        )
        due_str = str(td.get("due_date") or "").strip()[:10]
        ref_h = str(td.get("source_ref_hash") or "").strip()
        if ref_h:
            confirmed_hashes.add((tri, due_str, ref_h))
        norm_c = _normalize_candidate_compare_key(str(td.get("content") or ""))
        if norm_c and due_str:
            confirmed_contents.add((tri, due_str, norm_c))

    raw_candidates: list[dict[str, Any]] = []
    seen_keys: set[tuple[tuple[str, str, str], str, str]] = set()

    def _add_candidate(
        tri: tuple[str, str, str],
        *,
        category: str,
        source_type: str,
        content: str,
        evidence_label: str,
        evidence_time: datetime | None,
        source_table: str,
        source_ref_id: str = "",
    ) -> None:
        if category not in selected_cat_set:
            return
        clean_content = str(content or "").strip()
        if not clean_content:
            return
        norm_content = _normalize_candidate_compare_key(clean_content)
        cand_id = _candidate_id(
            tri, source_type, category, clean_content, source_ref_id, tgt_iso
        )
        if (
            (tri, tgt_iso, cand_id) in confirmed_hashes
            or (tri, tgt_iso, norm_content) in confirmed_contents
        ):
            return
        dedup_key = (tri, category, norm_content)
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        p = patient_lookup.get(tri, {})
        raw_candidates.append(
            {
                "candidate_id": cand_id,
                "source_ref_hash": cand_id,
                "institute_id": tri[0],
                "patient_id": tri[1],
                "visit_id": tri[2],
                "bed_no": p.get("bed_no") or "",
                "patient_name": p.get("name") or "",
                "inpat_no": p.get("inpat_no") or "",
                "department": p.get("department") or "",
                "category": category,
                "category_label": TODO_CATEGORY_LABELS.get(category, category),
                "source_type": source_type,
                "content": clean_content,
                "evidence_label": evidence_label,
                "evidence_time": evidence_time.isoformat(timespec="seconds") if evidence_time else None,
                "source_table": source_table,
                "source_ref_id": source_ref_id,
                "suggested_due_date": tgt_iso,
                "is_candidate": True,
            }
        )

    try:
        with active_engine.connect() as conn:
            # 1. 最新病程 / 上级查房 / 首次病程中的明日计划未落实项
            for tbl, label, time_cols, text_cols in (
                (
                    "daily_course_record",
                    "日常病程记录",
                    ("record_datetime", "submit_datetime", "update_time"),
                    ("record_content",),
                ),
                (
                    "senior_course_record",
                    "上级医师查房记录",
                    ("seniorphy_sign_datetime", "physician_sign_datetime", "submit_datetime", "update_time"),
                    ("record_content",),
                ),
                (
                    "first_course_record",
                    "首次病程记录",
                    ("record_datetime", "submit_datetime", "update_time"),
                    ("treatment_plan", "record_content"),
                ),
            ):
                avail = _probe_readable_columns(
                    conn,
                    is_pg=is_pg,
                    schema=schema,
                    table_name=tbl,
                    candidate_columns=(
                        "institute_id",
                        "patient_id",
                        "visit_id",
                        "document_id",
                        "document_title",
                        *time_cols,
                        *text_cols,
                        "document_status",
                        "status",
                    ),
                )
                if not avail or not {"institute_id", "patient_id", "visit_id"}.issubset(avail):
                    continue
                usable_texts = [c for c in text_cols if c in avail]
                if not usable_texts:
                    continue
                table_sql = _table_sql(tbl, is_pg=is_pg)
                inactive = _inactive_filter_clauses(avail)
                for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                    chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                    tri_sql, tri_params = _build_tri_key_where(chunk)
                    where_sql = " AND ".join([tri_sql, *inactive])
                    rows = conn.execute(
                        sql_text(f"SELECT {', '.join(avail)} FROM {table_sql} WHERE {where_sql}"),
                        tri_params,
                    ).mappings().all()
                    for row in rows:
                        tri = (
                            str(row.get("institute_id") or "").strip(),
                            str(row.get("patient_id") or "").strip(),
                            str(row.get("visit_id") or "").strip(),
                        )
                        if tri not in patient_lookup:
                            continue
                        ev_dt = next(
                            (parse_time(row.get(c)) for c in time_cols if c in avail and parse_time(row.get(c)) is not None),
                            None,
                        )
                        # 缺可靠文书事实日期锚点时，不自动按“明日”排期
                        if ev_dt is None or ev_dt < course_since or ev_dt > now_naive:
                            continue
                        doc_title = str(row.get("document_title") or "").strip() or label
                        doc_id = str(row.get("document_id") or "").strip()
                        ev_str = ev_dt.strftime("%m-%d %H:%M")
                        combined_text = "\n".join(
                            str(row.get(c) or "").strip()
                            for c in usable_texts
                            if str(row.get(c) or "").strip()
                        )
                        for clause in _extract_course_plan_clauses(combined_text):
                            resolved_due = _resolve_plan_clause_date(
                                clause, anchor_date=ev_dt.date()
                            )
                            if resolved_due != tgt_date:
                                continue
                            cat = _classify_candidate_category(clause, default="review")
                            _add_candidate(
                                tri,
                                category=cat,
                                source_type="course_plan",
                                content=clause,
                                evidence_label=f"{doc_title}（{ev_str}）",
                                evidence_time=ev_dt,
                                source_table=tbl,
                                source_ref_id=doc_id,
                            )

            # 2. 拟手术 / 排期非药品医嘱
            ord_avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="inpat_nondrug_order",
                candidate_columns=(
                    "institute_id",
                    "patient_id",
                    "visit_id",
                    "order_id",
                    "order_name",
                    "order_type",
                    "order_status",
                    "prescribed_datetime",
                    "planned_start_datetime",
                    "carried_datetime",
                    "canceled_datetime",
                    "record_content",
                ),
            )
            if ord_avail and {"institute_id", "patient_id", "visit_id"}.issubset(ord_avail):
                table_sql = _table_sql("inpat_nondrug_order", is_pg=is_pg)
                for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                    chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                    tri_sql, tri_params = _build_tri_key_where(chunk)
                    rows = conn.execute(
                        sql_text(f"SELECT {', '.join(ord_avail)} FROM {table_sql} WHERE {tri_sql}"),
                        tri_params,
                    ).mappings().all()
                    for row in rows:
                        tri = (
                            str(row.get("institute_id") or "").strip(),
                            str(row.get("patient_id") or "").strip(),
                            str(row.get("visit_id") or "").strip(),
                        )
                        if tri not in patient_lookup:
                            continue
                        status_txt = str(row.get("order_status") or "").strip()
                        if any(tok in status_txt for tok in _DONE_ORDER_STATUS_TOKENS):
                            continue
                        if row.get("canceled_datetime") or row.get("carried_datetime"):
                            continue
                        order_name = str(row.get("order_name") or row.get("record_content") or "").strip()
                        order_type = str(row.get("order_type") or "").strip()
                        if not order_name:
                            continue
                        plan_dt = parse_time(row.get("planned_start_datetime")) if "planned_start_datetime" in ord_avail else None
                        presc_dt = parse_time(row.get("prescribed_datetime")) if "prescribed_datetime" in ord_avail else None
                        if plan_dt is not None:
                            # 当天排期与明日排期严格分开，仅纳入目标日期 tgt_date 的排期医嘱
                            is_scheduled_for_target = plan_dt.date() == tgt_date
                        elif presc_dt is not None and presc_dt >= order_since:
                            resolved_ord_due = _resolve_plan_clause_date(
                                f"{order_type} {order_name}",
                                anchor_date=presc_dt.date(),
                            )
                            is_scheduled_for_target = bool(
                                _SCHEDULED_ORDER_CUE_RE.search(f"{order_type} {order_name}")
                                and resolved_ord_due == tgt_date
                            )
                        else:
                            is_scheduled_for_target = False
                        if not is_scheduled_for_target:
                            continue
                        cat = _classify_candidate_category(f"{order_type} {order_name}", default="review")
                        ev_dt = plan_dt or presc_dt
                        ev_str = ev_dt.strftime("%m-%d %H:%M") if ev_dt else "已排期"
                        _add_candidate(
                            tri,
                            category=cat,
                            source_type="scheduled_order",
                            content=f"排期医嘱：{order_name}",
                            evidence_label=f"非药品医嘱（{ev_str}）",
                            evidence_time=ev_dt,
                            source_table="inpat_nondrug_order",
                            source_ref_id=str(row.get("order_id") or "").strip(),
                        )

            # 3. 已开单待回报告（检验申请、检查申请、病理申请）
            # 3a. labtest_master vs labtest_item_report
            lab_m_avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="labtest_master",
                candidate_columns=(
                    "institute_id",
                    "patient_id",
                    "visit_id",
                    "test_id",
                    "labtest_subject",
                    "labtest_cause",
                    "request_datetime",
                    "report_datetime",
                    "labtest_result_status",
                ),
            )
            if lab_m_avail and {"institute_id", "patient_id", "visit_id", "test_id"}.issubset(lab_m_avail):
                reported_test_ids: set[tuple[str, str, str, str]] = set()
                lab_r_avail = _probe_readable_columns(
                    conn,
                    is_pg=is_pg,
                    schema=schema,
                    table_name="labtest_item_report",
                    candidate_columns=("institute_id", "patient_id", "visit_id", "test_id", "document_status", "report_status"),
                )
                if lab_r_avail and {"institute_id", "patient_id", "visit_id", "test_id"}.issubset(lab_r_avail):
                    r_table = _table_sql("labtest_item_report", is_pg=is_pg)
                    r_inactive = _inactive_filter_clauses(lab_r_avail)
                    for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                        chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                        tri_sql, tri_params = _build_tri_key_where(chunk)
                        w_sql = " AND ".join([tri_sql, *r_inactive])
                        for rrow in conn.execute(
                            sql_text(f"SELECT DISTINCT institute_id, patient_id, visit_id, test_id FROM {r_table} WHERE {w_sql}"),
                            tri_params,
                        ).mappings():
                            tid = str(rrow.get("test_id") or "").strip()
                            if tid:
                                reported_test_ids.add(
                                    (
                                        str(rrow.get("institute_id") or "").strip(),
                                        str(rrow.get("patient_id") or "").strip(),
                                        str(rrow.get("visit_id") or "").strip(),
                                        tid,
                                    )
                                )
                m_table = _table_sql("labtest_master", is_pg=is_pg)
                for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                    chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                    tri_sql, tri_params = _build_tri_key_where(chunk)
                    for row in conn.execute(
                        sql_text(f"SELECT {', '.join(lab_m_avail)} FROM {m_table} WHERE {tri_sql}"),
                        tri_params,
                    ).mappings():
                        tri = (
                            str(row.get("institute_id") or "").strip(),
                            str(row.get("patient_id") or "").strip(),
                            str(row.get("visit_id") or "").strip(),
                        )
                        tid = str(row.get("test_id") or "").strip()
                        if tri not in patient_lookup or not tid:
                            continue
                        if row.get("report_datetime") is not None and str(row.get("report_datetime")).strip():
                            continue
                        st_txt = str(row.get("labtest_result_status") or "").strip()
                        if any(tok in st_txt for tok in _REPORT_DONE_STATUS_TOKENS):
                            continue
                        if (*tri, tid) in reported_test_ids:
                            continue
                        req_dt = parse_time(row.get("request_datetime")) if "request_datetime" in lab_m_avail else None
                        if req_dt is not None and (req_dt < order_since or req_dt > now_naive):
                            continue
                        subj = str(row.get("labtest_subject") or row.get("labtest_cause") or "检验申请").strip()
                        ev_str = req_dt.strftime("%m-%d %H:%M") if req_dt else "待回报"
                        _add_candidate(
                            tri,
                            category="pending_report",
                            source_type="pending_lab_order",
                            content=f"待回检验报告：{subj}",
                            evidence_label=f"检验申请单（{ev_str}）",
                            evidence_time=req_dt,
                            source_table="labtest_master",
                            source_ref_id=tid,
                        )

            # 3b. exam_master vs exam_item_report
            exam_m_avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="exam_master",
                candidate_columns=(
                    "institute_id",
                    "patient_id",
                    "visit_id",
                    "exam_id",
                    "exam_type",
                    "exam_reason",
                    "request_time",
                    "report_time",
                    "report_status",
                ),
            )
            if exam_m_avail and {"institute_id", "patient_id", "visit_id", "exam_id"}.issubset(exam_m_avail):
                reported_exam_ids: set[tuple[str, str, str, str]] = set()
                exam_r_avail = _probe_readable_columns(
                    conn,
                    is_pg=is_pg,
                    schema=schema,
                    table_name="exam_item_report",
                    candidate_columns=("institute_id", "patient_id", "visit_id", "exam_id", "document_status"),
                )
                if exam_r_avail and {"institute_id", "patient_id", "visit_id", "exam_id"}.issubset(exam_r_avail):
                    r_table = _table_sql("exam_item_report", is_pg=is_pg)
                    r_inactive = _inactive_filter_clauses(exam_r_avail)
                    for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                        chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                        tri_sql, tri_params = _build_tri_key_where(chunk)
                        w_sql = " AND ".join([tri_sql, *r_inactive])
                        for rrow in conn.execute(
                            sql_text(f"SELECT DISTINCT institute_id, patient_id, visit_id, exam_id FROM {r_table} WHERE {w_sql}"),
                            tri_params,
                        ).mappings():
                            eid = str(rrow.get("exam_id") or "").strip()
                            if eid:
                                reported_exam_ids.add(
                                    (
                                        str(rrow.get("institute_id") or "").strip(),
                                        str(rrow.get("patient_id") or "").strip(),
                                        str(rrow.get("visit_id") or "").strip(),
                                        eid,
                                    )
                                )
                m_table = _table_sql("exam_master", is_pg=is_pg)
                for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                    chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                    tri_sql, tri_params = _build_tri_key_where(chunk)
                    for row in conn.execute(
                        sql_text(f"SELECT {', '.join(exam_m_avail)} FROM {m_table} WHERE {tri_sql}"),
                        tri_params,
                    ).mappings():
                        tri = (
                            str(row.get("institute_id") or "").strip(),
                            str(row.get("patient_id") or "").strip(),
                            str(row.get("visit_id") or "").strip(),
                        )
                        eid = str(row.get("exam_id") or "").strip()
                        if tri not in patient_lookup or not eid:
                            continue
                        if row.get("report_time") is not None and str(row.get("report_time")).strip():
                            continue
                        st_txt = str(row.get("report_status") or "").strip()
                        if any(tok in st_txt for tok in _REPORT_DONE_STATUS_TOKENS):
                            continue
                        if (*tri, eid) in reported_exam_ids:
                            continue
                        req_dt = parse_time(row.get("request_time")) if "request_time" in exam_m_avail else None
                        if req_dt is not None and (req_dt < order_since or req_dt > now_naive):
                            continue
                        subj = str(row.get("exam_type") or row.get("exam_reason") or "检查申请").strip()
                        ev_str = req_dt.strftime("%m-%d %H:%M") if req_dt else "待回报"
                        _add_candidate(
                            tri,
                            category="pending_report",
                            source_type="pending_exam_order",
                            content=f"待回检查报告：{subj}",
                            evidence_label=f"检查申请单（{ev_str}）",
                            evidence_time=req_dt,
                            source_table="exam_master",
                            source_ref_id=eid,
                        )

            # 3c. pathology_exam_master vs pathology_exam_report
            path_m_avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="pathology_exam_master",
                candidate_columns=(
                    "institute_id",
                    "patient_id",
                    "visit_id",
                    "pathology_exam_id",
                    "specimen_name",
                    "request_datetime",
                ),
            )
            if path_m_avail and {"institute_id", "patient_id", "visit_id", "pathology_exam_id"}.issubset(path_m_avail):
                reported_path_ids: set[tuple[str, str, str, str]] = set()
                path_r_avail = _probe_readable_columns(
                    conn,
                    is_pg=is_pg,
                    schema=schema,
                    table_name="pathology_exam_report",
                    candidate_columns=("institute_id", "patient_id", "visit_id", "pathology_exam_id", "report_status"),
                )
                if path_r_avail and {"institute_id", "patient_id", "visit_id", "pathology_exam_id"}.issubset(path_r_avail):
                    r_table = _table_sql("pathology_exam_report", is_pg=is_pg)
                    r_inactive = _inactive_filter_clauses(path_r_avail)
                    for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                        chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                        tri_sql, tri_params = _build_tri_key_where(chunk)
                        w_sql = " AND ".join([tri_sql, *r_inactive])
                        for rrow in conn.execute(
                            sql_text(f"SELECT DISTINCT institute_id, patient_id, visit_id, pathology_exam_id FROM {r_table} WHERE {w_sql}"),
                            tri_params,
                        ).mappings():
                            peid = str(rrow.get("pathology_exam_id") or "").strip()
                            if peid:
                                reported_path_ids.add(
                                    (
                                        str(rrow.get("institute_id") or "").strip(),
                                        str(rrow.get("patient_id") or "").strip(),
                                        str(rrow.get("visit_id") or "").strip(),
                                        peid,
                                    )
                                )
                m_table = _table_sql("pathology_exam_master", is_pg=is_pg)
                for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                    chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                    tri_sql, tri_params = _build_tri_key_where(chunk)
                    for row in conn.execute(
                        sql_text(f"SELECT {', '.join(path_m_avail)} FROM {m_table} WHERE {tri_sql}"),
                        tri_params,
                    ).mappings():
                        tri = (
                            str(row.get("institute_id") or "").strip(),
                            str(row.get("patient_id") or "").strip(),
                            str(row.get("visit_id") or "").strip(),
                        )
                        peid = str(row.get("pathology_exam_id") or "").strip()
                        if tri not in patient_lookup or not peid or (*tri, peid) in reported_path_ids:
                            continue
                        req_dt = parse_time(row.get("request_datetime")) if "request_datetime" in path_m_avail else None
                        if req_dt is not None and (req_dt < path_since or req_dt > now_naive):
                            continue
                        spec = str(row.get("specimen_name") or "病理标本").strip()
                        ev_str = req_dt.strftime("%m-%d %H:%M") if req_dt else "待回报"
                        _add_candidate(
                            tri,
                            category="pending_report",
                            source_type="pending_pathology_order",
                            content=f"待回病理报告：{spec}",
                            evidence_label=f"病理申请单（{ev_str}）",
                            evidence_time=req_dt,
                            source_table="pathology_exam_master",
                            source_ref_id=peid,
                        )

            # 4. 未结会诊（有申请时间但尚无会诊完成时间）
            con_avail = _probe_readable_columns(
                conn,
                is_pg=is_pg,
                schema=schema,
                table_name="consultation_record",
                candidate_columns=(
                    "institute_id",
                    "patient_id",
                    "visit_id",
                    "document_id",
                    "document_title",
                    "request_time",
                    "consultation_time",
                    "document_status",
                    "status",
                ),
            )
            if con_avail and {"institute_id", "patient_id", "visit_id", "request_time"}.issubset(con_avail):
                c_table = _table_sql("consultation_record", is_pg=is_pg)
                c_inactive = _inactive_filter_clauses(con_avail)
                for i in range(0, len(cases), _TRI_KEY_CHUNK_SIZE):
                    chunk = cases[i : i + _TRI_KEY_CHUNK_SIZE]
                    tri_sql, tri_params = _build_tri_key_where(chunk)
                    w_sql = " AND ".join([tri_sql, *c_inactive])
                    for row in conn.execute(
                        sql_text(f"SELECT {', '.join(con_avail)} FROM {c_table} WHERE {w_sql}"),
                        tri_params,
                    ).mappings():
                        tri = (
                            str(row.get("institute_id") or "").strip(),
                            str(row.get("patient_id") or "").strip(),
                            str(row.get("visit_id") or "").strip(),
                        )
                        if tri not in patient_lookup:
                            continue
                        req_raw = str(row.get("request_time") or "").strip()
                        if not req_raw:
                            continue
                        con_time = row.get("consultation_time") if "consultation_time" in con_avail else None
                        if con_time is not None and str(con_time).strip():
                            continue
                        req_dt = parse_time(req_raw)
                        if req_dt is not None and (req_dt < order_since or req_dt > now_naive):
                            continue
                        title = str(row.get("document_title") or "").strip() or "院内会诊"
                        ev_str = req_dt.strftime("%m-%d %H:%M") if req_dt else req_raw
                        _add_candidate(
                            tri,
                            category="consult",
                            source_type="open_consultation",
                            content=f"未结会诊跟进：{title}",
                            evidence_label=f"会诊申请（{ev_str}）",
                            evidence_time=req_dt,
                            source_table="consultation_record",
                            source_ref_id=str(row.get("document_id") or "").strip(),
                        )
    except Exception:
        return raw_candidates

    return raw_candidates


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
    roster_coverage_status = str(roster.get("roster_coverage_status") or "ok")
    roster_coverage_notice = str(roster.get("roster_coverage_notice") or "")

    if signal_status == "unavailable":
        block_reason = (
            roster_coverage_notice
            if roster_coverage_status == "registration_empty_with_admissions" and roster_coverage_notice
            else "临床动态数据源全部暂不可用，已阻断生成空白早查房清单，避免将缺失数据误判为无新动态"
        )
        return {
            "worklist_type": "morning",
            "title": "早查房工作清单",
            "generated_at": generated_at,
            "scope_title": roster.get("scope_title") or "在院患者速览",
            "blocked": True,
            "block_reason": block_reason,
            "signal_status": "unavailable",
            "unavailable_sources": unavailable_sources,
            "metric_availability": metric_availability,
            "truncated": bool(roster.get("truncated")),
            "total_authorized": int(roster.get("total_authorized") or 0),
            "cap": int(roster.get("cap") or MAX_ROSTER_CAP),
            "roster_coverage_status": roster_coverage_status,
            "roster_coverage_notice": roster_coverage_notice,
            "items": [],
            "total_count": 0,
            "plain_text": "",
        }

    actor_id = str(actor["actor_id"])
    actor_inst = str(actor.get("institute_id") or "")
    case_authorizer = build_case_authorizer(
        case_scope=case_scope, actor=actor, engine=engine
    )
    todos_payload = (
        dict(todos_override)
        if todos_override is not None
        else list_todos(
            actor_id=actor_id,
            institute_id=actor_inst if not actor.get("is_global_institute") else None,
            clinical_source_id=clinical_source_id,
            today=(now.date() if isinstance(now, datetime) else hospital_today()),
            case_authorizer=case_authorizer,
            session=session,
        )
    )
    authorized_todos = _filter_todos_by_scope(
        todos_payload, case_scope=case_scope, actor=actor, engine=engine
    )
    todos_by_case: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for td in authorized_todos:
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
        diag = str(p.get("main_diagnosis") or "").strip() or UNCONFIRMED_MAIN_DIAGNOSIS_LABEL
        header = f"{idx}. {star_prefix}{bed_str} {p.get('name') or p['patient_id']}（{p.get('sex') or '-'} {p.get('age') or '-'}）| {days_text} | {diag}"

        dynamics_line = f"   新动态：{_format_dynamics_brief(p, metric_availability=metric_availability)}"
        case_todos = todos_by_case.get(tri, [])
        todo_texts = [
            f"{'[逾期]' if td.get('is_overdue') else ''}{td['content']}" for td in case_todos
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
                "main_diagnosis_unconfirmed": bool(p.get("main_diagnosis_unconfirmed")),
                "admission_days": p.get("admission_days"),
                "post_op_days": p.get("post_op_days"),
                "is_starred": bool(p.get("is_starred")),
                "new_report_count": p.get("new_report_count"),
                "new_consultation_count": p.get("new_consultation_count"),
                "new_critical_count": p.get("new_critical_count"),
                "is_late_sync": bool(p.get("is_late_sync")),
                "today_todos": [
                    {
                        "todo_id": td.get("todo_id"),
                        "content": td.get("content", ""),
                        "category": td.get("category", "memo"),
                        "is_overdue": bool(td.get("is_overdue")),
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
        "cap": int(roster.get("cap") or MAX_ROSTER_CAP),
        "roster_coverage_status": roster_coverage_status,
        "roster_coverage_notice": roster_coverage_notice,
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
    roster_truncated = bool(roster.get("truncated"))
    total_authorized = int(roster.get("total_authorized") or len(roster.get("items") or []))
    cap_val = int(roster.get("cap") or MAX_ROSTER_CAP)
    roster_coverage_status = str(roster.get("roster_coverage_status") or "ok")
    roster_coverage_notice = str(roster.get("roster_coverage_notice") or "")

    actor_id = str(actor["actor_id"])
    actor_inst = str(actor.get("institute_id") or "")
    scope_inst = actor_inst if not actor.get("is_global_institute") else None
    case_authorizer = build_case_authorizer(
        case_scope=case_scope, actor=actor, engine=engine
    )
    todos_payload = (
        dict(todos_override)
        if todos_override is not None
        else list_todos(
            actor_id=actor_id,
            institute_id=scope_inst,
            clinical_source_id=clinical_source_id,
            today=(now.date() if isinstance(now, datetime) else hospital_today()),
            case_authorizer=case_authorizer,
            session=session,
        )
    )
    authorized_todos = _filter_todos_by_scope(
        todos_payload, case_scope=case_scope, actor=actor, engine=engine
    )
    active_todos_by_case: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for td in authorized_todos:
        if td.get("status") in {"open", "deferred"}:
            tri = (td["institute_id"], td["patient_id"], td["visit_id"])
            active_todos_by_case.setdefault(tri, []).append(td)

    all_patients = list(roster.get("items") or [])
    present_tris = {
        (p["institute_id"], p["patient_id"], p["visit_id"]) for p in all_patients
    }

    # 独立于首页 200 例截断：按已选集合补查落于前 200 名之外的授权交班/星标患者
    states_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        states_map = _roster_mod.load_patient_states_map(
            actor_id=actor_id,
            institute_id=scope_inst,
            clinical_source_id=clinical_source_id,
            session=session,
        )
    except RuntimeError:
        states_map = {}

    if states_map:
        wanted_tris = [
            tri
            for tri, st in states_map.items()
            if st.get("shift_included") or (include_all_starred and st.get("is_starred"))
        ]
        missing_tris = [tri for tri in wanted_tris if tri not in present_tris]
        if missing_tris:
            supplemented = collect_ward_patients_by_refs(
                engine=engine,
                actor=actor,
                case_scope=case_scope,
                clinical_source_id=clinical_source_id,
                case_refs=missing_tris,
                window=window,
                custom_since=custom_since,
                now=now,
                states_map=states_map,
                todos_payload={"items": authorized_todos},
                session=session,
            )
            for sp in supplemented:
                tri = (sp["institute_id"], sp["patient_id"], sp["visit_id"])
                if tri not in present_tris:
                    all_patients.append(sp)
                    present_tris.add(tri)
                    if (sp.get("new_report_count") or 0) > 0:
                        metric_availability["new_report"] = True
                    if sp.get("post_op_days") is not None:
                        metric_availability["post_op"] = True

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
    if roster_truncated:
        text_lines.append(
            f"※ 范围提示：授权在院共 {total_authorized} 例（速览上限 {cap_val} 例），已完整补查并纳入全部已勾选交班患者。"
        )
    text_lines.append("")

    for idx, p in enumerate(selected, start=1):
        tri = (p["institute_id"], p["patient_id"], p["visit_id"])
        bed_str = _bed_label(p.get("bed_no"))
        days_parts: list[str] = []
        if p.get("admission_days") is not None:
            days_parts.append(f"住院第{p['admission_days']}天")
        if p.get("post_op_days") is not None:
            days_parts.append(f"术后第{p['post_op_days']}天")
        diag = str(p.get("main_diagnosis") or "").strip() or UNCONFIRMED_MAIN_DIAGNOSIS_LABEL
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
                "未完成待办：" + "；".join(str(td.get("content") or "") for td in case_todos)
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
                "main_diagnosis_unconfirmed": bool(p.get("main_diagnosis_unconfirmed")),
                "admission_days": p.get("admission_days"),
                "post_op_days": p.get("post_op_days"),
                "is_starred": bool(p.get("is_starred")),
                "shift_included": bool(p.get("shift_included")),
                "shift_sort_order": int(p.get("shift_sort_order", 1000)),
                "open_todos": [
                    {
                        "todo_id": td.get("todo_id"),
                        "content": str(td.get("content") or ""),
                        "category": td.get("category", "memo"),
                        "due_date": td.get("due_date"),
                        "is_overdue": bool(td.get("is_overdue")),
                    }
                    for td in case_todos
                ],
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
        "truncated": roster_truncated,
        "total_authorized": total_authorized,
        "cap": cap_val,
        "roster_coverage_status": roster_coverage_status,
        "roster_coverage_notice": roster_coverage_notice,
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
    """生成明日工作清单（0 LLM）：医生已确认待办按 6 类分组，临床候选事项独立输出。"""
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
    case_authorizer = build_case_authorizer(
        case_scope=case_scope, actor=actor, engine=engine
    )
    todos_payload = (
        dict(todos_override)
        if todos_override is not None
        else list_todos(
            actor_id=actor_id,
            institute_id=actor_inst if not actor.get("is_global_institute") else None,
            clinical_source_id=clinical_source_id,
            today=ref_today,
            case_authorizer=case_authorizer,
            session=session,
        )
    )
    authorized_todos = _filter_todos_by_scope(
        todos_payload, case_scope=case_scope, actor=actor, engine=engine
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
    roster_items = list(roster.get("items") or [])
    patient_lookup = {
        (p["institute_id"], p["patient_id"], p["visit_id"]): p
        for p in roster_items
    }

    grouped: dict[str, list[dict[str, Any]]] = {k: [] for k, _ in TODO_CATEGORY_META}
    tgt_iso = tgt_date.isoformat()
    for td in authorized_todos:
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

    candidates = _collect_tomorrow_candidates(
        engine=engine,
        patients=roster_items,
        tgt_date=tgt_date,
        ref_now=ref_now,
        selected_cat_set=selected_cat_set,
        confirmed_todos=authorized_todos,
    )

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

    if candidates:
        if total_count == 0:
            text_lines.append("")
        text_lines.append(f"【临床候选事项（待医生确认，未计入已确认待办）】共 {len(candidates)} 项")
        for idx, cand in enumerate(candidates, start=1):
            bed_str = _bed_label(cand.get("bed_no"))
            pname = cand.get("patient_name") or cand["patient_id"]
            text_lines.append(
                f"  {idx}. [{cand['category_label']}] {bed_str} {pname}：{cand['content']}（依据：{cand['evidence_label']}）"
            )
        text_lines.append("")

    return {
        "worklist_type": "tomorrow",
        "title": "明日工作清单",
        "generated_at": ref_now.isoformat(timespec="seconds"),
        "target_date": tgt_iso,
        "total_count": total_count,
        "candidate_count": len(candidates),
        "groups": groups_out,
        "candidates": candidates,
        "plain_text": "\n".join(text_lines).strip(),
    }


__all__ = [
    "TODO_CATEGORY_LABELS",
    "TODO_CATEGORY_META",
    "build_morning_worklist",
    "build_sbar_worklist",
    "build_tomorrow_worklist",
]

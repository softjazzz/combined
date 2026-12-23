"""LX0609-06-03-02 微生物培养缺 order_id 时的 LLM 语义对齐与程序硬边界校验。

快路径（labtest_master 已有显式 order_id 或无需补连）零模型调用；
仅当存在无显式 order_id 的正式培养报告且同时存在未关联有效培养医嘱时，
由 LLM 负责识别纯费用加收项与医嘱-报告语义配对，Python 仅守结构化硬边界：
1. 绝不覆盖已有显式 order_id；
2. 加收项与匹配项严格互斥，冲突即拒；
3. 严格 1 对 1 匹配（单份报告绝不复用给两条医嘱）；
4. 仅在开单后 24 小时（86400 秒）候选搜索范围内寻找同标本、同项目、同住院的唯一可靠匹配
   （24 小时仅为候选搜索范围，绝不视为医疗时限）；严禁用报告时间替代标本采集/申请时间；
5. 多候选、跨院区/跨就诊身份冲突、时间矛盾、模型未提供或输出非法时严格 fail-closed，保持原台账不变。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Mapping, Sequence

from .exam_order_linkage import scope_coordinates_conflict
from .exam_report_identity import clean
from .handbook_exam_lab import HandbookEvent, HandbookLedger, _names
from .llm_prompt_privacy import redact_luxian_0609_patient_privacy


# #04 B（用户确认口径）：无可靠申请单号/医嘱编号时，允许在开单后 24 小时（86400 秒）内
# 寻找同标本、同项目、同住院的唯一可靠匹配候选。该 24 小时仅为候选搜索范围，非医疗时限。
CULTURE_TIME_LINK_MAX_SECONDS = 86400
# 允许极少数医嘱开立与检验申请录入存在同批次小幅时钟偏差（如预申请/分钟级同步），
# 但绝不允许采样/申请早于开单超过 1 小时或晚于开单超过 24 小时，且绝不允许开单晚于报告时间。
_CULTURE_PRE_ORDER_TOLERANCE_SECONDS = 3600


def _parse_datetime_naive(value: Any) -> datetime | None:
    text = clean(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
    return parsed


@dataclass(frozen=True)
class CultureOrderCandidate:
    slot_id: str
    event_index: int
    order_name: str
    order_status: str
    prescribed_time: datetime | None
    carried_time: datetime | None
    order_rows: tuple[tuple[str, Mapping[str, Any]], ...]

    @property
    def order_times(self) -> tuple[datetime, ...]:
        return tuple(t for t in (self.prescribed_time, self.carried_time) if t is not None)


@dataclass(frozen=True)
class CultureReportCandidate:
    slot_id: str
    event_index: int
    subject: str
    specimen: str
    item_names: tuple[str, ...]
    request_time: datetime
    report_time: datetime | None
    master_rows: tuple[tuple[str, Mapping[str, Any]], ...] = ()


@dataclass(frozen=True)
class CultureLinkagePlan:
    orders: tuple[CultureOrderCandidate, ...] = ()
    reports: tuple[CultureReportCandidate, ...] = ()

    @property
    def needs_model(self) -> bool:
        return bool(self.orders and self.reports)


def build_culture_linkage_plan(ledger: HandbookLedger) -> CultureLinkagePlan:
    """从台账筛选缺少 order_id 的培养正式报告与未关联有效培养医嘱。"""
    culture_events = ledger.events.get("culture", ())
    if not culture_events:
        return CultureLinkagePlan()

    order_candidates: list[CultureOrderCandidate] = []
    report_candidates: list[CultureReportCandidate] = []

    for idx, ev in enumerate(culture_events):
        if ev.excluded or not ev.association_resolved:
            continue
        if ev.key.startswith("order:") and ev.orders and not ev.rows and not ev.reports:
            row0 = ev.orders[0][1]
            prescribed = _parse_datetime_naive(row0.get("prescribed_datetime"))
            carried = _parse_datetime_naive(row0.get("carried_datetime"))
            order_candidates.append(
                CultureOrderCandidate(
                    slot_id=f"O{len(order_candidates) + 1}",
                    event_index=idx,
                    order_name=redact_luxian_0609_patient_privacy(_names(row0))[:200],
                    order_status=clean(row0.get("order_status"))[:40],
                    prescribed_time=prescribed,
                    carried_time=carried,
                    order_rows=ev.orders,
                )
            )
            continue

        # 绝不覆盖已有显式 order_id 的培养主表；仅接受已出正式报告且有明确申请/采集时间的报告。
        # 严禁使用 report_datetime / report_time 替代标本采集/申请时间。
        if (
            ev.orders
            or not ev.rows
            or not ev.reports
            or not ev.formal_report_present
            or any(clean(row.get("order_id")) for _, row in ev.rows)
        ):
            continue

        req_times = {
            dt
            for _, row in ev.rows
            for field in ("specimen_collection_datetime", "sample_datetime", "request_datetime")
            if (dt := _parse_datetime_naive(row.get(field))) is not None
        }
        # 若同一主表行同时带 sample_datetime 与 request_datetime，优先以采样时间为准但两者冲突时不猜配。
        sample_times = {
            dt
            for _, row in ev.rows
            for field in ("specimen_collection_datetime", "sample_datetime")
            if (dt := _parse_datetime_naive(row.get(field))) is not None
        }
        request_only_times = {
            dt
            for _, row in ev.rows
            if (dt := _parse_datetime_naive(row.get("request_datetime"))) is not None
        }
        if len(sample_times) == 1:
            req_time = next(iter(sample_times))
        elif not sample_times and len(request_only_times) == 1:
            req_time = next(iter(request_only_times))
        else:
            continue
        rpt_times = [
            dt
            for _, row in (*ev.rows, *ev.reports)
            if (dt := _parse_datetime_naive(row.get("report_datetime") or row.get("report_time"))) is not None
        ]
        if rpt_times and req_time > min(rpt_times):
            continue
        subjects = tuple(dict.fromkeys(clean(row.get("labtest_subject")) for _, row in ev.rows if clean(row.get("labtest_subject"))))
        specimens = tuple(dict.fromkeys(clean(row.get("specimen")) for _, row in ev.rows if clean(row.get("specimen"))))
        item_names = tuple(
            dict.fromkeys(
                redact_luxian_0609_patient_privacy(nm)[:120]
                for _, row in ev.reports
                if (nm := clean(row.get("item_name") or row.get("lab_item_name")))
            )
        )[:12]
        report_candidates.append(
            CultureReportCandidate(
                slot_id=f"R{len(report_candidates) + 1}",
                event_index=idx,
                subject=redact_luxian_0609_patient_privacy(" / ".join(subjects))[:120],
                specimen=redact_luxian_0609_patient_privacy(" / ".join(specimens))[:80],
                item_names=item_names,
                request_time=req_time,
                report_time=min(rpt_times) if rpt_times else None,
                master_rows=ev.rows,
            )
        )

    if not order_candidates or not report_candidates:
        return CultureLinkagePlan()
    return CultureLinkagePlan(orders=tuple(order_candidates), reports=tuple(report_candidates))


def build_culture_linkage_prompt(plan: CultureLinkagePlan) -> str:
    """构造极简结构化培养医嘱-报告语义归属提示词。"""
    order_items = [
        {
            "order_id": item.slot_id,
            "name": item.order_name,
            "status": item.order_status,
            "prescribed_time": item.prescribed_time.isoformat(sep=" ") if item.prescribed_time else "",
            "carried_time": item.carried_time.isoformat(sep=" ") if item.carried_time else "",
        }
        for item in plan.orders
    ]
    report_items = [
        {
            "report_id": item.slot_id,
            "subject": item.subject,
            "specimen": item.specimen,
            "item_names": list(item.item_names),
            "request_time": item.request_time.isoformat(sep=" "),
            "report_time": item.report_time.isoformat(sep=" ") if item.report_time else "",
        }
        for item in plan.reports
    ]
    payload = json.dumps({"orders": order_items, "reports": report_items}, ensure_ascii=False, indent=2)
    return (
        "你是医院微生物检验质控核对助手。当前检验主表缺少医嘱关联号，"
        "请根据下方结构化清单完成两项语义判断，只输出严格 JSON：\n"
        "1. surcharge_order_ids：列出仅属于检验科计费加收、质谱鉴定加收、耗材附加费等费用项，而非独立临床标本培养申请的 order_id。\n"
        "2. matches：对真实临床培养医嘱与正式培养报告做严格 1 对 1 语义配对：\n"
        "   - 标本类型必须一致（如全血/外周血、痰、灌洗液、胸水、腹水、尿液、大便、分泌物等不能跨标本匹配；医嘱未标明标本如结核菌培养时，可按培养种类匹配同次申请报告）。\n"
        "   - 培养种类必须一致：需氧培养与厌氧培养不能互配；一般细菌培养与真菌培养不能互配；结核/分枝杆菌培养与一般细菌或真菌培养不能互配。\n"
        "   - 注意：报告 item_names 中带 MS法/MS数字 的固定质谱模板槽位不是该报告的主培养类型，请以报告中的真实培养主项目和标本为准。\n"
        "   - 同一时间点开立多瓶同类血培养（如 2 条全血需氧 + 2 条全血厌氧）且有对应份数同类报告时，按同类 1 对 1 配对。\n"
        "   - 仅在医嘱开立/执行后 24 小时候选搜索范围内配对同标本、同项目、同住院的唯一可靠匹配（24 小时仅为候选搜索范围，不是医疗时限）；"
        "若存在多条同类候选无法唯一区分、或时间/标本/项目矛盾，严禁强行配对，直接留空。\n"
        "   - 每条 order_id 和每份 report_id 最多只能出现一次，且 surcharge_order_ids 与 matches 不能重叠。\n\n"
        f"待核对清单：\n{payload}\n\n"
        '请只返回 JSON：{"surcharge_order_ids": ["O..."], "matches": [{"order_id": "O...", "report_id": "R..."}]}'
    )


def culture_linkage_response_format(plan: CultureLinkagePlan) -> dict[str, Any]:
    order_ids = [item.slot_id for item in plan.orders]
    report_ids = [item.slot_id for item in plan.reports]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_culture_order_linkage",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["surcharge_order_ids", "matches"],
                "properties": {
                    "surcharge_order_ids": {
                        "type": "array",
                        "items": {"type": "string", "enum": order_ids},
                        "maxItems": len(order_ids),
                    },
                    "matches": {
                        "type": "array",
                        "maxItems": min(len(order_ids), len(report_ids)),
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["order_id", "report_id"],
                            "properties": {
                                "order_id": {"type": "string", "enum": order_ids},
                                "report_id": {"type": "string", "enum": report_ids},
                            },
                        },
                    },
                },
            },
        },
    }


def apply_culture_linkage_result(
    ledger: HandbookLedger,
    plan: CultureLinkagePlan,
    raw_payload: Mapping[str, Any] | None,
) -> HandbookLedger:
    """用 Python 硬边界校验 LLM 语义归属输出并更新培养台账；非法或冲突项全部 fail-closed 拒收。"""
    if not plan.needs_model or not isinstance(raw_payload, Mapping):
        return ledger
    raw_surcharges = raw_payload.get("surcharge_order_ids")
    raw_matches = raw_payload.get("matches")
    if not isinstance(raw_surcharges, list) or not isinstance(raw_matches, list):
        return ledger

    orders_by_id = {item.slot_id: item for item in plan.orders}
    reports_by_id = {item.slot_id: item for item in plan.reports}

    surcharge_ids: set[str] = set()
    for item in raw_surcharges:
        if isinstance(item, str) and item in orders_by_id:
            surcharge_ids.add(item)

    # 先统计所有声明配对，检查重复与交叉冲突：任何出现重复的 order_id 或 report_id 全部拒收（严格 1 对 1）。
    declared_pairs: list[tuple[str, str]] = []
    order_pair_counts: dict[str, int] = {}
    report_pair_counts: dict[str, int] = {}
    for entry in raw_matches:
        if not isinstance(entry, Mapping):
            continue
        oid = entry.get("order_id")
        rid = entry.get("report_id")
        if not (isinstance(oid, str) and isinstance(rid, str)):
            continue
        if oid not in orders_by_id or rid not in reports_by_id:
            continue
        declared_pairs.append((oid, rid))
        order_pair_counts[oid] = order_pair_counts.get(oid, 0) + 1
        report_pair_counts[rid] = report_pair_counts.get(rid, 0) + 1

    # 同一医嘱既声明加收又声明匹配 → 冲突拒收，既不当加收也不当匹配。
    overlap_ids = surcharge_ids & set(order_pair_counts)
    surcharge_ids -= overlap_ids

    accepted_matches: dict[int, CultureOrderCandidate] = {}
    removed_order_indices: set[int] = {orders_by_id[oid].event_index for oid in surcharge_ids}

    for oid, rid in declared_pairs:
        if oid in overlap_ids:
            continue
        if order_pair_counts.get(oid, 0) != 1 or report_pair_counts.get(rid, 0) != 1:
            continue
        order = orders_by_id[oid]
        report = reports_by_id[rid]
        if not order.order_times:
            continue
        if any(
            scope_coordinates_conflict(order_row, master_row)
            for _, order_row in order.order_rows
            for _, master_row in report.master_rows
        ):
            continue
        if report.report_time is not None and min(order.order_times) > report.report_time:
            continue
        # 开单后 24 小时（86400s）为候选搜索范围（非医疗时限）；禁止采样/申请早于开单超过容差或晚于开单超过 24 小时。
        deltas = [(report.request_time - ot).total_seconds() for ot in order.order_times]
        if not any(-_CULTURE_PRE_ORDER_TOLERANCE_SECONDS <= delta <= CULTURE_TIME_LINK_MAX_SECONDS for delta in deltas):
            continue
        accepted_matches[report.event_index] = order
        removed_order_indices.add(order.event_index)

    if not accepted_matches and not removed_order_indices:
        return ledger

    new_culture_events: list[HandbookEvent] = []
    for idx, ev in enumerate(ledger.events.get("culture", ())):
        if idx in removed_order_indices:
            continue
        if idx in accepted_matches:
            matched_order = accepted_matches[idx]
            display_name = matched_order.order_name or ev.name
            new_culture_events.append(replace(ev, name=display_name[:200], orders=matched_order.order_rows))
        else:
            new_culture_events.append(ev)

    updated_events = dict(ledger.events)
    updated_events["culture"] = tuple(new_culture_events)
    return replace(ledger, events=updated_events)

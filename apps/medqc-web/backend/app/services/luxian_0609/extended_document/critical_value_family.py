"""LX0609 危急值规则族（06-04-01 / 06-04-02）独立执行器。

由 `native_extended_document_execution.py` 拆出（Batch 4 Pilot #1）：
- 拥有危急值病程处置识别、项目标签绑定、跨报告隔离与逐行证据绑定逻辑；
- 仅依赖不可变快照/材料仓、`extended_document_critical_value` 确定性内核与
  `extended_document.family_runtime` 公共契约，不反向依赖总调度模块。
"""

from __future__ import annotations

from app.services.material_review import reviewing_material

from dataclasses import replace
from datetime import datetime
import re
from typing import Any, Mapping, Sequence

from ..evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
)
from ..evidence_snapshot import Luxian0609EvidenceSnapshot
from ..extended_document_critical_value import (
    CRITICAL_VALUE_RULE_IDS,
    CriticalValueDisposition,
    CriticalValueInput,
    CriticalValueItem,
    CriticalValueOutcome,
    _critical_display_flag,
    effective_disposition_elapsed_seconds,
    evaluate_critical_value_rules,
    select_critical_value_fact_refs,
)
from ..positive_evidence_admission import is_template_or_non_clinical_text, usable_documents
from ..source_manifest import QueryStatus
from .critical_value_disposition_extraction import _deterministic_execution_state
from .family_runtime import (
    ExtendedDocumentFamilyOutcome,
    SourceRowsCache,
    build_extended_decision as _decision,
    fact_refs as _fact_refs,
    material_text as _material_text,
    resolve_evaluation_horizon,
    source_rows as _source_rows,
)
from .shared import _clean, _parse_datetime, _row_time


_CRITICAL_VALUE_SENTENCE_SPLIT_PATTERN = re.compile(r"[。；;！？!?\r\n]+")
_CRITICAL_VALUE_NON_LAB_UNIT_PATTERN = re.compile(
    r"^\s*(?:mg|ml|μg|ug|片|粒|袋|支|瓶|小时|分钟|min|天|日|月|年|岁|次|kg|cm|g(?![/／]))(?![a-z0-9])",
    re.IGNORECASE,
)
_CRITICAL_VALUE_ITEM_SYNONYMS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("钾",), ("钾", "血钾", "低钾", "高钾", "补钾", "k+")),
    (("钠",), ("钠", "血钠", "低钠", "高钠", "na+")),
    (("钙",), ("钙", "血钙", "低钙", "高钙", "ca2+")),
    (("血小板", "plt"), ("血小板", "plt")),
    (("血红蛋白", "hgb", "hb"), ("血红蛋白", "hb", "hgb", "贫血")),
    (("白细胞", "wbc"), ("白细胞", "wbc")),
    (("活化部分凝血", "凝血活酶", "aptt"), ("aptt", "活化部分凝血", "凝血活酶", "凝血")),
    (("凝血酶原", "国际标准化比值", "inr"), ("pt", "inr", "凝血酶原", "国际标准化比值", "凝血")),
    (("纤维蛋白原", "fib"), ("纤维蛋白原", "fib", "凝血")),
    (("ph", "酸碱度"), ("ph", "酸碱度", "酸中毒", "碱中毒", "纠酸")),
    (("氧分压", "po2", "pao2"), ("氧分压", "po2", "pao2", "低氧")),
    (("二氧化碳分压", "pco2", "paco2"), ("二氧化碳分压", "pco2", "paco2", "二氧化碳")),
    (("血糖", "葡萄糖", "glu"), ("血糖", "葡萄糖", "glu", "低血糖", "高血糖")),
    (("肌钙蛋白", "ctni", "ctnt"), ("肌钙蛋白", "ctni", "ctnt", "tni", "tnt")),
    (("乳酸", "lac"), ("乳酸", "lac")),
    (("肌酐", "crea"), ("肌酐", "crea")),
    (("胆红素", "tbil", "dbil"), ("胆红素", "tbil", "dbil")),
    (("淀粉酶", "amy"), ("淀粉酶", "amy")),
)
_CRITICAL_VALUE_LAB_LABEL_GROUPS: tuple[tuple[str, ...], ...] = (
    ("血钾", "钾离子", "血清钾", "钾测定", "低钾", "高钾", "k+", "k", "钾"),
    ("血钠", "钠离子", "血清钠", "钠测定", "低钠", "高钠", "na+", "na", "钠"),
    ("血氯", "氯离子", "血清氯", "氯测定", "cl-", "cl", "氯"),
    ("血钙", "游离钙", "钙离子", "血清钙", "钙测定", "低钙", "高钙", "ca2+", "ca++", "ca", "钙"),
    ("血镁", "镁离子", "血清镁", "mg2+"),
    ("血磷", "无机磷", "血清磷"),
    ("空腹血糖", "随机血糖", "指尖血糖", "末梢血糖", "餐后血糖", "血糖", "低血糖", "高血糖", "葡萄糖", "glu"),
    ("血小板计数", "血小板", "plt"),
    ("血红蛋白", "hgb", "hb"),
    ("白细胞计数", "白细胞", "wbc"),
    ("中性粒细胞", "中性粒", "neut", "anc"),
    ("红细胞计数", "红细胞压积", "血细胞比容", "红细胞", "rbc", "hct"),
    ("活化部分凝血活酶时间", "活化部分凝血", "凝血活酶", "aptt"),
    ("凝血酶原时间", "凝血酶原", "国际标准化比值", "inr", "pt"),
    ("纤维蛋白原", "fib"),
    ("凝血酶时间", "tt"),
    ("d-二聚体", "d二聚体", "d-dimer", "fdp"),
    ("酸碱度", "ph"),
    ("动脉氧分压", "氧分压", "pao2", "po2"),
    ("动脉二氧化碳分压", "二氧化碳分压", "paco2", "pco2"),
    ("碳酸氢根", "hco3"),
    ("碱剩余", "be"),
    ("血氧饱和度", "氧饱和度", "spo2", "sao2"),
    ("乳酸", "lac"),
    ("肌酐", "scr", "crea", "cr"),
    ("尿素氮", "尿素", "bun"),
    ("尿酸", "ua"),
    ("总胆红素", "直接胆红素", "间接胆红素", "胆红素", "tbil", "dbil", "ibil"),
    ("谷丙转氨酶", "丙氨酸氨基转移酶", "alt"),
    ("谷草转氨酶", "天门冬氨酸氨基转移酶", "ast"),
    ("白蛋白", "总蛋白", "alb"),
    ("淀粉酶", "amy"),
    ("肌钙蛋白t", "肌钙蛋白i", "超敏肌钙蛋白", "肌钙蛋白", "ctnt", "ctni", "tnt", "tni"),
    ("脑钠肽", "nt-probnp", "probnp", "bnp"),
    ("降钙素原", "pct"),
    ("超敏c反应蛋白", "c反应蛋白", "超敏crp", "crp"),
    ("体温", "心率", "脉搏", "呼吸频率", "血压", "收缩压", "舒张压", "血氧", "尿量", "bp", "hr", "rr"),
)


def _compile_lab_label_pattern(label: str) -> re.Pattern[str]:
    if label == "钾":
        return re.compile(r"(?<!氯化)(?<!枸橼酸)(?<!门冬氨酸)(?<!磷酸)(?<!补)(?<!降)钾")
    if label == "钠":
        return re.compile(r"(?<!碳酸氢)(?<!氯化)(?<!补)(?<!降)钠")
    if label == "钙":
        return re.compile(r"(?<!葡萄糖酸)(?<!氯化)(?<!补)(?<!降)钙")
    if label == "氯":
        return re.compile(r"氯(?!化钾|化钠|化钙)")
    if label == "葡萄糖":
        return re.compile(r"葡萄糖(?!酸钙)")
    if label in {"k", "na", "cl", "ca"}:
        return re.compile(rf"(?<![a-z0-9]){re.escape(label)}(?=\s*[:：=]?\s*(?:\d|$))")
    if label.isascii():
        escaped = re.escape(label)
        if label[-1].isdigit():
            return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])")
        return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z])")
    return re.compile(re.escape(label))


_CRITICAL_VALUE_COMPILED_LAB_LABEL_GROUPS: tuple[
    tuple[tuple[str, ...], tuple[re.Pattern[str], ...]], ...
] = tuple(
    (group, tuple(_compile_lab_label_pattern(label) for label in group))
    for group in _CRITICAL_VALUE_LAB_LABEL_GROUPS
)


def _critical_value_event_key(
    source_key: str,
    row: Mapping[str, Any],
) -> str | None:
    """按来源选择可跨表证明的危急值事件键，不把处置文书自身 ID 当关联键。"""

    fields = (
        ("report_id", "test_id", "document_id")
        if source_key == "labtest_item_report"
        else ("report_id", "test_id")
        if source_key == "crisis_value_record"
        else ()
    )
    for field in fields:
        value = _clean(row.get(field))
        if value:
            return f"{field}:{value}"
    return None


def _critical_value_item_from_row(row: Mapping[str, Any]) -> CriticalValueItem:
    # 报告字段共同证明同一时刻；记录时间不属于危急值报告的权威来源。
    report_times = tuple(
        _parse_datetime(row.get(key))
        for key in ("report_time", "report_datetime")
        if _clean(row.get(key))
    )
    report_time_error = (
        "authoritative_time_missing"
        if not report_times or any(value is None for value in report_times)
        else "authoritative_time_conflict"
        if len(set(report_times)) > 1
        else None
    )
    return CriticalValueItem(
        item_name=_clean(row.get("item_name") or row.get("item_code")),
        flag_values=tuple(
            _clean(row.get(key))
            for key in (
                "result_flag",
                "abnormal_flag",
                "abnormal_indicator",
                "result_status",
                "result_hint",
            )
            # 空值表示该指标未标记；整个标志字段没取到时，不能作同样推断。
            if key in row
        ),
        marker_text=_material_text(row),
        display_flag=_clean(
            row.get("result_flag")
            or row.get("abnormal_flag")
            or row.get("abnormal_indicator")
        ),
        report_time=report_times[0] if report_time_error is None else None,
        event_key=_critical_value_event_key("labtest_item_report", row),
        report_time_error=report_time_error,
    )


def _lab_event_key_profile(
    lab_item_rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, str], dict[str, dict[str, set[str]]], dict[str, set[str]]]:
    """构建检验事件唯一键别名及各事件自有主键集合，用于同时识别双键协同与双键指向冲突。"""

    field_to_events: dict[str, set[str]] = {}
    event_fields: dict[str, dict[str, set[str]]] = {}
    for row in lab_item_rows:
        canonical = _critical_value_event_key("labtest_item_report", row)
        if canonical is None:
            continue
        fields_map = event_fields.setdefault(
            canonical, {"report_id": set(), "test_id": set(), "document_id": set(), "test_no": set()}
        )
        for field in ("report_id", "test_id", "document_id"):
            value = _clean(row.get(field))
            if value:
                field_to_events.setdefault(f"{field}:{value}", set()).add(canonical)
                fields_map[field].add(value)
        test_no_val = _clean(row.get("test_no"))
        if test_no_val:
            fields_map["test_no"].add(test_no_val)
    unique_aliases = {
        alias: next(iter(canonicals))
        for alias, canonicals in field_to_events.items()
        if len(canonicals) == 1
    }
    return unique_aliases, event_fields, field_to_events


def _resolve_crisis_row_binding(
    row: Mapping[str, Any],
    *,
    lab_key_aliases: Mapping[str, str] | None = None,
    lab_event_fields: Mapping[str, Mapping[str, set[str]]] | None = None,
    field_to_events: Mapping[str, set[str]] | None = None,
) -> tuple[str | None, bool, tuple[str, ...]]:
    """解析危急值处置行对检验事件的事件键绑定及多键冲突。"""

    provided_fields = {
        field: value
        for field in ("report_id", "test_id")
        for value in (_clean(row.get(field)),)
        if value
    }
    matched_canonicals: list[str] = []
    if lab_key_aliases:
        for field, value in provided_fields.items():
            candidate = f"{field}:{value}"
            if candidate in lab_key_aliases:
                matched_canonicals.append(lab_key_aliases[candidate])

    unique_matched = tuple(dict.fromkeys(matched_canonicals))
    if len(unique_matched) > 1:
        return unique_matched[0], True, unique_matched

    if len(unique_matched) == 1:
        target_key = unique_matched[0]
        target_fields = (lab_event_fields or {}).get(target_key, {})
        conflicts: list[str] = [target_key]
        has_conflict = False
        # 逐个按真实字段语义核查处置行提供的每个关联键：
        # 1) 目标检验事件具备同名字段时，值必须属于该事件，否则构成直接冲突；
        # 2) 目标检验表缺少该字段列（如 20261211 labtest_item_report 无 report_id）时，
        #    不跨字段做正向绑定，但若该键值命中其他检验事件的已知业务键，
        #    属于相互矛盾的证据，不得静默忽略，必须将涉及事件一并标为关联冲突。
        for field, value in provided_fields.items():
            known_values = target_fields.get(field)
            if known_values:
                if value not in known_values:
                    has_conflict = True
                    if field_to_events:
                        conflicts.extend(sorted(field_to_events.get(f"{field}:{value}", ())))
            else:
                cross_event_hits = sorted(
                    ev_key
                    for ev_key, ev_map in (lab_event_fields or {}).items()
                    if ev_key != target_key
                    and any(value in ev_vals for ev_vals in ev_map.values())
                )
                if cross_event_hits:
                    has_conflict = True
                    conflicts.extend(cross_event_hits)
        if has_conflict:
            return target_key, True, tuple(dict.fromkeys(conflicts))
        return target_key, False, ()

    # 未形成单键唯一命中时，也检查 report_id 与 test_id 是否指向互不相交的两个事件集合
    if field_to_events and "report_id" in provided_fields and "test_id" in provided_fields:
        rep_targets = field_to_events.get(f"report_id:{provided_fields['report_id']}", set())
        test_targets = field_to_events.get(f"test_id:{provided_fields['test_id']}", set())
        if rep_targets and test_targets and rep_targets.isdisjoint(test_targets):
            combined = tuple(dict.fromkeys((*sorted(rep_targets), *sorted(test_targets))))
            return combined[0], True, combined

    return _critical_value_event_key("crisis_value_record", row), False, ()


def _critical_value_item_keywords(item_name: str) -> tuple[str, ...]:
    normalized = _clean(item_name).lstrip("*＊").strip()
    lower = normalized.lower()
    keywords: list[str] = []
    for triggers, synonyms in _CRITICAL_VALUE_ITEM_SYNONYMS:
        if any(trigger in lower for trigger in triggers):
            keywords.extend(synonyms)
    stem = re.sub(r"(?:测定|计数|定量|浓度|检查|离子|检测)$", "", normalized).strip()
    for candidate in (normalized.lower(), stem.lower()):
        if len(candidate) >= 2 and candidate not in keywords:
            keywords.append(candidate)
    return tuple(dict.fromkeys(keywords))


def _critical_value_result_tokens(row: Mapping[str, Any]) -> tuple[str, ...]:
    raw = _clean(row.get("result_value") or row.get("result"))
    if not raw:
        return ()
    tokens: list[str] = []
    for match in re.findall(r"\d+(?:\.\d+)?", raw):
        tokens.append(match)
        if "." in match:
            trimmed = match.rstrip("0").rstrip(".")
            if trimmed and trimmed not in tokens:
                tokens.append(trimmed)
    return tuple(dict.fromkeys(tokens))


def _text_mentions_critical_keyword(lower_text: str, keywords: Sequence[str]) -> bool:
    for keyword in keywords:
        if keyword.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", lower_text):
                return True
        elif keyword in lower_text:
            return True
    return False


def _lab_label_group_matches_keywords(
    group: tuple[str, ...],
    lower_keywords: frozenset[str],
) -> bool:
    for alias in group:
        if alias in lower_keywords:
            return True
        if not alias.isascii() and len(alias) >= 2:
            if any(
                not kw.isascii() and len(kw) >= 2 and (kw in alias or alias in kw)
                for kw in lower_keywords
            ):
                return True
    return False


def _is_clock_colon_token(text: str, start: int, end: int, token: str) -> bool:
    """仅排除真实时钟数字（如 08:25、08:25:30、2026-06-01T08:25），保留紧跟冒号的检验值（如 血钾：6.7、pH:7.18、pCO2:71）。"""

    if "." in token:
        return False
    if start >= 2 and text[start - 1] in ":：" and text[start - 2].isdigit():
        digit_start = start - 2
        while digit_start > 0 and text[digit_start - 1].isdigit():
            digit_start -= 1
        is_lab_code_prefix = (
            digit_start > 0
            and text[digit_start - 1].isascii()
            and text[digit_start - 1].isalpha()
            and not (
                text[digit_start - 1] in "Tt"
                and digit_start >= 2
                and text[digit_start - 2].isdigit()
            )
        )
        if not is_lab_code_prefix:
            return True
    if end + 1 < len(text) and text[end] in ":：" and text[end + 1].isdigit():
        return True
    return False


def _text_mentions_critical_result_value(
    text: str,
    lower_text: str,
    tokens: Sequence[str],
    keywords: Sequence[str],
    *, require_label: bool = False,
) -> bool:
    lower_keywords = frozenset(kw.lower() for kw in keywords if kw)
    target_patterns: list[re.Pattern[str]] = []
    other_patterns: list[re.Pattern[str]] = []
    for group, patterns in _CRITICAL_VALUE_COMPILED_LAB_LABEL_GROUPS:
        if _lab_label_group_matches_keywords(group, lower_keywords):
            target_patterns.extend(patterns)
        else:
            other_patterns.extend(patterns)
    # 补充未纳入标准分组的罕见项目关键词（排除“补钾/降钾”等动作词）。
    action_only = frozenset({"补钾", "降钾", "纠酸", "贫血", "凝血", "酸中毒", "碱中毒", "低氧"})
    covered_aliases = {
        alias
        for group, _patterns in _CRITICAL_VALUE_COMPILED_LAB_LABEL_GROUPS
        if _lab_label_group_matches_keywords(group, lower_keywords)
        for alias in group
    }
    for kw in lower_keywords:
        if kw in action_only or kw in covered_aliases or len(kw) < 2:
            continue
        target_patterns.append(_compile_lab_label_pattern(kw))

    for token in tokens:
        pattern = re.compile(rf"(?<![\d.]){re.escape(token)}(?![\d.])")
        for match in pattern.finditer(text):
            start, end = match.start(), match.end()
            # 排除时钟（如 08:25）与日期字段及药品剂量/时长单位（如 2.5g / 15ml / 2.5小时），
            # 但保留紧跟冒号的检验值（如 血钾：6.7 mmol/L、pH:7.18）。
            if _is_clock_colon_token(text, start, end, token):
                continue
            if (
                start > 0
                and end < len(text)
                and text[start - 1] in "-/"
                and text[end] in "-/"
            ):
                continue
            following = lower_text[end: min(len(lower_text), end + 12)]
            if _CRITICAL_VALUE_NON_LAB_UNIT_PATTERN.match(following):
                continue

            # 取同一句内紧邻该数值之前的局部窗口，核验最近的项目标签归属，
            # 防止“血钾 2.8，已补钾，血糖 2.5 mmol/L”把血糖的 2.5 误计入另一份血钾 2.5 报告。
            window_start = max(0, start - 60)
            preceding_raw = lower_text[window_start:start]
            last_sent_end = -1
            for boundary in _CRITICAL_VALUE_SENTENCE_SPLIT_PATTERN.finditer(preceding_raw):
                last_sent_end = boundary.end()
            if last_sent_end >= 0:
                window_start += last_sent_end
            preceding = lower_text[window_start:start]

            last_target_end = -1
            for pat in target_patterns:
                for hit in pat.finditer(preceding):
                    if hit.end() > last_target_end:
                        last_target_end = hit.end()

            last_other_end = -1
            for pat in other_patterns:
                for hit in pat.finditer(preceding):
                    if hit.end() > last_other_end:
                        last_other_end = hit.end()

            # 若紧邻该数值之前最近的项目标签属于其他检验/体征项目，则该数值不属于目标项目。
            if require_label and (last_target_end < 0 or not re.fullmatch(
                r"(?:危急值)?[\s:=：为结果]*", preceding[last_target_end:]
            )):
                continue
            if last_other_end > last_target_end:
                continue

            # 含小数点或两位数以上的数值边界匹配可靠；个位数需邻近项目关键词或检验单位。
            if "." in token or len(token) >= 2:
                return True
            window = lower_text[max(window_start, start - 28): min(len(lower_text), end + 20)]
            if (
                last_target_end >= 0
                or _text_mentions_critical_keyword(window, keywords)
                or re.search(r"(?:×|x|\*)\s*10|10\^|mmol|g/l|u/l|mmhg|kpa|/l", window)
            ):
                return True
    return False


def _normalize_critical_value_number_text(text: str) -> str:
    """合并 PDF 折行导致的数值小数点后断行空格（如 '18.\\n00mmHg' -> '18.00mmHg'）。"""

    return re.sub(r"(?<=\d\.)\s+(?=\d)", "", text)


def _canonical_row_sort_key(
    row: Mapping[str, Any], reference: str = ""
) -> tuple[Any, ...]:
    row_dt = _row_time(row)
    report_dt = _parse_datetime(row.get("report_time") or row.get("report_datetime"))
    serialized = tuple(sorted((str(k), repr(v)) for k, v in row.items()))
    return (
        str(report_dt or ""),
        str(row_dt or ""),
        _clean(row.get("report_id")),
        _clean(row.get("test_id")),
        _clean(row.get("document_id")),
        _clean(row.get("item_name") or row.get("item_code")),
        _clean(row.get("document_title")),
        _material_text(row),
        serialized,
        reference,
    )


_COURSE_HEADING = re.compile(
    r"^\s*(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?\s*)?"
    r"(?:\d{1,2}[:：]\d{2}(?:[:：]\d{2})?\s*)?危急值(?:处理|处置)记录(?=[\s:：于]|$)"
)
_NOTICE_CLOCK = re.compile(r"^\s*[:：]?\s*于?([01]?\d|2[0-3])[:：]([0-5]\d)\s*(?:接|电话接|床旁)")


def _matches_written_result(
    body: str, lab: Mapping[str, Any], keywords: Sequence[str], tokens: Sequence[str],
) -> bool:
    lower = body.lower()
    if not _text_mentions_critical_keyword(lower, keywords):
        return False
    raw = _clean(lab.get("result_value") or lab.get("result")).lower()
    if re.search(r"[\u4e00-\u9fff]", raw) and not re.match(r"^[<>≤≥]?\s*\d", raw):
        # 文本型结果必须与项目相邻，不能借用另一项目的菌名或数值。
        return any(re.search(
            rf"{re.escape(name)}[\s:：为结果]*{re.escape(raw)}(?=[\s，,。；;、]|$)", lower,
        ) for name in keywords if len(name) >= 2)
    return _text_mentions_critical_result_value(body, lower, tokens, keywords, require_label=True)


def _written_course_records(
    course_rows: Sequence[tuple[str, str, Mapping[str, Any]]],
    lab_rows: Sequence[Mapping[str, Any]],
    lab_items: Sequence[CriticalValueItem],
) -> tuple[
    dict[str, tuple[str | None, datetime | None, dict[str, str | None]]],
    tuple[tuple[str, CriticalValueDisposition], ...],
]:
    """只使用文书书写时间。无关联键时，项目、结果和时间必须唯一定位同一报告。"""
    records = {}
    actions = []
    aliases, fields, event_ids = _lab_event_key_profile(lab_rows)
    targets = [
        (row, item, _critical_value_item_keywords(item.item_name), _critical_value_result_tokens(row))
        for row, item in zip(lab_rows, lab_items)
        if item.event_key and item.report_time and not item.report_time_error
        and _critical_display_flag(item)
    ]
    times = {}
    for _, item, _, _ in targets:
        times.setdefault(item.event_key, set()).add(item.report_time)
    for source, ref, row in course_rows:
        if not ref:
            continue
        text = _clean(row.get("record_content"))
        heading = _COURSE_HEADING.match(text)
        if source != "crisis_value_record" and not heading and not _COURSE_HEADING.fullmatch(_clean(row.get("document_title"))):
            continue
        body = _normalize_critical_value_number_text(text[heading.end():] if heading else text)
        structured = source == "crisis_value_record"
        first = _parse_datetime(row.get("first_disposition_time")) if structured else None
        actual = _parse_datetime(row.get("disposition_time")) if structured else None
        stamps = {
            _parse_datetime(row[field]) for field in ("record_time", "record_datetime") if _clean(row.get(field))
        }
        stamp = next(iter(stamps)) if len(stamps) == 1 else None
        detail = {"record_time": stamp.isoformat(sep=" ") if stamp else None}
        notice = _NOTICE_CLOCK.match(body)
        if notice:
            detail["notice_clock"] = f"{int(notice[1]):02}:{notice[2]}"
        identifiers = {k: _clean(row.get(k)) for k in ("test_id", "report_id") if _clean(row.get(k))}
        bound, conflict, involved = _resolve_crisis_row_binding(
            row, lab_key_aliases=aliases, lab_event_fields=fields, field_to_events=event_ids,
        )
        if structured and not reviewing_material("LX0609-06-04-01") and not (first or actual) and (
            "record_content" not in row or not times
        ):
            # 旧版结构化快照只有专表时间，沿用旧结果协议，禁止跨已知编号猜配。
            actions.append((ref, CriticalValueDisposition(
                event_key=bound, disposition_time=stamp, key_conflict=conflict, conflicting_event_keys=involved,
            )))
            continue
        if is_template_or_non_clinical_text(body) and (body or not (first or actual)):
            continue
        # 仅拦截专表明确提供处置时刻、正文却为未实施或计划的冲突，不据正文生成时间。
        if structured and body and (first or actual) and _deterministic_execution_state(
            content=body, has_structured_credential=True,
        ) == "unperformed":
            records[ref] = (None, stamp, detail)
            continue
        hits = {
            (item.event_key, item.report_time)
            for lab, item, keywords, tokens in targets
            if (elapsed := effective_disposition_elapsed_seconds(stamp, item.report_time)) is not None
            and (identifiers or elapsed <= 24 * 3600)
            and _matches_written_result(body, lab, keywords, tokens)
        }
        if identifiers:
            # 显式键冲突、指向别的项目或无法验证时不降级为时间猜配。
            if conflict or any(k != bound for k, _ in hits):
                involved = tuple(dict.fromkeys((*involved, *(k for k, _ in hits), bound)))
                conflict = True
            # 报告表可能缺少一种编号；至少有一个同名字段唯一匹配，其他字段不得矛盾。
            verified = bound in times and any(aliases.get(f"{k}:{v}") == bound for k, v in identifiers.items())
            if not verified:
                conflict = True
                involved = involved or tuple(sorted(k for k, _ in hits)) or tuple(times)
            hits = {
                (bound, report) for report in times.get(bound, ())
                if verified and not conflict and effective_disposition_elapsed_seconds(stamp, report) is not None
            }
        if structured and not identifiers and not hits and len(times) > 1:
            # 不关联无键的专表行，也不否定已经独立核实的其他记录。
            involved = tuple(times)
            conflict = True
        if conflict or len(hits) > 1:
            involved = involved or tuple(sorted(k for k, _ in hits))
            actions.append((ref, CriticalValueDisposition(
                disposition_time=None, key_conflict=True, conflicting_event_keys=involved,
            )))
        key = None
        if len(hits) == 1 and len(times[next(iter(hits))[0]]) == 1:
            key, reported = hits.pop()
            detail["report_time"] = reported.isoformat(sep=" ")
        # 专表直接提供处置时刻时保留它，不从正文或书写时间推断首次处置。
        if structured and identifiers and not conflict and len(times.get(bound, ())) == 1:
            flag = str(row.get("is_first_disposition", "")).strip().lower()
            if not first and flag in {"true", "1", "是", "yes"}:
                first = actual or stamp
            for instant in dict.fromkeys((first, actual)):
                if instant:
                    actions.append((ref, CriticalValueDisposition(
                        event_key=bound, disposition_time=instant,
                        is_first_disposition=instant == first and flag not in {"false", "0", "否", "no"},
                    )))
            if not body:
                continue
        records[ref] = (key, stamp, detail)
    linked = {key for key, _, _ in records.values() if key}
    # 未归属记录不能抹去另一篇已经确证的独立书写。
    verified_actions = []
    for ref, action in actions:
        if action.key_conflict and action.conflicting_event_keys:
            keys = tuple(k for k in action.conflicting_event_keys if k in times and k not in linked)
            if not keys:
                continue
            action = replace(action, conflicting_event_keys=keys)
        verified_actions.append((ref, action))
    return records, tuple(verified_actions)


def _critical_value_document_refs(
    *,
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
    outcome: CriticalValueOutcome,
    disposition_refs: Sequence[tuple[str, CriticalValueDisposition]],
    written_refs: Sequence[str] = (),
) -> tuple[str, ...]:
    """返回危急值判定实际消费的逐行证据；评价终点不属于客户文书证据。"""

    def rows(source_key: str) -> tuple[tuple[str, Mapping[str, Any]], ...]:
        try:
            return tuple(
                (reference, dict(row))
                for reference, row in materials.document_rows(
                    source_key, snapshot=snapshot
                )
            )
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return ()

    item_rows = rows("labtest_item_report")
    if reviewing_material(outcome.rule_id):
        item_rows = tuple((ref, row) for ref, row in item_rows if usable_documents((row,))[0])
    disposition_rows = rows("crisis_value_record")
    master_rows = rows("labtest_master")
    daily_course_rows = rows("daily_course_record")
    selected_refs = select_critical_value_fact_refs(
        outcome=outcome,
        item_refs=tuple(
            (reference, _critical_value_item_from_row(row))
            for reference, row in item_rows
        ),
        disposition_refs=disposition_refs,
        master_refs=tuple(reference for reference, _row in master_rows),
    )
    if written_refs:
        selected_refs = tuple(dict.fromkeys((*selected_refs, *written_refs)))
    # RuleDecision 的逐条引用上限为 128。大量检验的完整否定证据不能
    # 截断为前 128 行；改用已有来源快照绑定完整材料，不改变任何判定。
    if len(selected_refs) > 128:
        selected = frozenset(selected_refs)
        return _fact_refs(snapshot, tuple(
            source_key
            for source_key, source_rows in (
                ("labtest_item_report", item_rows),
                ("crisis_value_record", disposition_rows),
                ("labtest_master", master_rows),
                ("daily_course_record", daily_course_rows),
            )
            if any(reference in selected for reference, _row in source_rows)
        ))
    return selected_refs


async def execute_critical_value_family(
    *,
    rule_ids: Sequence[str],
    evidence_snapshot: Luxian0609EvidenceSnapshot,
    evidence_materials: Luxian0609EvidenceMaterialStore,
    horizon_rows: Sequence[Mapping[str, Any]],
    horizon_error: str,
    source_cache: SourceRowsCache | None = None,
) -> ExtendedDocumentFamilyOutcome:
    """执行 LX0609 危急值规则族（06-04-01 时效性 / 06-04-02 处置记录完整性）。"""

    selected = tuple(
        rule_id for rule_id in rule_ids if rule_id in CRITICAL_VALUE_RULE_IDS
    )
    if not selected:
        return ExtendedDocumentFamilyOutcome(decisions=(), display_facts=())

    (
        critical_horizon_date,
        critical_horizon_datetime,
        critical_horizon_error,
    ) = (
        resolve_evaluation_horizon(horizon_rows, horizon_error)
        if "LX0609-06-04-01" in selected
        else (None, None, None)
    )

    observation_by_source = {
        obs.source_key: obs for obs in evidence_snapshot.observations
    }

    def _query_errored(source_key: str) -> bool:
        obs = observation_by_source.get(source_key)
        return obs is not None and obs.query_state is QueryStatus.ERROR

    def _doc_ref_rows(source_key: str) -> tuple[tuple[str, Mapping[str, Any]], ...]:
        try:
            return tuple(
                (reference, dict(row))
                for reference, row in evidence_materials.document_rows(
                    source_key, snapshot=evidence_snapshot
                )
            )
        except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
            return ()

    crisis_rows, crisis_error = _source_rows(
        evidence_materials, "crisis_value_record", cache=source_cache
    )
    lab_item_rows, lab_item_error = _source_rows(
        evidence_materials, "labtest_item_report", cache=source_cache
    )
    lab_master_rows, lab_master_error = _source_rows(
        evidence_materials, "labtest_master", cache=source_cache
    )

    observed = reviewing_material("LX0609-06-04-01")
    invalid_lab = ""
    if observed:
        lab_item_rows, invalid_lab = usable_documents(lab_item_rows)
    lab_item_rows = tuple(sorted(lab_item_rows, key=lambda row: _canonical_row_sort_key(row)))
    crisis_ref_rows = _doc_ref_rows("crisis_value_record")
    if not crisis_ref_rows and crisis_rows:
        crisis_ref_rows = tuple(("", dict(row)) for row in crisis_rows)
    if observed:
        crisis_ref_rows = tuple((ref, row) for ref, row in crisis_ref_rows if usable_documents((row,))[0])
    crisis_ref_rows = tuple(
        sorted(crisis_ref_rows, key=lambda pair: _canonical_row_sort_key(pair[1], pair[0]))
    )

    course_crisis_ref_rows: list[tuple[str, str, Mapping[str, Any]]] = []
    course_query_errors: list[str] = []
    course_truncated_sources: list[str] = []
    for course_source_key in ("daily_course_record",):
        if _query_errored(course_source_key):
            course_query_errors.append(course_source_key)
            continue
        try:
            source_course_rows = [
                (course_source_key, reference, dict(row))
                for reference, row in evidence_materials.document_rows(
                    course_source_key, snapshot=evidence_snapshot
                )
                if not observed or usable_documents((row,))[0]
            ]
            source_course_rows.sort(
                key=lambda item: _canonical_row_sort_key(item[2], item[1])
            )
            course_crisis_ref_rows.extend(source_course_rows)
        except EvidenceMaterialTruncated:
            course_truncated_sources.append(course_source_key)
        except EvidenceMaterialUnavailable:
            continue

    lab_items = tuple(_critical_value_item_from_row(row) for row in lab_item_rows)
    records, disposition_refs = _written_course_records(
        [*course_crisis_ref_rows, *(("crisis_value_record", ref, row) for ref, row in crisis_ref_rows)],
        lab_item_rows, lab_items,
    )
    written_times = {}
    for key, stamp, _detail in records.values():
        if key and stamp:
            written_times[key] = min(written_times.get(key, stamp), stamp)
    critical_value_outcomes = {
        item.rule_id: item
        for item in evaluate_critical_value_rules(
            rule_ids=tuple(
                rule_id for rule_id in CRITICAL_VALUE_RULE_IDS if rule_id in selected
            ),
            inputs=CriticalValueInput(
                lab_item_error=lab_item_error or None,
                crisis_error=crisis_error or None,
                lab_report_count=len(lab_master_rows),
                lab_detail_count=len(lab_item_rows),
                has_crisis_record=bool(crisis_ref_rows or records),
                written_times=written_times,
                items=lab_items,
                dispositions=tuple(action for _, action in disposition_refs),
                evaluation_horizon_date=critical_horizon_date,
                evaluation_horizon_datetime=critical_horizon_datetime,
                evaluation_horizon_error=critical_horizon_error,
            ),
        )
    }

    decisions = []
    display: list[tuple[str, Mapping[str, Any]]] = []
    for rule_id in selected:
        outcome = critical_value_outcomes[rule_id]
        blocked_pending_window = (
            outcome.reason_code == "evaluation_window_not_mature"
            and bool(lab_master_error)
        )
        error_source_keys: tuple[str, ...] = ()
        if _query_errored("labtest_item_report"):
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="technical_error",
                reason_code="source_query_error",
                display_facts=None,
            )
            error_source_keys = ("labtest_item_report",)
        elif invalid_lab and not lab_item_rows and not lab_item_error:
            outcome = CriticalValueOutcome(
                rule_id=rule_id, final_state="data_gap", reason_code=invalid_lab, display_facts=None,
            )
            error_source_keys = ("labtest_item_report",)
        elif (
            _query_errored("crisis_value_record")
            and outcome.final_state not in {"compliant", "not_applicable"}
        ):
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="technical_error",
                reason_code="source_query_error",
                display_facts=None,
            )
            error_source_keys = ("crisis_value_record",)
        elif (
            rule_id == "LX0609-06-04-01"
            and course_query_errors
            and outcome.final_state not in {"compliant", "not_applicable"}
            and outcome.reason_code != "threshold_exceeded"
        ):
            error_course_key = course_query_errors[0]
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="technical_error",
                reason_code="source_query_error",
                display_facts=None,
            )
            error_source_keys = (error_course_key,)
        elif blocked_pending_window:
            if _query_errored("labtest_master"):
                outcome = CriticalValueOutcome(
                    rule_id=rule_id,
                    final_state="technical_error",
                    reason_code="source_query_error",
                    display_facts=None,
                )
            else:
                outcome = replace(
                    outcome,
                    final_state="data_gap",
                    reason_code=lab_master_error,
                    display_facts=None,
                )
            error_source_keys = ("labtest_master",)
        elif (
            rule_id == "LX0609-06-04-01"
            and course_truncated_sources
            and outcome.final_state == "data_gap"
            and outcome.reason_code in {"source_empty", "linkage_unresolved"}
        ):
            truncated_key = course_truncated_sources[0]
            outcome = CriticalValueOutcome(
                rule_id=rule_id,
                final_state="data_gap",
                reason_code="source_truncated",
                display_facts={
                    "failure_kind": "critical_value_source_unavailable",
                    "missing_source": truncated_key,
                    "issue": "source_truncated",
                },
            )
            error_source_keys = (truncated_key,)
        facts = outcome.display_facts
        written_refs = ()
        if records and outcome.reason_code == "required_document_missing":
            written_refs = tuple(ref for ref, (key, _, _) in records.items() if key)
        if records and outcome.final_state in {"compliant", "data_gap"}:
            written_refs = tuple(records)
            facts = {
                **(facts or {"failure_kind": "critical_value_course_only"}),
                "course_records": [detail for _, _, detail in records.values()],
            }
        if facts is not None:
            display.append((rule_id, facts))
        document_refs = (
            ()
            if outcome.final_state == "technical_error"
            else _critical_value_document_refs(
                snapshot=evidence_snapshot,
                materials=evidence_materials,
                outcome=outcome,
                disposition_refs=disposition_refs,
                written_refs=written_refs,
            )
        )
        horizon_refs = (
            _fact_refs(evidence_snapshot, ("evaluation_context.horizon",))
            if outcome.reason_code == "evaluation_window_not_mature"
            and document_refs
            and set(document_refs).issubset(evidence_snapshot.document_refs)
            and len(document_refs) < 128
            else ()
        )
        decisions.append(
            _decision(
                rule_id=rule_id,
                snapshot=evidence_snapshot,
                # 完整资料已读取但确无任何检验明细时，不适用结论仍需一个
                # snapshot 级负向证据；它不会被投影为客户文书。
                source_keys=(
                    error_source_keys
                    if error_source_keys
                    else ("labtest_item_report",)
                    if not document_refs and outcome.final_state == "not_applicable"
                    else ()
                ),
                document_refs=(*document_refs, *horizon_refs),
                final_state=outcome.final_state,
                reason_code=outcome.reason_code,
                affirmative_applicability=bool(horizon_refs),
            )
        )

    return ExtendedDocumentFamilyOutcome(
        decisions=tuple(decisions),
        display_facts=tuple(display),
    )

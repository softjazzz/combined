"""S2 异常提名。只返回核对线索和对应来源，不判错、不改写原文。"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

_DATE = re.compile(r"(?<![\d.])(?:(20\d\d)[年\-/])?(0?[1-9]|1[0-2])[月\-/](0?[1-9]|[12]\d|3[01])日?(?![\d.])")
_DAY = timedelta(days=1)


def _record_date(text, stamp):
    # 只取同句内明确的检查日期。跨年回顾缺年份时不凭月日合并两个年度。
    dates = list(_DATE.finditer(re.split(r"[。；;\n]", text)[-1]))
    if not dates:
        return None
    year, month, day = dates[-1].groups()
    try:
        when = stamp.replace(year=int(year or stamp.year), month=int(month), day=int(day))
        if not year and when.date() > stamp.date():
            when = when.replace(year=when.year - 1)
        return when if when.date() <= stamp.date() else None
    except ValueError:
        return None


def _alert(kind, item, text, ids, suspect, *, context=(), values=()):
    return dict(
        kind=kind,
        item=item,
        text=text,
        document_ids=list(dict.fromkeys(ids)),
        suspect_ids=suspect,
        context=list(context),
        values=list(values),
        suspect_values=list(values[1:2]),
    )


_RESULT = r"未查见|未检出|未见|阴性|查见|检出|阳性"
# 英文项目允许数字后缀，日期里的数字不并入名称。“为”只接句末明确结论，排除“为阳性时复核”等条件句。
_QUAL = re.compile(
    rf"([\u4e00-\u9fffA-Za-z()（）\-]{{2,24}}(?:(?<=[A-Za-z])\d{{1,4}})?)\s*"
    rf"(?:[：:]|为(?=[ \t]*(?:{_RESULT})[ \t]*(?:[。；;\n]|$)))\s*({_RESULT})"
)
_NEGATIVE = {"未查见", "未检出", "未见", "阴性"}


def _qualitative(docs, labs, exams):
    # 对照同日同名检查，或两处明确相同的转述上下文，不把两次独立复查混作一次。
    seen = {}
    emitted = set()

    def add(name, key, result, source_id):
        if not name or not key or (name, key) in emitted:
            return
        negative = result in _NEGATIVE
        opposite = seen.get((name, key, not negative))
        if opposite and opposite[0] != source_id:
            ids = [opposite[0], source_id]
            emitted.add((name, key))
            yield _alert(
                "记录矛盾",
                name,
                f"{name}分别记为“{opposite[1]}”和“{result}”，请核对是否为同一次检查。",
                ids,
                ids,
            )
        seen[(name, key, negative)] = (source_id, result)

    for row in labs + exams:
        result = row.get("value") or row.get("conclusion")
        if result and re.fullmatch(_RESULT, result):
            yield from add(
                row.get("item_name") or row.get("exam_name"),
                row["report_time"].date(),
                result,
                row["record_id"],
            )
    for doc in docs:
        text = doc["content"]
        for hit in _QUAL.finditer(text):
            name = hit[1].strip("（）()日")
            if name.endswith(("诊断", "记录", "病史", "主诉")):
                continue
            prefix = text[max(0, hit.start() - 100) : hit.start()]
            when = _record_date(prefix, doc["dt"])
            context = re.sub(r"\s+", "", prefix)[-25:]
            key = when.date() if when else context if len(context) >= 4 else None
            yield from add(name, key, hit[2], doc["document_id"])


# 仅比较一期方案列出的稳定指标。项目编码与单位共同分组，绝不换算不同单位。
_LABELS = {
    "肌酐": "肌酐|血肌酐|CREA|Cr",
    "尿素": "尿素氮|尿素|Urea",
    "血红蛋白": "血红蛋白|HGB|Hb",
    "血小板": "血小板计数|血小板|PLT",
    "白蛋白": "白蛋白|Alb",
    "血钾": r"血钾|K\+?",
    "血钠": r"血钠|Na\+?",
    "总胆红素": "总胆红素|TBIL",
    "eGFR": "肾小球滤过率|eGFR",
}
_LABEL_RX = re.compile("|".join(f"(?P<i{i}>{p})" for i, p in enumerate(_LABELS.values())), re.I)
_NUMBER = r"\d+(?:\.\d+)?"
_NOTE_VALUE = re.compile(
    rf"(?<![a-zA-Z])(?:{_LABEL_RX.pattern})\s*[：:]?\s*(?:为|约)?\s*(?P<value>{_NUMBER})(?![\d.])"
    r"(?!\s*(?:治疗量|单位|袋|次|天|小时|[-~～至]\s*\d|/\s*HP|[%％]|U\b))"
    r"\s*(?P<unit>(?:[μµumdn]?mol|[mk]?g|m[lL]|[×x*]?10[\^~～]?9)\s*/\s*[dm]?L(?:/min)?|mL/min)?",
    re.I,
)
_INTERVENTION = re.compile(r"血液透析|透析|输血|输注红细胞")
_BAD_UNIT = re.compile(r"[%％]|/\s*HP", re.I)


def _norm_unit(value: str) -> str:
    u = re.sub(r"\s+", "", value or "").replace("µ", "μ").replace("ℓ", "L")
    return re.sub(r"[×*xX]10[\^~～](\d+)", r"×10^\1", u)


@dataclass(frozen=True)
class _Point:
    stamp: datetime
    document_id: str
    raw: str
    value: Decimal


def _measurements(docs, labs):
    grouped = defaultdict(list)
    reports = defaultdict(list)
    mismatches = []
    covered = set()
    for row in labs:
        matched = _LABEL_RX.fullmatch(row["item_name"] or row["item_code"])
        if not matched:
            continue
        label = list(_LABELS)[int(matched.lastgroup[1:])]
        covered.add(label)
        value = row["value"].strip()
        unit = _norm_unit(row["unit"].strip())
        if not unit or _BAD_UNIT.search(unit) or not re.fullmatch(_NUMBER, value):
            continue
        key = (label, row["item_code"] or row["item_name"], unit, "检验报告")
        point = _Point(row["report_time"], row["record_id"], value, Decimal(value))
        grouped[key].append(point)
        reports[(label, unit, point.stamp.date())].append(point)
    for doc in docs:
        text = doc["content"]
        for hit in _NOTE_VALUE.finditer(text):
            label = next(k for i, k in enumerate(_LABELS) if hit[f"i{i}"])
            unit = _norm_unit(hit["unit"] or "")
            # 有无法识别的单位时不按无单位处理。
            if re.match(r"\s*[a-zA-Z%％μµ/]", text[hit.end() :]):
                continue
            when = _record_date(text[max(0, hit.start() - 60) : hit.start()], doc["dt"])
            if label in covered:
                # 仅在转述明确标注日期且同单位报告唯一时交叉核对，不将转述混进报告曲线。
                matched = reports.get((label, unit, when.date()), []) if when and unit else []
                if len(matched) == 1 and matched[0].value != Decimal(hit["value"]):
                    report = matched[0]
                    text_hint = f"{when:%Y-%m-%d} {label}报告为 {report.raw} {unit}，病程转述为 {hit['value']} {unit}，待核对。"
                    mismatches.append(
                        _alert(
                            "记录矛盾",
                            label,
                            text_hint,
                            [report.document_id, doc["document_id"]],
                            [doc["document_id"]],
                            values=[report.raw, hit["value"]],
                        )
                    )
                continue
            key = (label, "", unit, "病程转述")
            grouped[key].append(
                _Point(when or doc["dt"], doc["document_id"], hit["value"], Decimal(hit["value"]))
            )
    return grouped, mismatches


def _series(grouped):
    for key, points in sorted(grouped.items()):
        unique = {}
        for p in sorted(points, key=lambda p: (p.stamp, p.document_id)):
            # 带独立报告时间的同日复测必须保留，只有转述按日期去重。
            clock = p.stamp.date() if key[-1] == "病程转述" else p.stamp
            unique.setdefault((clock, p.value), p)
        yield key, list(unique.values())


def _spike(a, b, c):
    return (
        min(a, c) > 0
        and abs(a - c) <= max(a, c) * Decimal("0.35")
        and (b * 2 < min(a, c) or b > max(a, c) * 2)
    )


def _outliers(docs, labs):
    grouped, mismatches = _measurements(docs, labs)
    yield from mismatches
    for (label, _, unit, source), points in _series(grouped):
        spikes = []
        for i in range(1, len(points) - 1):
            a, b, c = points[i - 1 : i + 2]
            if not a.stamp < b.stamp < c.stamp:
                continue
            if max(b.stamp - a.stamp, c.stamp - b.stamp) <= 14 * _DAY and _spike(a.value, b.value, c.value):
                spikes.append(i)
        # 两个相邻尖峰代表来回摆动，不能把第一个孤立地认作单点异常。
        indexes = set(spikes)
        for i in spikes:
            if i - 1 in indexes or i + 1 in indexes:
                continue
            triad = points[i - 1 : i + 2]
            values = [p.raw for p in triad]
            context = [
                {"document_id": d["document_id"], "text": hit[0], "time": d["dt"].isoformat()}
                for d in docs
                if triad[0].stamp <= d["dt"] <= triad[-1].stamp
                if (hit := _INTERVENTION.search(d["content"]))
            ]
            text = f"{source}中{label}依次为{' → '.join(values)} {unit}，中间值与前后相差较大，待核对。"
            yield _alert(
                "跨期离群",
                label,
                text,
                [p.document_id for p in triad],
                [points[i].document_id],
                context=context,
                values=values,
            )


# 只识别原文明确写出的状态。数字仅用于比较同一维度的词语距离，不是病情量表。
_STATES = {
    "意识状态": (
        (5, "深昏迷"),
        (4, "中(?:度)?昏迷"),
        (3, r"浅昏迷|(?<![浅中深度])昏迷(?!评分)"),
        (2, "昏睡|意识模糊|意识不清|神志不清"),
        (1, "嗜睡"),
        (0, "神志清醒|神志清楚|神志清|意识清楚|意识清醒|神清"),
    ),
    "瞳孔": ((2, "瞳孔(?:大小)?不等大|瞳孔不等|瞳孔一大一小"), (0, "瞳孔等大|瞳孔大小相等")),
    "对光反射": (
        (2, "对光反射(?:消失|未引出|缺失)"),
        (1, "对光反射迟钝"),
        (0, "对光反射(?:灵敏|正常|存在|敏锐)"),
    ),
    "呼吸支持": (
        (2, r"气管插管(?:机械通气)?|有创(?:机械)?通气|(?<!无创)机械通气|呼吸机辅助呼吸"),
        (1, "无创(?:机械)?通气|高流量吸氧"),
        (0, "自主呼吸|未吸氧|无呼吸支持|空气吸入"),
    ),
}
_CURRENT = {
    "daily_course_record",
    "senior_course_record",
    "consultation_record",
    "rescue_record",
    "first_course_record",
    "postsurg_firstcourse_record",
}
_PAST = re.compile(
    r"入院时|既往|曾|此前|伤前|病前|术前|平素|主诉|现病史|否认|未见|拟行|计划|无明显|未予|未行|非$|无$"
)
_STRONG = re.compile(r"突发|突然|抢救|骤停|急诊行|急行|复苏")
_CHANGE = re.compile(
    r"出现|加深|加重|转差|恶化|好转|转醒|苏醒|恢复|较前|镇静|停用|唤醒|麻醉|术后|拔管|撤机|RASS|丙泊酚|咪达唑仑|右美托咪定"
)


def _state(doc, patterns):
    text = doc["content"]
    matches = {}
    for level, pattern in patterns:
        for hit in pattern.finditer(text):
            prefix = re.split(r"[。；，;\n]", text[max(0, hit.start() - 20) : hit.start()])[-1]
            if not _PAST.search(prefix):
                nearby = text[max(0, hit.start() - 40) : hit.end() + 40]
                if _CHANGE.search(nearby):
                    return "turn"
                matches[level] = hit.group()
    if len(matches) == 1:
        return next(iter(matches.items()))
    return None


def _state_jumps(docs):
    for item, levels in _STATES.items():
        patterns = [(level, re.compile(rx)) for level, rx in levels]
        # 每遇到转折重新建立基线，未提名的两份近似状态才可作为下一次对照。
        groups = [[]]
        for d in docs:
            if _STRONG.search(d["content"]):
                groups.append([])
                continue
            if d["document_type"] not in _CURRENT:
                continue
            state = _state(d, patterns)
            if state == "turn":
                groups.append([])
            elif state:
                groups[-1].append((*state, d))
        for observations in groups:
            stable = []
            for i, (level, word, d) in enumerate(observations):
                if (
                    len(stable) < 2
                    or abs(stable[-1][0] - stable[-2][0]) > 1
                    or abs(level - stable[-1][0]) < 2
                    or (i + 1 < len(observations) and abs(observations[i + 1][0] - level) < 2)
                ):
                    stable.append((level, word, d))
                    continue
                prev, base = stable[-2:]
                ids = [prev[2]["document_id"], base[2]["document_id"], d["document_id"]]
                kind = "记录矛盾" if d["dt"] - base[2]["dt"] <= _DAY else "状态跳变待核对"
                text = (
                    f"{item}此前分别记为“{prev[1]}”“{base[1]}”，本次记为“{word}”，未见明确转折说明，待核对。"
                )
                yield _alert(kind, item, text, ids, [d["document_id"]])


def detect(docs, sources, cutoff):
    labs = [r for r in sources.labs if r["available_at"] < cutoff]
    exams = [r for r in sources.exams if r["available_at"] < cutoff]
    found = [*_qualitative(docs, labs, exams), *_outliers(docs, labs), *_state_jumps(docs)]
    return [dict(alert_id=f"A{i:02d}", **alert) for i, alert in enumerate(found, 1)]

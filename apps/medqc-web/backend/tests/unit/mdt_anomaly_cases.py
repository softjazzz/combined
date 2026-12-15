"""S2 人工标注的合成样本。每对只改一处来源，另加不成对的边界对照。"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

START = datetime(2026, 3, 1, 8, tzinfo=timezone(timedelta(hours=8)))
CUTOFF = START + timedelta(days=31)


@dataclass(frozen=True)
class Target:
    kind: str
    item: str
    documents: tuple[str, ...]
    suspects: tuple[str, ...]
    values: tuple[str, ...] = ()


@dataclass(frozen=True)
class Case:
    key: str
    group: str
    scenario: str
    target: Target | None = None
    docs: tuple[dict, ...] = ()
    labs: tuple[dict, ...] = ()
    exams: tuple[dict, ...] = ()


def note(key, hour, text, kind="daily_course_record"):
    return dict(
        document_id=key,
        dt=START + timedelta(hours=hour),
        content=text,
        document_type=kind,
    )


def lab(key, hour, name, value, unit="", code=""):
    stamp = START + timedelta(hours=hour)
    return dict(
        record_id=key,
        report_time=stamp,
        available_at=stamp,
        item_name=name,
        item_code=code,
        value=value,
        unit=unit,
    )


def pair(case, **original):
    yield case
    yield replace(case, key=case.key + "-C", target=None, **original)


def numeric_cases():
    # 保留手工设定的原值与注入值（0.3 倍或 3 倍），不从被测阈值推导期望。
    for key, item, name, unit, hours, before, original, changed, after in (
        ("N01", "肌酐", "血肌酐", "μmol/L", (0, 8, 13), "89", "90", "27", "92"),
        ("N02", "尿素", "Urea", "mmol/L", (5, 32, 110), "5.3", "5.6", "16.8", "5.1"),
        ("N03", "血红蛋白", "HGB", "g/L", (0, 336, 672), "108", "110", "33", "108"),
        (
            "N04",
            "血小板",
            "血小板计数",
            "×10^9/L",
            (2, 30, 100),
            "215",
            "220",
            "660",
            "230",
        ),
        ("N05", "白蛋白", "白蛋白", "g/L", (0, 24, 100), "32", "35", "10.5", "36"),
        ("N06", "血钾", "K+", "mmol/L", (6, 26, 49), "4.1", "4.2", "12.6", "4.3"),
        ("N07", "血钠", "血钠", "mmol/L", (12, 35, 57), "137", "140", "42", "139"),
        ("N08", "总胆红素", "TBIL", "μmol/L", (2, 15, 50), "22", "20", "60", "19"),
        ("N09", "eGFR", "eGFR", "mL/min/1.73m^2", (0, 80, 160), "78", "80", "24", "81"),
    ):
        rows = tuple(
            lab(f"L{i}", h, name, value, unit)
            for i, (h, value) in enumerate(zip(hours, (before, changed, after)), 1)
        )
        target = Target("跨期离群", item, ("L1", "L2", "L3"), ("L2",), (changed,))
        case = Case(key, "数值", f"{name} {original}→{changed} {unit}", target, labs=rows)
        yield from pair(case, labs=(rows[0], dict(rows[1], value=original), rows[2]))

    notes = (
        note("D1", 0, "复查 Hb 98 g/L。"),
        note("D2", 26, "血红蛋白为 300 g/L。"),
        note("D3", 50, "HGB：99 g/L。"),
    )
    target = Target("跨期离群", "血红蛋白", ("D1", "D2", "D3"), ("D2",), ("300",))
    case = Case("N10", "数值", "病程异名 100→300", target, docs=notes)
    yield from pair(case, docs=(notes[0], note("D2", 26, "血红蛋白为 100 g/L。"), notes[2]))

    for key, item, value, changed, unit in (
        ("N11", "肌酐", "130", "39", "μmol/L"),
        ("N12", "血钾", "3.5", "10.5", "mmol/L"),
    ):
        target = Target("记录矛盾", item, ("L1", "D1"), ("D1",), (changed,))
        text = f"转述3月1日 {item}：{changed} {unit}。"
        case = Case(
            key,
            "数值",
            f"转述{item} {value}→{changed}",
            target,
            docs=(note("D1", 55, text),),
            labs=(lab("L1", 1, item, value, unit),),
        )
        yield from pair(case, docs=(note("D1", 55, text.replace(changed, value)),))


def qualitative_cases():
    for key, source, name, original, changed, template in (
        ("Q01", "L1", "尿潜血", "阴性", "阳性", "复阅03-01 {name}：{value}。"),
        ("Q02", "L1", "抗酸染色", "查见", "未查见", "2026年3月1日 {name}: {value}。"),
        ("Q03", "L1", "流感病毒核酸", "未检出", "检出", "3月1日 {name}：{value}。"),
        ("Q04", "L1", "乙肝表面抗原", "阳性", "阴性", "2026/03/01 {name}：{value}。"),
        ("Q05", "E1", "粪便隐血", "阳性", "阴性", "3月1日 {name}：{value}。"),
        ("Q06", "E1", "幽门螺杆菌", "阴性", "阳性", "病程摘要。3/1 {name}：{value}。"),
        ("Q07", "D1", "真菌涂片", "未见", "查见", "复核3月1日 {name}：{value}。"),
        (
            "Q08",
            "D1",
            "痰培养",
            "检出",
            "未检出",
            "病程摘要。2026-03-01 {name}：{value}。",
        ),
        ("Q09", "L1", "抗核抗体", "阴性", "阳性", "3月1日 {name}为{value}。"),
        ("Q10", "L1", "HPV16", "未检出", "检出", "3月1日 {name}：{value}。"),
    ):
        docs, labs, exams = (), (), ()
        if source == "D1":
            docs = (note("D1", 2, f"03-01 {name}：{original}。"),)
        elif source == "L1":
            labs = (lab("L1", 0, name, original),)
        else:
            exams = (
                dict(
                    record_id="E1",
                    report_time=START,
                    available_at=START,
                    exam_name=name,
                    conclusion=original,
                ),
            )
        ids = (source, "D2")
        target = Target("记录矛盾", name, ids, ids)
        text = template.format(name=name, value=changed)
        case = Case(
            key,
            "定性",
            f"{name} {original}→{changed}",
            target,
            docs=(*docs, note("D2", 50, text)),
            labs=labs,
            exams=exams,
        )
        yield from pair(
            case,
            docs=(*docs, note("D2", 50, template.format(name=name, value=original))),
        )


def state_cases():
    for key, item, first, second, changed, hour, kind in (
        ("S01", "意识状态", "神清", "意识清楚", "深昏迷", 16, "记录矛盾"),
        ("S02", "意识状态", "昏睡", "神志不清", "神志清醒", 32, "记录矛盾"),
        ("S03", "意识状态", "神志清楚", "神清", "浅昏迷", 96, "状态跳变待核对"),
        ("S04", "意识状态", "嗜睡", "嗜睡", "中度昏迷", 120, "状态跳变待核对"),
        ("S05", "瞳孔", "瞳孔等大", "瞳孔大小相等", "瞳孔一大一小", 19, "记录矛盾"),
        ("S06", "瞳孔", "瞳孔不等大", "瞳孔一大一小", "瞳孔等大", 80, "状态跳变待核对"),
        (
            "S07",
            "对光反射",
            "对光反射存在",
            "对光反射正常",
            "对光反射缺失",
            17,
            "记录矛盾",
        ),
        (
            "S08",
            "对光反射",
            "对光反射消失",
            "对光反射未引出",
            "对光反射灵敏",
            88,
            "状态跳变待核对",
        ),
        ("S09", "呼吸支持", "自主呼吸", "未吸氧", "有创机械通气", 30, "记录矛盾"),
        (
            "S10",
            "呼吸支持",
            "呼吸机辅助呼吸",
            "气管插管",
            "自主呼吸",
            72,
            "状态跳变待核对",
        ),
    ):
        baseline = (note("D1", 0, first, "first_course_record"), note("D2", 8, second))
        target = Target(kind, item, ("D1", "D2", "D3"), ("D3",))
        case = Case(
            key,
            "状态",
            f"{second}→{changed}（相隔{hour - 8}小时）",
            target,
            docs=(
                *baseline,
                note("D3", hour, "查体：" + changed, "senior_course_record"),
            ),
        )
        yield from pair(
            case,
            docs=(
                *baseline,
                note("D3", hour, "查体：" + second, "senior_course_record"),
            ),
        )


def boundary_cases():
    for key, scenario, name, value, unit, hour in (
        ("B01", "恰好二倍", "血小板", "200", "×10^9/L", 48),
        ("B02", "恰好一半", "血小板", "50", "×10^9/L", 48),
        ("B03", "末两次间隔过长", "血小板", "300", "×10^9/L", 361),
        ("B04", "急性期指标", "白细胞", "300", "×10^9/L", 48),
        ("B05", "边界值非定量", "血小板", "<30", "×10^9/L", 48),
        ("B06", "单位不一致", "血小板", "300", "%", 48),
    ):
        yield Case(
            key,
            "数值",
            scenario,
            labs=(
                lab("L1", 0, name, "100", "×10^9/L"),
                lab("L2", 24, name, value, unit),
                lab("L3", hour, name, "100", "×10^9/L"),
            ),
        )
    for key, scenario, text in (
        ("B07", "不同日期复查", "3月2日 尿潜血：阳性"),
        ("B08", "同日不同项目", "3月1日 尿蛋白：阳性"),
        ("B09", "结论待定", "3月1日 尿潜血：待复核"),
        ("B13", "假设条件", "3月1日 尿潜血为阳性时复核。"),
        ("B14", "否定转述", "3月1日 尿潜血并非为阳性。"),
    ):
        yield Case(
            key,
            "定性",
            scenario,
            docs=(note("D1", 55, text),),
            labs=(lab("L1", 0, "尿潜血", "阴性"),),
        )
    yield Case(
        "B15",
        "定性",
        "同日不同亚型",
        docs=(note("D1", 55, "3月1日 HPV18：检出。"),),
        labs=(lab("L1", 0, "HPV16", "未检出"),),
    )
    for key, scenario, text in (
        ("B10", "既往叙述", "既往深昏迷。"),
        ("B11", "明确转折", "突发意识不清，抢救中。"),
        ("B12", "相邻状态", "嗜睡。"),
    ):
        yield Case(
            key,
            "状态",
            scenario,
            docs=(
                note("D1", 0, "神清"),
                note("D2", 12, "意识清醒"),
                note("D3", 24, text),
            ),
        )

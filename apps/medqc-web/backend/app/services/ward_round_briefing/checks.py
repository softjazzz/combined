"""床旁追问只从固定问句选择。线索、疑问与已经发生的事实分开。"""
from __future__ import annotations

import re

from .sources import Row

# 只提出核实问题，不预设异常、诊断或治疗。括号中的选项不能作为已发生事件。
_QUESTIONS = {
    "气道与通气": "目前吸氧方式、流量或通气支持有何变化？如有气管导管，护理情况如何？",
    "呼吸症状": "咳嗽、咳痰或气促有无变化？有无咯血或痰中带血？",
    "胸部影像": "胸部影像有无新报告？肺部病灶或胸腔积液有何变化？",
    "血气": "血气是否已复查？氧合和二氧化碳分压趋势如何？",
    "出入量与排尿": "近 24 小时出入量、尿量及排尿情况如何？",
    "引流与管路": "是否仍有留管？如有，引流量、性状及管路通畅情况如何？",
    "创面与切口": "如有伤口，疼痛、敷料和愈合情况如何？有无红肿或渗液？",
    "活动与康复": "患肢活动、感觉及负重限制有何变化？康复进展如何？",
    "骨折与固定": "骨折部位有无复查影像？如有内固定或假体，位置如何？",
    "手术与操作": "操作或手术方案是否明确？术前准备和评估进展如何？",
    "腹部症状与查体": "有无腹痛、腹胀？腹部压痛及肠鸣音有何变化？",
    "进食与排便": "进食、排气排便情况如何？有无呕吐或腹泻？",
    "内镜与病理": "内镜或病理检查安排到哪一步？如有报告，结论如何？",
    "神经状态": "意识、瞳孔和肢体反应有何变化？有无抽动？",
    "颅脑影像": "头颅影像有无复查？与上次报告相比有何变化？",
    "耳鼻喉症状": "有无耳痛、听力变化或咽痛？鼓膜、鼻黏膜和扁桃体查体如何？",
    "疼痛与睡眠": "疼痛部位及程度有何变化？夜间睡眠如何？",
    "出血与凝血": "有无新出血、淤青或黑便？血小板及凝血结果有无变化？",
    "血常规与贫血": "血常规是否复查？血红蛋白有何变化？",
    "体温与炎症": "体温及炎症指标有何变化？如在抗感染治疗，执行和反应如何？",
    "心脏与循环": "心率、血压及心律如何？心电图或心肌标志物有无新结果？",
    "肾功能": "肌酐、尿素有无复查？与前次相比有何变化？",
    "电解质": "血钾、钠、氯是否复查？与上次结果相比有何变化？",
    "血糖": "血糖监测结果及相关处理情况如何？",
    "出院安排": "出院意愿、带药及复诊安排是否明确？",
    "紧急事件": "危急事件的处置和复核结果是否已记录？",
    "病原与定性结果": "相关定性检查或病原学报告有无新结果？",
}


def bedside_checks(specialty: str, stage: str, preferred: tuple[str, ...], current: dict[str, Row],
                   past: dict[str, Row], follow: dict[str, Row], orders: dict[str, Row]) -> list[Row]:
    if not (current or past or follow or orders):
        return []
    names = list(dict.fromkeys([*preferred, *follow, *past, *current, *orders]))

    def priority(name: str) -> int:
        score = 5 * (name in preferred) + 4 * (name in follow) + 4 * (name in past)
        if stage == "术后" and name in ("创面与切口", "活动与康复", "引流与管路"):
            score += 2
        if name in current:
            score += 1 if current[name]["kind"] == "检验" else 3
        if name in orders:
            score += 2
        if name == "紧急事件" and name in current:
            score += 20
        return score

    checks = []
    has_default = False
    for name in sorted(names, key=priority, reverse=True):
        if name not in _QUESTIONS:
            continue
        reference = follow.get(name) or current.get(name) or past.get(name) or orders.get(name)
        if not reference and (has_default or specialty == "综合" or name in (
            "手术与操作", "活动与康复", "病原与定性结果", "骨折与固定",
        )):
            continue
        if not reference:
            if name in ("创面与切口", "引流与管路") and stage != "术后":
                continue
            has_default = True
        question = _QUESTIONS[name]
        if name == "活动与康复" and specialty != "骨科":
            question = "下床和日常活动能力有何变化？活动时有无不适？"
        if name == "进食与排便" and any(
            re.search("胃管|鼻饲", d[name]["text"]) for d in (current, past, follow, orders) if name in d
        ):
            question = "胃管是否仍留置？鼻饲耐受及排气排便情况如何？"
        reason = ("计划追踪" if name in follow else "近期记录" if name in current else
                  "历史线索" if name in past else "相关医嘱" if name in orders else "专科参考")
        checks.append(dict(name=name, question=question, reason=reason))
        if len(checks) == 4:
            break
    return checks

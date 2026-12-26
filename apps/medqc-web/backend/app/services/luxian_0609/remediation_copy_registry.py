"""LX0609 质控结果修改建议与一键复制 55 条默认启用规则注册表。

严格对应当前正式默认启用的 55 条规则（A组6 + B组12 + C组6 + D组31 = 55）。
4 条暂时停用的死亡相关规则（04-02-06 / 04-02-08 / 04-02-09 / 09-02-01）保留在
_PAUSED_REMEDIATION_COPY_SPECS 中以便后续无损恢复。
本模块只定义展示与复制辅助元信息，不修改规则总表、执行范围或任何判定口径。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..luxian_0609_rule_master import load_luxian_0609_rule_master

RuleGroup = Literal["A", "B", "C", "D"]
RuleCopyMode = Literal[
    "copy_supplement",
    "verify_then_copy",
    "copy_verified_facts",
    "guidance_only",
]

COPY_BUTTON_LABEL_A = "复制补写文字"
COPY_BUTTON_LABEL_B = "核对后复制"
COPY_BUTTON_LABEL_C = "复制已核实资料"
COPY_BUTTON_LABEL_D = ""

CLIPBOARD_NOTICE = (
    "已复制到剪贴板，请核对后在病历系统中粘贴书写；"
    "复制不会写回病历或自动标记已整改"
)


@dataclass(frozen=True)
class RemediationCopyRuleSpec:
    rule_id: str
    group: RuleGroup
    mode: RuleCopyMode
    copy_button_label: str
    target_location: str
    guidance_action_label: str
    default_guidance: str
    subcategory: str = ""
    snippet_only_notice: str = ""


_GROUP_A_SPECS: tuple[RemediationCopyRuleSpec, ...] = (
    RemediationCopyRuleSpec(
        rule_id="LX0609-01-01-02",
        group="A",
        mode="copy_supplement",
        copy_button_label=COPY_BUTTON_LABEL_A,
        target_location="入院记录主诉",
        guidance_action_label="查看依据",
        default_guidance="请依据原主诉与现病史已记载症状和持续时间整合主诉；如第一诊断方向需医师判断，请核实后再确认书写，禁止编造病程时长或凑合诊断。",
        subcategory="chief_complaint",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-01-04",
        group="A",
        mode="copy_supplement",
        copy_button_label=COPY_BUTTON_LABEL_A,
        target_location="CT/MRI报告后病程记录",
        guidance_action_label="查看依据",
        default_guidance="请按对应正式检查报告补充报告时间、检查项目、部位及结论，并保留原有超时记录事实，不得倒签。",
        subcategory="imaging_report",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-02-02",
        group="A",
        mode="copy_supplement",
        copy_button_label=COPY_BUTTON_LABEL_A,
        target_location="手术记录或对应病程中的病理取材记录",
        guidance_action_label="查看依据",
        default_guidance="请按已核实取材或送检记录补充部位、标本及实际记载状态，严格区分拟取材、已取材与已送检。",
        subcategory="pathology_sampling",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-02-03",
        group="A",
        mode="copy_supplement",
        copy_button_label=COPY_BUTTON_LABEL_A,
        target_location="手术记录或病程中的病理结果记录",
        guidance_action_label="查看依据",
        default_guidance="请按正式病理报告补充标本部位、报告日期及病理诊断；存在多份病理报告时须由医师明确勾选对应标本。",
        subcategory="pathology_result",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-03-03",
        group="A",
        mode="copy_supplement",
        copy_button_label=COPY_BUTTON_LABEL_A,
        target_location="细菌培养报告后病程记录",
        guidance_action_label="查看依据",
        default_guidance="请按正式微生物培养报告补充标本、送检或报告日期及培养结果；仅在报告明确列出药敏时附带药敏信息。",
        subcategory="culture_result",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-08-01-02",
        group="A",
        mode="copy_supplement",
        copy_button_label=COPY_BUTTON_LABEL_A,
        target_location="出院记录出院带药明细",
        guidance_action_label="查看依据",
        default_guidance="请按正式出院带药处方勾选所需药品并补全名称、剂量、给药途径与用药时间；严禁混用相邻药品字段、将包装规格当剂量或自动换算单位。",
        subcategory="discharge_medication",
    ),
)

_GROUP_B_SPECS: tuple[RemediationCopyRuleSpec, ...] = (
    RemediationCopyRuleSpec(
        rule_id="LX0609-01-02-02",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="首次病程记录鉴别诊断",
        guidance_action_label="查看依据",
        default_guidance="请核对已记载的第一诊断、鉴别诊断及相关检查线索，由医师补充支持与不支持依据后再复制书写。",
        subcategory="differential_diagnosis",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-03-01-05",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="会诊执行记录处置记载",
        guidance_action_label="查看依据",
        default_guidance="请逐条核对会诊意见并选择实际落实状态（已执行、已安排或未采纳及原因），不得将建议事项直接改写为已完成。",
        subcategory="consultation_disposition",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-05-01-03",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="抗菌药物48至72小时效果评价病程",
        guidance_action_label="查看依据",
        default_guidance="请核对实际抗菌药物使用情况及用药前后体温、症状与检验指标变化，由医师填写疗效评价后再复制。",
        subcategory="antimicrobial_evaluation",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-05-02-01",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="化疗治疗病程与医嘱核对",
        guidance_action_label="查看依据",
        default_guidance="请并排核对病程、化疗医嘱与执行记录并确认实际方案；仅有医嘱而无执行证明时，文案只能表述为医嘱内容。",
        subcategory="chemotherapy_consistency",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-01-01",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="CT/MRI医嘱与病程检查项目一致性",
        guidance_action_label="查看依据",
        default_guidance="请核对同一检查在医嘱、正式报告与病程中的冲突字段，确认实际项目、部位及事实后再复制。",
        subcategory="imaging_consistency",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-01-02",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="CT/MRI检查前病程检查原因",
        guidance_action_label="查看依据",
        default_guidance="请核对申请单或检查前病程中的明确检查原因；无原始记载时须由医师补充，禁止根据检查结果倒推检查前目的。",
        subcategory="imaging_reason",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-01-05",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="CT/MRI阳性结果分析病程",
        guidance_action_label="查看依据",
        default_guidance="请核对阳性影像所见及其来源，由医师补充临床意义、处置措施及后续计划后再复制。",
        subcategory="imaging_positive_analysis",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-03-04",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="细菌培养阳性结果分析病程",
        guidance_action_label="查看依据",
        default_guidance="请核对标本、检出菌及药敏事实，由医师补充临床判断与抗感染治疗计划后再复制。",
        subcategory="culture_positive_analysis",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-04-02",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="危急值处置病程记录",
        guidance_action_label="查看依据",
        default_guidance="请核对危急值项目、数值与报告时间；处置措施、执行时间及复查结果须来自已核实执行证据或医师确认。",
        subcategory="critical_value_disposition",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-08-01-04",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="恶性肿瘤出院记录后续诊疗计划",
        guidance_action_label="查看依据",
        default_guidance="请核对已确认的专科意见、治疗与随访计划；如尚未形成明确计划，须由医师据实填写后再复制。",
        subcategory="tumor_discharge_plan",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-08-02-02",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="出院前上级医师出院意见病程",
        guidance_action_label="查看依据",
        default_guidance="仅在核查窗口内存在可核验上级医师意见时允许复制归属摘要；窗口内无核验意见时仅提示缺失内容与核查位置，严禁生成上级医师同意出院。",
        subcategory="predischarge_senior_opinion",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-12-01-01",
        group="B",
        mode="verify_then_copy",
        copy_button_label=COPY_BUTTON_LABEL_B,
        target_location="首次病程记录病例特点",
        guidance_action_label="查看依据",
        default_guidance="请从已记载病史、阳性体征及关键检查中勾选可溯源条目，结合独立病情分析整理病例特点，避免整段雷同复制。",
        subcategory="case_features",
    ),
)

_GROUP_C_SPECS: tuple[RemediationCopyRuleSpec, ...] = (
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-01-01",
        group="C",
        mode="copy_verified_facts",
        copy_button_label=COPY_BUTTON_LABEL_C,
        target_location="术前小结",
        guidance_action_label="查看依据",
        default_guidance="仅可复制已核实的术前诊断、拟施手术及已完成检查资料；手术指征、术前评估与手术计划须由责任医师亲自确认书写。",
        subcategory="preop_summary",
        snippet_only_notice="以下仅提供已核实的客观资料片段，不能替代完整术前小结；手术指征、风险评估与诊疗计划须由责任医师核实填写。",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-05-03",
        group="C",
        mode="copy_verified_facts",
        copy_button_label=COPY_BUTTON_LABEL_C,
        target_location="术后首次病程记录",
        guidance_action_label="查看依据",
        default_guidance="仅可复制手术记录已核实的手术名称、时间与术中事实；术后查体、病情状态及处理计划须由记录医师据实填写。",
        subcategory="postop_first_course",
        snippet_only_notice="以下仅提供手术记录中已核实的手术事实片段，不能替代完整术后首次病程；术后查体及当前状态须由记录医师补充。",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-10-02-02",
        group="C",
        mode="copy_verified_facts",
        copy_button_label=COPY_BUTTON_LABEL_C,
        target_location="转出记录与转入记录",
        guidance_action_label="查看依据",
        default_guidance="有实际转科证明时可复制转科时间、科室及既有交接事实；仅有转科医嘱时仅允许引用医嘱信息。",
        subcategory="transfer_records",
        snippet_only_notice="以下仅提供已核实的转科资料片段，不能替代完整转出或转入记录；具体交接评估与诊疗计划须由医师据实书写。",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-10-03-01",
        group="C",
        mode="copy_verified_facts",
        copy_button_label=COPY_BUTTON_LABEL_C,
        target_location="有创操作记录",
        guidance_action_label="查看依据",
        default_guidance="有实际执行证明时仅可复制操作项目、时间及已记载操作者；仅有操作医嘱时严禁生成操作过程。",
        subcategory="invasive_procedure",
        snippet_only_notice="以下仅提供已核实的操作执行要素片段，不包含操作步骤与术中经过；完整操作过程、反应及签名须由操作医师填写。",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-04-01",
        group="C",
        mode="copy_verified_facts",
        copy_button_label=COPY_BUTTON_LABEL_C,
        target_location="危急值报告与处置时间线记录",
        guidance_action_label="查看依据",
        default_guidance="可复制已核实的危急值报告与处置时间线资料片段，并完整保留原有超时事实，不得倒签。",
        subcategory="critical_value_timeliness",
        snippet_only_notice="以下仅提供已核实的危急值报告与处置时间线片段，保留原有超时事实，不能替代完整临床处置记录。",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-12-01-02",
        group="C",
        mode="copy_verified_facts",
        copy_button_label=COPY_BUTTON_LABEL_C,
        target_location="高相似病程记录对比",
        guidance_action_label="查看依据",
        default_guidance="请并排核对两份病程记录；仅当存在有证据支撑的新增变化时允许复制新增资料，无新材料时请医师重新评估书写，禁止自动改写降重。",
        subcategory="course_copy_similarity",
        snippet_only_notice="仅提供有明确证据支撑的新增客观变化片段，禁止自动改写或降重；完整当日病情分析须由医师重新评估书写。",
    ),
)

_GROUP_D_SPECS: tuple[RemediationCopyRuleSpec, ...] = (
    # 5 timeliness rules
    RemediationCopyRuleSpec(
        rule_id="LX0609-01-01-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="入院记录完成时限核对",
        guidance_action_label="核对时间依据",
        default_guidance="请核对入院时间、入院记录完成时间、实际间隔与时间来源；如确系超时或缺失，请按规范补记并保留真实时间，不提供代写复制。",
        subcategory="timeliness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-01-02-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="首次病程记录完成时限核对",
        guidance_action_label="核对时间依据",
        default_guidance="请核对入院时间、首次病程记录完成时间、实际间隔与时间来源；按规范保留真实记录时间，不提供代写复制。",
        subcategory="timeliness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-02-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="手术记录完成时限核对",
        guidance_action_label="核对时间依据",
        default_guidance="请核对手术结束时间、手术记录完成时间、实际间隔与来源；按规范保留真实时间，不提供代写复制。",
        subcategory="timeliness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-09-01-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="抢救记录完成时限核对",
        guidance_action_label="核对时间依据",
        default_guidance="请核对抢救结束时间、抢救记录完成时间、实际间隔与来源；按规范保留真实时间，不提供代写复制。",
        subcategory="timeliness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-08-01-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="出院记录完成时限核对",
        guidance_action_label="核对时间依据",
        default_guidance="请核对出院时间、出院记录完成时间、实际间隔与来源；按规范保留真实时间，不提供代写复制。",
        subcategory="timeliness",
    ),
    # 5 rounds rules
    RemediationCopyRuleSpec(
        rule_id="LX0609-02-01-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="主治医师及以上首次查房记录",
        guidance_action_label="查看依据",
        default_guidance="请核对查房缺失时段与已检出病程文书，按实际查房事实处理，不提供代写复制。",
        subcategory="rounds",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-02-01-02",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="上级医师首次查房记录",
        guidance_action_label="查看依据",
        default_guidance="请核对入院后72小时内上级医师首次查房缺失情况与已检出文书，不提供代写复制。",
        subcategory="rounds",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-02-01-03",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="病情稳定阶段上级医师查房病程",
        guidance_action_label="查看依据",
        default_guidance="请核对病情稳定阶段查房缺失间隔日期与已检出病程记录，不提供代写复制。",
        subcategory="rounds",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-02-01-04",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="病重期间查房病程记录",
        guidance_action_label="查看依据",
        default_guidance="请核对病重医嘱期间缺失日期与已检出病程记录，不提供代写复制。",
        subcategory="rounds",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-02-01-05",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="病危期间每日病程及病情变化记录",
        guidance_action_label="查看依据",
        default_guidance="请核对病危医嘱期间缺失日期、病情变化时点与已检出病程记录，不提供代写复制。",
        subcategory="rounds",
    ),
    # 3 doc/window timeliness rules (LX0609-09-02-01 temporarily paused in _PAUSED_REMEDIATION_COPY_SPECS)
    RemediationCopyRuleSpec(
        rule_id="LX0609-08-02-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="出院前一天或当天病程记录",
        guidance_action_label="核对时间依据",
        default_guidance="请核对出院日期核查窗口及已有病程记录，不提供代写复制。",
        subcategory="doc_window_timeliness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-10-01-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="经治医师变更交接班记录",
        guidance_action_label="核对时间依据",
        default_guidance="请核对经治医师变更时间、24小时窗口及已有交班/接班记录，不提供代写复制。",
        subcategory="doc_window_timeliness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-10-02-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="转科后24小时转出和转入记录时限",
        guidance_action_label="核对时间依据",
        default_guidance="请核对转科医嘱时间、24小时时间窗口及已有转出/转入记录；转科资料片段仅在 LX0609-10-02-02 提供。",
        subcategory="doc_window_timeliness",
    ),
    # 2 antimicrobial prerequisite rules
    RemediationCopyRuleSpec(
        rule_id="LX0609-05-01-04",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="重点抗菌药物使用前病原学送检证明",
        guidance_action_label="查看依据",
        default_guidance="请通过依据入口核对病原学检验申请、送检原始记录及抗菌药物启用时间，不提供代写复制。",
        subcategory="antimicrobial_prerequisite",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-05-01-06",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="特殊级抗菌药物专家会诊或查房证明",
        guidance_action_label="查看依据",
        default_guidance="请通过依据入口核对特殊级抗菌药物启用前的专家会诊或查房原始记录，不提供代写复制。",
        subcategory="antimicrobial_prerequisite",
    ),
    # 8 promoted non-surgery rules (guidance_only; LX0609-04-02-09 temporarily paused in _PAUSED_REMEDIATION_COPY_SPECS)
    RemediationCopyRuleSpec(
        rule_id="LX0609-10-04-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="住院超过30天阶段小结",
        guidance_action_label="核对时间依据",
        default_guidance="请核对住院满30天各周期的阶段小结及可替代的交接班/转科记录时间依据，不提供代写复制。",
        subcategory="doc_window_timeliness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-01-03",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="CT/MRI检查报告单完整性",
        guidance_action_label="查看依据",
        default_guidance="请核对已执行CT/MRI检查对应的正式影像报告单归档及发布状态，不提供报告内容代写复制。",
        subcategory="report_completeness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-03-02",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="微生物培养检验报告单完整性",
        guidance_action_label="查看依据",
        default_guidance="请核对已执行微生物培养对应的正式检验报告单归档与审核状态，不提供报告内容代写复制。",
        subcategory="report_completeness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-02-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="病理检查报告单完整性",
        guidance_action_label="查看依据",
        default_guidance="请核对已执行病理检查对应的正式病理报告单归档与审核状态，不提供报告内容代写复制。",
        subcategory="report_completeness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-03-05",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="住院超48小时血常规检验结果",
        guidance_action_label="查看依据",
        default_guidance="请核对住院超过48小时的完整血常规检验报告或可核验的门诊转抄依据，不提供检验结果代写复制。",
        subcategory="report_completeness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-06-03-06",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="住院超48小时尿常规检验结果",
        guidance_action_label="查看依据",
        default_guidance="请核对住院超过48小时的完整尿常规检验报告或可核验的门诊转抄依据，不提供检验结果代写复制。",
        subcategory="report_completeness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-09-01-02",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="抢救记录内容完整性",
        guidance_action_label="查看依据",
        default_guidance="请逐份核对抢救记录中缺失的病情变化、抢救时间、抢救措施、抢救结果及参加人员姓名职称要素，按实际事实补充，不提供代写复制。",
        subcategory="document_content_completeness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-08-01-05",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="出院记录诊疗经过完整性",
        guidance_action_label="查看依据",
        default_guidance="请核对出院记录诊疗经过中缺失的诊疗措施、病情演变、疗效转归及重要住院事件（手术、病理、输血、抢救、转科、危急值），按实际住院事实补充，不提供代写复制。",
        subcategory="document_content_completeness",
    ),
    # 1 promoted surgery/anesthesia rule (guidance_only)
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-04-03",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="麻醉记录单",
        guidance_action_label="查看依据",
        default_guidance="请核对非局麻手术对应的正式麻醉记录单归档及麻醉方式、用药与生命体征记录，不提供麻醉记录代写复制。",
        subcategory="surgery_document_presence",
    ),
    # 7 restored consultation & perioperative rules (guidance_only)
    RemediationCopyRuleSpec(
        rule_id="LX0609-03-01-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="请会诊执行记录",
        guidance_action_label="查看依据",
        default_guidance="请逐次核对已执行的有效会诊医嘱与请会诊执行记录的对应关系，补齐缺失的请会诊执行记录，不得借用同次住院其他会诊记录，不提供代写复制。",
        subcategory="consultation_record_presence",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-03-01-04",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="会诊建议落实病程或医嘱记录",
        guidance_action_label="查看依据",
        default_guidance="请逐项核对请会诊执行记录中的具体诊疗建议与会诊前3天至会诊后24小时内的对应医嘱、检查检验或病程落实证据（延续/维持原治疗可核对更早开立的在院有效医嘱）；确因病情或患者意愿不采纳或暂缓时，请在病程或出院记录中写明具体合理原因，不提供代写复制。",
        subcategory="consultation_execution",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-01-03",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="四级手术术前多学科讨论记录",
        guidance_action_label="查看依据",
        default_guidance="请核对四级手术对应的术前讨论参加人员与多学科实际参与记录，确认至少两个不同临床科室实际参与讨论，不提供代写复制。",
        subcategory="surgery_document_presence",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-01-04",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="术前小结内容完整性",
        guidance_action_label="查看依据",
        default_guidance="请核对术前小结中缺失的简要病情、术前诊断、手术指征、拟施手术和麻醉方式、注意事项及术者术前查看患者情况，按实际诊疗事实补充，不提供代写复制。",
        subcategory="document_content_completeness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-01-05",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="术前讨论记录内容完整性",
        guidance_action_label="查看依据",
        default_guidance="请核对术前讨论记录中缺失的术前准备、手术方案、风险防范、参加人员及职称、具体讨论意见、主持人小结、讨论日期及记录者签名，按实际讨论事实补充，不提供代写复制。",
        subcategory="document_content_completeness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-05-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="术后连续三天病程及术者查房记录",
        guidance_action_label="查看依据",
        default_guidance="请核对术后连续三天病程缺失日期及术者术后查房记录，按实际查房事实处理，不提供代写复制。",
        subcategory="rounds",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-05-02",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="术后三天内上级医师查房记录",
        guidance_action_label="查看依据",
        default_guidance="请核对术后72小时内上级医师查看病人记录与已检出病程文书，按实际查房事实处理，不提供代写复制。",
        subcategory="rounds",
    ),
)

# 暂时停用的死亡相关规则配置在此完整保留，恢复启用时迁回对应分组即可。
_PAUSED_REMEDIATION_COPY_SPECS: tuple[RemediationCopyRuleSpec, ...] = (
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-02-08",
        group="A",
        mode="copy_supplement",
        copy_button_label=COPY_BUTTON_LABEL_A,
        target_location="死亡记录死亡时间",
        guidance_action_label="查看依据",
        default_guidance="请仅依据本次住院无冲突的权威死亡时间补充死亡日期和时刻；严禁以记录时间、提交时间或签名时间替代死亡时间。",
        subcategory="death_time",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-02-06",
        group="C",
        mode="copy_verified_facts",
        copy_button_label=COPY_BUTTON_LABEL_C,
        target_location="死亡记录",
        guidance_action_label="查看依据",
        default_guidance="仅可复制已核实的诊疗经过、抢救记录及无冲突死亡时间用于分区填写，不能替代完整死亡记录书写。",
        subcategory="death_record",
        snippet_only_notice="以下仅提供已核实的诊疗经过、抢救记录与无冲突死亡时间片段，供对照填写对应栏目，不能替代完整死亡记录。",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-09-02-01",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="死亡病历讨论记录",
        guidance_action_label="核对时间依据",
        default_guidance="请核对缺失文书、死亡后7天时间窗口及已有相关记录，不提供代写复制。",
        subcategory="doc_window_timeliness",
    ),
    RemediationCopyRuleSpec(
        rule_id="LX0609-04-02-09",
        group="D",
        mode="guidance_only",
        copy_button_label=COPY_BUTTON_LABEL_D,
        target_location="死亡记录24小时完成时限",
        guidance_action_label="核对时间依据",
        default_guidance="请核对患者实际死亡时间、死亡记录完成时间及24小时时限依据，不提供代写复制，严禁倒签时间。",
        subcategory="timeliness",
    ),
)

ALL_REMEDIATION_COPY_SPECS: tuple[RemediationCopyRuleSpec, ...] = (
    *_GROUP_A_SPECS,
    *_GROUP_B_SPECS,
    *_GROUP_C_SPECS,
    *_GROUP_D_SPECS,
)

REMEDIATION_COPY_REGISTRY: dict[str, RemediationCopyRuleSpec] = {
    spec.rule_id: spec for spec in ALL_REMEDIATION_COPY_SPECS
}

REMEDIATION_COPY_RULE_IDS: frozenset[str] = frozenset(REMEDIATION_COPY_REGISTRY)

if len(ALL_REMEDIATION_COPY_SPECS) != 55 or len(REMEDIATION_COPY_REGISTRY) != 55:
    raise RuntimeError("LX0609 remediation-copy registry must contain exactly 55 unique rules")


def get_remediation_copy_rule_spec(rule_id: str) -> RemediationCopyRuleSpec | None:
    normalized = str(rule_id or "").strip().upper()
    return REMEDIATION_COPY_REGISTRY.get(normalized)


def default_enabled_luxian_0609_rule_ids() -> frozenset[str]:
    """从唯一规则总表投影当前默认启用的 55 条正式规则编号。"""
    return frozenset(
        entry.rule_id
        for entry in load_luxian_0609_rule_master()
        if entry.implementation_status == "active"
        and entry.phase_status == "phase_1_target"
        and entry.release_scope != "acceptance_only"
    )


def validate_remediation_copy_registry_against_rule_master() -> None:
    """校验 55 条注册表与唯一规则总表默认启用范围完全一致。"""
    master_ids = default_enabled_luxian_0609_rule_ids()
    if REMEDIATION_COPY_RULE_IDS != master_ids:
        missing = sorted(master_ids - REMEDIATION_COPY_RULE_IDS)
        extra = sorted(REMEDIATION_COPY_RULE_IDS - master_ids)
        raise RuntimeError(
            f"LX0609 remediation-copy registry mismatch: missing={missing}, extra={extra}"
        )
    group_counts = {
        group: sum(1 for spec in ALL_REMEDIATION_COPY_SPECS if spec.group == group)
        for group in ("A", "B", "C", "D")
    }
    if group_counts != {"A": 6, "B": 12, "C": 6, "D": 31}:
        raise RuntimeError(f"LX0609 remediation-copy group counts invalid: {group_counts}")

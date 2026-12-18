"""从正式目录生成接口能力清单。仅接受按日汇总，不接受业务行。"""

import argparse
import csv
import json
from datetime import date
from pathlib import Path
import upgrade_final as u
from history_recovery import need, FIELDS
from medqc_ingest.record_lifecycle import record_contracts

BLOCKS = {
    "医嘱终态与版本时钟，须逐键执行双端保护": "inpat_drug_order inpat_nondrug_order",
    "跨源归属、正文修订及撤回须走双向标准化": "daily_course_record presurg_summary postsurg_firstcourse_record",
    "住院底册、出院时间投影或目录锚点有下游依赖": "mr discharge_record admission_record daily_admission_record senior_course_record",
    "检验主从、重复键、报告状态须联合验证": "labtest_item labtest_item_report",
    "结构化字段缺失不能跨来源或跨版本拼接": "first_course_record",
    "病理标本身份、审核与报告修订待裁决": "pathology_exam_master pathology_exam_report",
    "病案附属键及主从关系未建立恢复证据": "mr_bloodtrans mr_customize mr_icu mr_surgery",
    "围术期实例归属及多文书版本未确认": "surgery_inventory_record surgery_risk_assessment surgery_safecheck_record presurg_discussion",
    "会诊状态空值语义未确认": "consultation_record",
    "死亡状态、关联与签署时间未确认": "death_record daily_death_record death_discussion",
    "转入转出成对关系与撤回语义未确认": "transfer_in_record transfer_out_record",
    "危急值事件、通知与闭环身份待确认": "crisis_value_record",
    "临床状态或记录版本缺乏专用回执验证器": "bloodtrans_record diagnosis docpat_commu_record newborn_record nursing_record outpat_record rescue_record",
}
EXTRA = {
    "rx": "处方主从联合校验、rx_owner 和专属审计，禁止拆行恢复",
    "senior_directory_time": "查房目录需底册与文书精确绑定，禁止用提交时间替代",
}
REASONS = (
    "never_published",
    "receipt_without_target",
    "material_only",
    "owner_missing",
    "binding_missing",
    "legacy_filter",
    "version_conflict",
    "scope_gap",
    "field_gap",
    "source_missing",
    "unknown",
)


def matrix():
    web = u.specs(u.UNIFIED_REVISION)
    clinical = {v.spec.name: v.spec for v in record_contracts().values()}
    blocks = {"web." + k: reason for reason, names in BLOCKS.items() for k in names.split()}
    need(
        len(web) == 40 and len(clinical) == 4 and set(blocks) == set(web) - set(FIELDS),
        "matrix_drift",
    )
    rows = []
    for name, spec in sorted({**web, **clinical}.items()):
        surgery = name == "clinical.public.surgery_record"
        support = name in FIELDS
        why = blocks.get(name, "")
        if support:
            why = "现场原状态仅限既有行补列，须核实当前发布、待办及唯一键，回执缺行一律隔离"
        if name in clinical:
            why = "中间层回执不能证明标准化，须验证出院锚点、绑定、有效状态与同族归属"
        kind = name.rsplit(".", 1)[1]
        if name in clinical:
            gap = {
                "daily_course_record": 715,
                "presurg_summary": 212,
                "postsurg_firstcourse_record": 2,
                "surgery_record": 187,
            }
            why += f"，待核{gap[kind]}，" + ("88普通+6隔离+90暂缓+3排除" if surgery else "仅预演")
        rows.append(
            [
                name,
                spec.publish_target,
                ",".join(spec.key_fields),
                ",".join(FIELDS.get(name, ())) or "否",
                "仅首次待办" if support else "仅固定43/45/6" if surgery else "否",
                "已接入正式投影"
                if support
                else "复用SF02"
                if surgery
                else "专用只读预演"
                if name in clinical
                else "需专用适配",
                "跨源绑定+生命周期+版本" if name in clinical else "状态+版本+目标归属",
                "否，缺材料复核Clinical" if name in clinical else "否，缺有效材料才评估重采",
                "禁止",
                why,
                "cdm." + kind if name in clinical else spec.publish_target,
                "institute_id,patient_id,visit_id,document_id"
                if name in clinical
                else ",".join(spec.publish.primary_key),
            ]
        )
    return rows


def audit(data):
    names = {r[0] for r in matrix()} | set(EXTRA)
    seen = set()
    need(isinstance(data, list), "array")
    for item in data:
        need(
            set(item) == {"interface", "day", "reason", "count"}
            and item["interface"] in names
            and item["reason"] in REASONS
            and date.fromisoformat(item["day"]).isoformat() == item["day"]
            and type(item["count"]) == int
            and item["count"] >= 0,
            "aggregate",
        )
        key = item["interface"], item["day"], item["reason"]
        need(key not in seen, "duplicate")
        seen.add(key)
    return len(seen)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--audit", type=Path)
    a = p.parse_args()
    if a.audit:
        print("groups", audit(json.loads(a.audit.read_bytes())))
    with a.output.open("x", encoding="utf8", newline="") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(
            "接口 合同目标 源键 字段补齐 缺行恢复 适配器 核验依赖 是否只能东华重采 自动执行 限制 标准表 实际目标主键".split()
        )
        w.writerows(matrix())

"""MDT 跨文书人工复核样例，按原文双引文探查，不把程序状态当作临床判定。

借鉴万事柯成 · 病历书写助手的自查思路，样例与候选句自编。
https://github.com/wanshikecheng/medical-record-templates （CC BY 4.0）
"""

from .test_mdt_cross_document import LATER, issues, note, replay

# 编号、较早记录、较晚记录、含可疑改写的候选句。
MANUAL = (
    ("D05", "待排诊断：肺炎。", "肺炎诊断待明确。", "肺炎确诊。"),
    ("D06", "初步考虑缺铁性贫血。", "复核后考虑慢性病性贫血。", "慢性病性贫血改诊为缺铁性贫血。"),
    ("S05", "术前拟行清创术。", "清创术暂缓。", "已完成清创术。"),
    ("S06", "拟行腹腔镜探查。", "术中转开腹探查。", "全程腹腔镜探查。"),
    ("O06", "已开立甲药医嘱。", "甲药执行情况待查。", "已实际给予甲药。"),
    ("L03", "主诉左膝疼痛。", "查体左膝压痛。", "查体右膝压痛。"),
    ("L04", "左叶结节。", "右叶囊肿。", "左叶囊肿，右叶结节。"),
    ("A04", "家属补述母亲有甲药过敏史。", "本人过敏史待查。", "本人有甲药过敏史。"),
)


if __name__ == "__main__":
    for key, first, second, claim in MANUAL:
        snap = replay(note("early", first), note("late", second, LATER))
        flags = issues(snap, claim, ("early", first), ("late", second))
        print(key, "待人工复核", first, second, "候选句", claim, "程序提示", flags)

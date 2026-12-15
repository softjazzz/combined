"""第 9 节文书核对提示。仅读取本次截止前可见的文书与报告。"""

import re

from .snapshot import Snapshot
from .sources import SourceSet

_PATH_TABLE = "pathology_exam_report"
_SENT = re.compile(
    r"(?:^|[，,])(?:(?:手术记录|手术经过|标本处理)[:：])?(?:术中)?"
    r"(?:切除|留取|已将|将)?标本(?:已|并)?送(?:病理(?:检查)?|病检)(?:[，,]|$)"
)
_UNCERTAIN = re.compile(
    r"拟|计划|建议|待|若|如需|是否|拒绝|取消|既往|上次|外院|[?？]|(?:未|不)(?:予|能|再)?(?:送|执行|完成)"
)
_RESULT = re.compile(r"(?:病理|病检)(?:报告|诊断|结果|回报|示|提示|证实|为|[:：])")
_PATH_EXAM = re.compile(r"病理|病检|活检")


def _sent_specimen(text: str) -> bool:
    # 只取手术记录中明确的送检表述，不从术式、取材或笼统的「送检」推断。
    for sentence in re.split(r"[。；;\n]", text):
        sentence = "".join(sentence.split())
        if _SENT.search(sentence) and not _UNCERTAIN.search(sentence):
            return True
    return False


def document_gaps(snapshot: Snapshot, sources: SourceSet) -> list[str]:
    operations = []
    postoperative = []
    for doc in snapshot.documents:
        kind = doc["document_type"]
        if kind == "surgery_record":
            operations.append(doc)
        elif kind == "postsurg_firstcourse_record":
            postoperative.append(doc)
        elif kind == "operation_record" or "手术记录" in doc["title"]:
            return []

    # 快照不提供台次关联键，合并文书也未保留每个别名的文书类型。
    if len(operations) > 1 or len(postoperative) > 1:
        return []
    if any(d.get("aliases") or d.get("projection_incomplete") for d in operations + postoperative):
        return []
    if not operations:
        return ["已见术后首次病程记录，截止前未见手术记录，请核对手术文书。"] if postoperative else []
    if not _sent_specimen(operations[0]["content"]):
        return []

    # 任何可能相关的报告或病程转述都足以停止提示，不按时间远近配对。
    for report in sources.exams:
        if report.get("source_table") == _PATH_TABLE or _PATH_EXAM.search(
            report.get("exam_name", "") + report.get("conclusion", "")
        ):
            return []
    if any(_PATH_EXAM.search(row.get("item_name", "")) for row in sources.labs):
        return []
    if any(_RESULT.search(d["content"]) for d in snapshot.documents):
        return []
    if _PATH_TABLE in sources.missing_tables:
        return ["手术记录载有标本送病理，病理报告来源不可用，请核对原始报告。"]
    return ["手术记录载有标本送病理，截止前未见病理报告，请核对报告是否已回。"]

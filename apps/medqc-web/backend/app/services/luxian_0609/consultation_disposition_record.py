"""只核对申请科室如何记载会诊意见的处置，不读取医嘱或推断实际执行。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
from time import perf_counter
from typing import Any, Mapping, Sequence

from .llm_prompt_privacy import classify_luxian_0609_llm_call_failure
from .execution_time_budget import follow_up_fits
from .llm_prompt_privacy import describe_luxian_0609_llm_parse_failure, redact_luxian_0609_patient_privacy
from .structured_output import structured_output_kwargs
from .transfusion_order_trigger import _json_response_object, _usage


logger = logging.getLogger(__name__)

RULE_ID = "LX0609-03-01-05"
SCHEMA_VERSION = "consultation-disposition-record-v2"
_KINDS = frozenset(
    {"performed", "planned", "declined", "generic", "missing", "unknown"}
)
_SPECIFIC = frozenset({"performed", "planned", "declined"})
_GENERIC = re.compile(
    r"^(?:以上|均|已|予以|予|现|其余|余|全部|一律|处理|治疗|继续|遵执|遵照|遵嘱|遵医嘱|遵会诊意见|遵意见|执行|按会诊意见|按意见|落实|办理|照办|同前|上述治疗|当前治疗|方案|康复理疗|康复治疗|对症|[，,。；;：:！!\s])+$"
)
_GENERIC_REMAINDER = re.compile(
    r"(?:其余|其他|余下|余)(?:建议|意见|处理|治疗)?(?:均|已|予以|予)?(?:遵嘱|遵照|遵医嘱|遵会诊意见|按会诊意见|按建议)"
)
_OPINION_ROLE_LABEL = r"(?:会诊意见|会诊建议|建议)[:：]?"
_FEEDBACK_ROLE_LABEL = r"(?:我科处理|本科室反馈|申请科室处置)[:：]"
_ROLE_SENTENCE_BOUNDARY = "。．.！!？?；;"


@dataclass(frozen=True)
class DispositionRecordOutcome:
    status: str
    reason: str
    fact_refs: tuple[str, ...] = ()
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    generic_feedback_refs: tuple[str, ...] = ()


def _normalized(value: str) -> str:
    return re.sub(r"\s+", "", value)


def _has_complete_generic_feedback(source: str, role: Mapping[str, Any]) -> bool:
    """独立证据仅取能用已知角色边界无缺口复原全文的笼统回应。"""
    opinions, responses = role["opinion_quotes"], role["feedback_quotes"]
    if len(opinions) != 1 or len(responses) != 1:
        return False
    opinion = re.sub(rf"^{_OPINION_ROLE_LABEL}", "", _normalized(opinions[0])).rstrip(_ROLE_SENTENCE_BOUNDARY)
    response = re.sub(rf"^{_FEEDBACK_ROLE_LABEL}", "", _normalized(responses[0])).strip(_ROLE_SENTENCE_BOUNDARY)
    if (
        not opinion
        or any(char in _ROLE_SENTENCE_BOUNDARY + "，,：:" for char in opinion)
        or not any(char.isalnum() for char in response)
        or not _GENERIC.fullmatch(response)
    ):
        return False
    # 意见须为单句；两段之间只允许句读或明确回应栏目，禁止把漏摘的处置夹在中间。
    boundary = rf"(?:[{_ROLE_SENTENCE_BOUNDARY}]+(?:{_FEEDBACK_ROLE_LABEL})?|{_FEEDBACK_ROLE_LABEL})"
    return bool(re.fullmatch(
        rf"(?:请?会诊执行记录[；;])?{_OPINION_ROLE_LABEL}{re.escape(opinion)}"
        rf"{boundary}{re.escape(response)}[{_ROLE_SENTENCE_BOUNDARY}]*",
        _normalized(source),
    ))


_MIN_SPLIT_SEGMENT_CHARS = 4


def _split_into_source_segments(quote: str, source: str) -> list[str] | None:
    """把模型拼接的引文按原文顺序拆回若干逐字连续片段；无法完整拆分时返回 None。

    模型偶尔把被其他文字隔开的两段意见拼成一条引文（中间跳过本科室回应）。
    每段都从原文逐字截取、按位置递增且不少于 4 字，不接受原文没有的任何文字，
    只把一条拼接引文还原为多条连续引文，引文须逐字来自原文的合同不变。
    """

    positions = [index for index, char in enumerate(source) if not char.isspace()]
    compact_source = "".join(source[index] for index in positions)
    compact_quote = _normalized(quote)
    if not compact_quote or not compact_source:
        return None
    segments: list[str] = []
    quote_at = source_at = 0
    while quote_at < len(compact_quote):
        best_start, best_length = -1, 0
        # 在已用位置之后寻找能匹配的最长前缀，保证片段顺序与原文一致。
        for length in range(len(compact_quote) - quote_at, _MIN_SPLIT_SEGMENT_CHARS - 1, -1):
            found = compact_source.find(compact_quote[quote_at:quote_at + length], source_at)
            if found >= 0:
                best_start, best_length = found, length
                break
        if best_length < _MIN_SPLIT_SEGMENT_CHARS:
            return None
        start, end = positions[best_start], positions[best_start + best_length - 1] + 1
        segments.append(source[start:end])
        quote_at += best_length
        source_at = best_start + best_length
    return segments if len(segments) > 1 else None


def _restore_contiguous_quotes(quotes: Any, source: str) -> Any:
    """仅对不在原文中的拼接引文尝试拆分；其他输入原样返回交由原校验处理。"""

    if not isinstance(quotes, list):
        return quotes
    restored: list[Any] = []
    for quote in quotes:
        if isinstance(quote, str) and quote and _normalized(quote) not in _normalized(source):
            segments = _split_into_source_segments(quote, source)
            if segments is not None:
                restored.extend(segments)
                continue
        restored.append(quote)
    return restored


# 长段落由模型给出首尾锚点，程序在原文中取整段：flash 模型逐字照抄约 400 字的
# 会诊意见时会混入前文句子并陷入复读（C11 真实复验 8 次失败 6 次）。
# 锚点不设长度上限：模型常把整段原文放进 start，只要逐字且唯一即可定位。
_MIN_ANCHOR_CHARS = 4
# 模型把整段放进 start 时会用省略号略去中段（C09 会诊记录 9：start 149 字，
# 省略号前 22 字、后 124 字均逐字来自原文）。开头锚点只取省略号之前、结尾锚点
# 只取最后一个省略号之后，切出的部分仍须逐字、唯一且不少于 4 字。
_ANCHOR_ELLIPSIS = re.compile(r"\.{2,}|…+|。{3,}|·{3,}")


def _resolve_anchor_quote(anchor: Any, source: str) -> str | None:
    """按首尾锚点从原文截取连续段落；锚点须逐字来自原文且开头锚点唯一，否则返回 None。

    结尾锚点取开头之后第一次出现的位置，段落只会截短不会越界拼接；
    截出的文字逐字来自原文，引文合同不变。
    """

    if not isinstance(anchor, dict) or set(anchor) != {"start", "end"}:
        return None
    start, end = (_normalized(anchor[key]) if isinstance(anchor[key], str) else "" for key in ("start", "end"))
    start = _ANCHOR_ELLIPSIS.split(start)[0]
    end = _ANCHOR_ELLIPSIS.split(end)[-1]
    if not all(len(value) >= _MIN_ANCHOR_CHARS for value in (start, end)):
        return None
    positions = [index for index, char in enumerate(source) if not char.isspace()]
    compact_source = "".join(source[index] for index in positions)
    start_at = compact_source.find(start)
    if start_at < 0 or compact_source.find(start, start_at + 1) >= 0:
        return None
    # 短段落首尾锚点可重叠，但结尾不能早于开头锚点的末尾。
    end_at = compact_source.find(end, start_at)
    while 0 <= end_at and end_at + len(end) < start_at + len(start):
        end_at = compact_source.find(end, end_at + 1)
    if end_at < 0:
        return None
    return source[positions[start_at]:positions[end_at + len(end) - 1] + 1]


def _resolved_role_quotes(quotes: Any, source: str) -> Any:
    """锚点项还原为原文段落；字符串项沿用拼接引文还原。无法解析的项交由原校验拒收。"""

    if not isinstance(quotes, list):
        return quotes
    resolved = [
        _resolve_anchor_quote(quote, source) if isinstance(quote, dict) else quote
        for quote in quotes
    ]
    return _restore_contiguous_quotes(resolved, source)


def _grounded(quote: str, source: str) -> bool:
    return bool(
        quote and len(quote) <= 240 and _normalized(quote) in _normalized(source)
    )


def _model_documents(
    documents: Sequence[Mapping[str, str]],
) -> tuple[dict[str, str], ...]:
    """Prompt 与引文核验共用同一模型可见文本；原材料引用仍由外层绑定。"""
    return tuple(
        {
            **{key: document[key] for key in ("ref", "time") if key in document},
            "text": redact_luxian_0609_patient_privacy(document["text"]),
        }
        for document in documents
    )


_ACTION_GROUPS = ("medications", "examinations", "therapies", "other_actions")
# 第一阶段（角色与引文）协议违规时最多调用次数。
_OPINION_ATTEMPTS = 2


@dataclass(frozen=True)
class _ReviewIssue:
    reason: str
    position: str
    quote: str = ""
    hint: str = "须逐字复制单个连续原文片段，不得删去中间文字后拼接或改写"


class _ReviewViolation(ValueError):
    """收集可修正的落地问题，异常文本沿用原失败原因。"""

    def __init__(self, issues: Sequence[_ReviewIssue], *,
                 fallback: tuple[str, str, tuple[str, ...]] | None = None) -> None:
        super().__init__(issues[0].reason)
        self.issues = tuple(issues)
        self.fallback = fallback

    def safe_log_codes(self) -> str:
        # ref、引文和补核提示都可能含原文，日志只使用解析器原因对应的固定代码。
        codes = {
            "invalid opinion identity": "unexpected_or_duplicate_document_ref",
            "incomplete opinion document coverage": "missing_document_ref",
            "missing opinion text": "missing_opinion_quote",
            "role quotes not grounded": "ungrounded_role_quote",
            "incomplete document coverage": "invalid_document_coverage",
            "incomplete action coverage": "incomplete_action_coverage",
            "merged followup action": "merged_followup_action",
            "generic feedback hint": "generic_feedback_hint",
        }
        return ",".join(sorted({codes.get(issue.reason, "other_review_issue") for issue in self.issues}))


def _review_response_parts(response: Any) -> tuple[Any, Any]:
    if not isinstance(response, Mapping):
        return None, None
    choices = response.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        message = choices[0].get("message")
        return (message.get("content") if isinstance(message, Mapping) else None,
                choices[0].get("finish_reason"))
    return response.get("content", response.get("text")), response.get("finish_reason")


def _review_retry_prompt(prompt: str, error: Exception, response: Any, marker: str) -> str:
    """仅补核附加有界、解码并脱敏的旧输出；首次提示不变。"""
    content, finish = _review_response_parts(response)
    if finish == "length":
        hint = "上次输出超长被截断。请输出完整JSON，引文只取最短必要的连续原文，避免复读或长段照抄。"
    else:
        details = []
        for issue in getattr(error, "issues", ())[:8]:
            quote = redact_luxian_0609_patient_privacy(issue.quote)
            shown = f"以「{quote[:60]}」开头" if len(quote) > 60 else f"「{quote}」"
            details.append(redact_luxian_0609_patient_privacy(
                f"{issue.position}：{shown}；{issue.reason}；{issue.hint}"))
        hint = "上次校验失败：" + ("；".join(details) or
            f"{str(error)}；检查规定的结构、字段和枚举，重新输出完整JSON")
        try:
            previous = json.dumps(json.loads(content), ensure_ascii=False)
        except (ValueError, TypeError):
            previous = ""
        previous = redact_luxian_0609_patient_privacy(previous)
        if previous and len(previous) <= 24000:
            hint += "。上次输出仅作修正参考，不是原文资料：PREVIOUS_OUTPUT=" + previous
    return prompt.replace(marker, "\n" + hint + "\n" + marker, 1)


def _required_followups(opinions: Sequence[str]) -> tuple[str, ...]:
    """显式复查项目必须单独核对；不据此推断是否执行或触发条件。"""
    targets = []
    for opinion in opinions:
        for clause in re.split(r"[，,；;。]", opinion):
            for match in re.finditer(r"复查([^，,；;。]{1,80})", clause):
                if re.search(
                    r"必要时|酌情|若|如|视情况|无需|无须|不必|不需|不用|暂不|不再",
                    clause[: match.start()],
                ):
                    continue
                tail = re.split(
                    r"以便|以|了解|明确|评估|根据|结合|后|并|再", match[1], maxsplit=1
                )[0]
                targets.extend(
                    name.strip() for name in re.split(r"[、及]", tail) if name.strip()
                )
    return tuple(dict.fromkeys(targets))


def build_prompt(documents: Sequence[Mapping[str, Any]]) -> str:
    return (
        "逐项核对会诊意见的书面处置，不判断医嘱或实际执行。输入已分开会诊医师意见和本科室反馈。\n"
        "分别扫描四类动作：medications用药，examinations检查检验和复查，therapies具体治疗操作，"
        "other_actions会诊、随访及其他具体安排。每个独立动作列一项，不能遗漏没有反馈的建议。\n"
        "给予某药一周后复查CT有两个动作：给药属于medications，复查CT属于examinations；"
        "只记录加药不能证明已写复查安排。同一治疗的部位、穴位、剂量和目的不是独立动作；"
        "required_followups列出了意见中显式提出的复查项目，须逐项放入examinations核对；不能并进medications。"
        "明确二选一方案按一项核对，具体选择其中一种即可。必要时等触发条件不明的动作不纳入。\n"
        "每项action_quote取opinion_quotes中的连续原话，不超过240字；feedback_quote只取feedback_quotes中"
        "与该项对应的连续反馈原话。严禁用会诊医师的建议证明本科室已经记载处置。\n"
        "feedback_kind取performed/planned/declined/generic/missing/unknown：具体处理为performed，明确具体安排为planned，"
        "写明不采纳或暂缓项目及原因（包括患者拒绝）为declined；只写遵照执行、对症治疗、康复理疗为generic；"
        "完全未说明该项处置为missing，无法对应为unknown。安排不代表已经执行。\n"
        "继续上述药物治疗仅在所指方案唯一明确时可计入，referent_quote摘所指原话，否则为空。"
        "所有引文不超过240字，不得拼接或改写。missing的feedback_quote为空；generic须引用笼统回应；"
        "generic/missing/unknown的referent_quote为空。\n"
        "每个ref恰好一次，每项动作只放一类；非目标或无建议时四类均为空数组。"
        "\nROLE_FACTS_JSON="
        + json.dumps(
            [
                {**d, "required_followups": _required_followups(d["opinion_quotes"])}
                for d in documents
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n资料结束。现在只输出以下结构的JSON对象，保持字段名，不返回说明或其他结构："
        f'{{"schema_version":"{SCHEMA_VERSION}","documents":['
        '{"ref":"输入ref","medications":[],"examinations":[],"therapies":[],"other_actions":['
        '{"action_quote":"建议原话","feedback_quote":"反馈原话","feedback_kind":"generic","referent_quote":""}]}]}。'
    )


def _payload(response: Mapping[str, Any]) -> Any:
    choices = response.get("choices")
    if choices is not None:
        if choices[0].get("finish_reason") not in {None, "stop"}:
            raise ValueError("incomplete response")
        content = choices[0]["message"]["content"]
    else:
        content = response.get("content", response.get("text"))
    return _json_response_object(content)


def _in_quotes(quote: str, sources: Sequence[str]) -> bool:
    return any(_grounded(quote, source) for source in sources)


def parse_facts(
    response: Mapping[str, Any],
    documents: Sequence[Mapping[str, str]],
    roles: Mapping[str, Mapping[str, Any]],
    *, review_issues: list[_ReviewIssue] | None = None,
    rechecked: bool = False,
) -> tuple[str, str, tuple[str, ...]]:
    outcome = _parse_facts(
        response, documents, roles, review_issues=review_issues, rechecked=rechecked,
    )
    return outcome.status, outcome.reason, outcome.fact_refs


def _parse_facts(
    response: Mapping[str, Any],
    documents: Sequence[Mapping[str, str]],
    roles: Mapping[str, Mapping[str, Any]],
    *, review_issues: list[_ReviewIssue] | None = None,
    rechecked: bool = False,
) -> DispositionRecordOutcome:
    """身份和覆盖仍整批严格校验；独立文书失败不能覆盖已核验的缺陷。

    rechecked=True 表示本次是补核后的输出：词表提示已经交模型复核过，不再据此改判。
    """
    payload = _payload(response)
    if (not isinstance(payload, dict)
        or set(payload) != {"schema_version", "documents"}
        or payload["schema_version"] != SCHEMA_VERSION
        or not isinstance(payload["documents"], list)):
        raise ValueError("invalid response schema")
    expected = {document["ref"]: document for document in documents}
    items = payload["documents"]
    if not all(isinstance(item, dict) and isinstance(item.get("ref"), str) for item in items):
        raise ValueError("incomplete document coverage")
    refs = [item["ref"] for item in items]
    if len(items) != len(expected) or set(refs) != set(expected):
        issues = [
            _ReviewIssue("incomplete document coverage", f"documents.ref={ref}", ref,
                         f"出现{refs.count(ref)}次；每个输入ref须恰好返回一次，补齐遗漏并删除重复或越界ref")
            for ref in dict.fromkeys([*expected, *refs])
            if refs.count(ref) != 1 or ref not in expected
        ]
        raise _ReviewViolation(issues)
    outcomes = []
    invalid = False
    for item in items:
        ref = item["ref"]
        try:
            outcomes.append(_parse_document_facts(
                {"content": json.dumps({"schema_version": SCHEMA_VERSION, "documents": [item]})},
                (expected[ref],), {ref: roles[ref]}, review_issues=review_issues,
                rechecked=rechecked,
            ))
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            invalid = True
    defects = tuple(ref for item in outcomes if item.status == "non_compliant" for ref in item.fact_refs)
    if defects:
        return DispositionRecordOutcome(
            "non_compliant", "requirement_violated", defects,
            generic_feedback_refs=tuple(ref for item in outcomes for ref in item.generic_feedback_refs),
        )
    if invalid:
        raise ValueError("invalid document facts")
    for state, reason in (("data_gap", "semantic_extraction_unresolved"), ("compliant", "requirement_satisfied")):
        matching = [item for item in outcomes if item.status == state]
        if matching:
            return DispositionRecordOutcome(state, reason, tuple(ref for item in matching for ref in item.fact_refs))
    return DispositionRecordOutcome("not_applicable", "trigger_absent_complete")


def _parse_document_facts(
    response: Mapping[str, Any],
    documents: Sequence[Mapping[str, str]],
    roles: Mapping[str, Mapping[str, Any]],
    *, review_issues: list[_ReviewIssue] | None = None,
    rechecked: bool = False,
) -> DispositionRecordOutcome:
    payload = _payload(response)
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "documents"}
        or payload["schema_version"] != SCHEMA_VERSION
        or not isinstance(payload["documents"], list)
    ):
        raise ValueError("invalid response schema")
    sources = {d["ref"]: d["text"] for d in _model_documents(documents)}
    seen: set[str] = set()
    defects: list[str] = []
    generic_feedback_refs: list[str] = []
    applicable: list[str] = []
    unresolved = False
    for document in payload["documents"]:
        if not isinstance(document, dict) or set(document) != {"ref", *_ACTION_GROUPS}:
            raise ValueError("invalid document schema")
        ref = document["ref"]
        if not isinstance(ref, str) or ref not in sources or ref in seen:
            raise ValueError("invalid document identity")
        seen.add(ref)
        role = roles[ref]
        if not all(isinstance(document[group], list) for group in _ACTION_GROUPS):
            raise ValueError("invalid action groups")
        items = [(group, item) for group in _ACTION_GROUPS for item in document[group]]
        if role["scope"] != "ordinary" or role["suggestion_state"] != "present":
            if items:
                raise ValueError("unexpected action items")
            unresolved |= role["scope"] == "unknown" or (
                role["scope"] == "ordinary"
                and role["suggestion_state"] == "unavailable"
            )
            continue
        applicable.append(ref)
        if not items:
            if review_issues is not None:
                review_issues.append(_ReviewIssue("incomplete action coverage", f"ref={ref}.actions", "",
                    "逐项覆盖意见中的独立动作；无反馈的建议也须列项"))
            unresolved = True
            continue
        if len(items) > 24:
            raise ValueError("too many action items")
        actions: set[str] = set()
        required_followups = _required_followups(role["opinion_quotes"])
        covered_followups: set[str] = set()
        for item_index, (group, item) in enumerate(items, 1):
            if (
                not isinstance(item, dict)
                or set(item)
                != {"action_quote", "feedback_quote", "referent_quote", "feedback_kind"}
                or not all(isinstance(value, str) for value in item.values())
            ):
                raise ValueError("invalid action schema")
            action, feedback, referent, kind = (
                item[key]
                for key in (
                    "action_quote",
                    "feedback_quote",
                    "referent_quote",
                    "feedback_kind",
                )
            )
            if kind not in _KINDS:
                unresolved = True
                continue
            position = f"ref={ref}.{group}第{item_index}项"
            if review_issues is not None:
                for field, quote, valid in (
                    ("action_quote", action, _in_quotes(action, role["opinion_quotes"]) or _in_quotes(action, role["feedback_quotes"])),
                    ("feedback_quote", feedback, not feedback or _in_quotes(feedback, role["feedback_quotes"])),
                    ("referent_quote", referent, not referent or _in_quotes(referent, role["opinion_quotes"])),
                ):
                    if not valid:
                        review_issues.append(_ReviewIssue("role quotes not grounded", position + "." + field, quote,
                            "须逐字摘自对应角色引文的单个连续片段，不得拼接、改写或跨说话者借用"))
            if not _in_quotes(action, role["opinion_quotes"]):
                # 本科室后来新增的安排不属于本次会诊建议，不要求再次回应。
                unresolved |= not _in_quotes(action, role["feedback_quotes"])
                continue
            if (
                _in_quotes(action, role["feedback_quotes"])
                and _normalized(sources[ref]).count(_normalized(action)) < 2
            ):
                # 同一处本科室回应不能再被当作一条新会诊建议报告缺项。
                unresolved = True
                continue
            if "复查" in action and (
                group == "medications"
                or re.search(r"(?:给予|加用|服用|停用).+复查", action)
            ):
                # 给药与复查并成一项时复查的反馈无从单独核对：提示补核，仍未拆开则资料不足。
                if review_issues is not None:
                    review_issues.append(_ReviewIssue("merged followup action", position + ".action_quote", action,
                        "给药与复查是两个独立动作：复查须单独列入examinations并单独核对反馈"))
                unresolved = True
                continue
            if group == "examinations":
                covered_followups.update(
                    target
                    for target in required_followups
                    if _normalized(target) in _normalized(action)
                )
            key = _normalized(action)
            if key in actions:
                raise ValueError("duplicate action")
            actions.add(key)
            if (feedback and not _in_quotes(feedback, role["feedback_quotes"])) or (
                referent and not _in_quotes(referent, role["opinion_quotes"])
            ):
                unresolved = True
                continue
            if (
                feedback
                and _in_quotes(feedback, role["opinion_quotes"])
                and _normalized(sources[ref]).count(_normalized(feedback)) < 2
            ):
                unresolved = True
                continue
            if feedback and (
                _GENERIC.fullmatch(_normalized(feedback))
                or _GENERIC_REMAINDER.search(_normalized(feedback))
            ):
                if kind in {"generic", "missing"}:
                    # 模型自己判为未具体处置，原话又确是套话：缺陷，referent 不能借此升级。
                    defects.append(ref)
                    generic_feedback_refs.append(ref)
                    continue
                if not rechecked:
                    # 模型判为具体处置时，笼统回应词表只触发一次补核，不推翻模型判定
                    # （用户要求：正则不得否决模型结论）。例如“予某药抗感染，其余遵会诊意见”
                    # 对该药本身仍是具体处理。
                    if review_issues is not None:
                        review_issues.append(_ReviewIssue("generic feedback hint", position + ".feedback_kind", feedback,
                            "该反馈原话含“遵会诊意见执行”“其余遵嘱”等笼统回应：重新核对它是否写明了本项的具体处理；"
                            "未写明本项具体处理标generic，确有具体处理才保留performed/planned/declined"))
                    unresolved = True
                    continue
            if kind in _SPECIFIC:
                if not feedback:
                    unresolved = True
                    continue
            elif referent:
                unresolved = True
                continue
            if (kind == "generic" and not feedback) or (kind == "missing" and feedback):
                unresolved = True
                continue
            if kind in {"generic", "missing"}:
                defects.append(ref)
            if kind == "generic":
                generic_feedback_refs.append(ref)
            unresolved |= kind == "unknown"
        if review_issues is not None and set(required_followups) != covered_followups:
            for target in set(required_followups) - covered_followups:
                review_issues.append(_ReviewIssue("incomplete action coverage", f"ref={ref}.examinations", target,
                    "显式复查须单独列入examinations，不得并入用药动作；无反馈时仍列项"))
        # 复查项目由正则从意见中列出，只作覆盖提示；补核后仍未列入的以模型为准。
        unresolved |= not actions or (set(required_followups) != covered_followups and not rechecked)
    if seen != set(sources):
        raise _ReviewViolation([_ReviewIssue("incomplete document coverage", "documents.ref", "", "每个输入ref恰好返回一次，补齐遗漏并删除重复或越界ref")])
    if defects:
        return DispositionRecordOutcome(
            "non_compliant", "requirement_violated", tuple(dict.fromkeys(defects)),
            generic_feedback_refs=tuple(
                ref for ref in dict.fromkeys(generic_feedback_refs)
                if _has_complete_generic_feedback(sources[ref], roles[ref])
            ),
        )
    if unresolved:
        return DispositionRecordOutcome("data_gap", "semantic_extraction_unresolved", tuple(applicable))
    if applicable:
        return DispositionRecordOutcome("compliant", "requirement_satisfied", tuple(applicable))
    return DispositionRecordOutcome("not_applicable", "trigger_absent_complete")


def build_opinion_prompt(documents: Sequence[Mapping[str, str]]) -> str:
    return (
        "从会诊执行记录中区分两种说话者，只摘原文，不拆动作、不判断是否执行。\n"
        "opinion_quotes：普通专科会诊医师提出的诊治建议原文段落；不摘病史检查结果或本科室反馈。"
        "feedback_quotes：本科室对上述意见的处置回应原文段落，包括遵照执行、已处理、拟安排、患者拒绝等。"
        "注意我科处理之后通常是本科室反馈；谢邀、我科愿随访通常仍为会诊医师结语。"
        "没有我科处理等标题也可能已转入本科室回应，不能把会诊意见如下之后的全部文字都当作会诊建议。"
        "例如会诊建议甲药纠正贫血、乙药补铁，随后写患者用乙药后腹泻、暂不使用、拟加用甲药治疗："
        "前半段属于意见，后半段从患者用药反应到拟加用治疗整段属于本科室的具体处置回应；"
        "即使没有已执行字样，也必须完整摘入feedback_quotes，不能将拟加用再列为新建议。"
        "相反，会诊医师自己说建议拟加用某药仍是opinion_quotes；不能仅凭拟、建议或药名判断说话者。"
        "两组引文在正文中的位置不得重叠；同一种药分别出现在建议和回应中时，应分别摘录对应位置。"
        "两组每段都必须对应正文中的一个连续段落，不得拼接；分别不超过4000/2400字，每组最多8段。"
        "段落不超过60字时直接给原文字符串；超过60字时不要整段照抄，改给"
        '{"start":"段落开头约15字原文","end":"段落结尾约15字原文"}，'
        "start与end都须逐字复制原文、各至少4字（start只取开头约15字即可），start须在该份正文中只出现一次，"
        "程序会从start截到其后第一次出现的end。\n"
        "scope取ordinary/non_target/unknown：普通专科会诊为ordinary，术前邀请但有具体诊治意见也算；"
        "纯麻醉耐受评估、MDT、空模板和非会诊为non_target，归属无法识别为unknown。混合正文只摘普通专科部分。"
        "suggestion_state取present/unavailable/no_action：有具体建议、意见内容缺失、仅诊断或无需具体措施。"
        "仅ordinary且present填写opinion_quotes，其余两组均为空；找不到本科室回应时feedback_quotes为空。\n"
        "每个ref恰好返回一次，只输出JSON："
        f'{{"schema_version":"{SCHEMA_VERSION}-opinions","documents":['
        '{"ref":"输入ref","scope":"ordinary","suggestion_state":"present",'
        '"opinion_quotes":[{"start":"建议段落开头原文","end":"建议段落结尾原文"}],'
        '"feedback_quotes":["本科室的60字以内回应原文"]}]}。'
        "\nDOCUMENTS_JSON="
        + json.dumps(
            _model_documents(documents), ensure_ascii=False, separators=(",", ":")
        )
    )


def parse_opinions(
    response: Mapping[str, Any], documents: Sequence[Mapping[str, str]]
) -> dict[str, Mapping[str, Any]]:
    payload = _payload(response)
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "documents"}
        or payload["schema_version"] != SCHEMA_VERSION + "-opinions"
        or not isinstance(payload["documents"], list)
    ):
        raise ValueError("invalid opinions schema")
    sources = {d["ref"]: d["text"] for d in _model_documents(documents)}
    output: dict[str, Mapping[str, Any]] = {}
    issues: list[_ReviewIssue] = []
    for index, item in enumerate(payload["documents"], 1):
        if not isinstance(item, dict) or set(item) != {
            "ref", "scope", "suggestion_state", "opinion_quotes", "feedback_quotes",
        }:
            raise ValueError("invalid opinion document")
        ref, scope, state = item["ref"], item["scope"], item["suggestion_state"]
        if (not isinstance(ref, str) or not isinstance(scope, str) or not isinstance(state, str)
                or scope not in {"ordinary", "non_target", "unknown"}
                or state not in {"present", "unavailable", "no_action"}):
            raise ValueError("invalid opinion identity")
        position = f"documents第{index}项 ref={ref}"
        if ref not in sources or ref in output:
            issues.append(_ReviewIssue("invalid opinion identity", position + ".ref", ref,
                                       "每个输入ref恰好返回一次，只能引用输入文书"))
            continue
        for key, limit in (("opinion_quotes", 4000), ("feedback_quotes", 2400)):
            original = item[key]
            if not isinstance(original, list):
                raise ValueError("role quotes not grounded")
            for value in original:
                if not isinstance(value, (str, dict)) or (isinstance(value, dict) and
                        (set(value) != {"start", "end"} or not all(isinstance(v, str) for v in value.values()))):
                    raise ValueError("role quotes not grounded")
            quotes = _resolved_role_quotes(original, sources[ref])
            if len(quotes) > 8:
                raise ValueError("role quotes not grounded")
            item = {**item, key: quotes}
            seen_quotes: set[str] = set()
            for quote_index, (raw, quote) in enumerate(zip(original, [
                    _resolve_anchor_quote(q, sources[ref]) if isinstance(q, dict) else q for q in original]), 1):
                # 拼接引文沿用原有还原规则，不改变逐字落地合同。
                restored = _restore_contiguous_quotes([quote], sources[ref])
                valid = all(isinstance(q, str) and q and len(q) <= limit
                            and _normalized(q) in _normalized(sources[ref]) for q in restored)
                duplicate = valid and (any(_normalized(q) in seen_quotes for q in restored)
                                       or len(set(map(_normalized, restored))) != len(restored))
                if not valid or duplicate:
                    hint = "须逐字复制单个连续原文片段，不得删去中间文字后拼接或改写"
                    if isinstance(raw, dict):
                        count = _normalized(sources[ref]).count(_ANCHOR_ELLIPSIS.split(_normalized(raw["start"]))[0]) if raw["start"] else 0
                        hint += f"；start出现{count}次，首尾锚点各至少4字，start须唯一，end须位于其后"
                    if duplicate:
                        hint += "；删除重复引文"
                    issues.append(_ReviewIssue("role quotes not grounded",
                        f"{position}.{key}第{quote_index}项", json.dumps(raw, ensure_ascii=False) if isinstance(raw, dict) else raw, hint))
                if valid:
                    seen_quotes.update(_normalized(q) for q in restored)
        if scope == "ordinary" and state == "present":
            if not item["opinion_quotes"]:
                issues.append(_ReviewIssue("missing opinion text", position + ".opinion_quotes", "",
                                           "有建议时须摘录该文书中的意见原文"))
        elif item["opinion_quotes"] or item["feedback_quotes"]:
            raise ValueError("unexpected role text")
        output[ref] = item
    for ref in sources:
        if ref in output:
            continue
        issues.append(_ReviewIssue("incomplete opinion document coverage", f"ref={ref}", "",
                                   "补齐该文书，两组引文仍须来自该份原文"))
    if issues:
        raise _ReviewViolation(issues)
    return output


async def check_disposition_record(
    *, documents: Sequence[Mapping[str, str]], llm_client: Any
) -> DispositionRecordOutcome:
    if not documents:
        return DispositionRecordOutcome("not_applicable", "trigger_absent_complete")
    if llm_client is None:
        return DispositionRecordOutcome("technical_error", "model_transport_error")
    prompt = build_opinion_prompt(documents)
    if len(prompt) > 60000:
        return DispositionRecordOutcome("data_gap", "source_truncated")
    totals = [0, 0, 0]
    elapsed = 0.0
    frozen: dict[str, Mapping[str, Any]] = {}

    def extraction_failure(calls: int, reason: str) -> DispositionRecordOutcome:
        # 第一阶段引文只保留旧判定路径，缺少逐项动作核验时不能作为独立证据。
        refs = tuple(ref for ref, role in frozen.items()
                     if role["scope"] == "ordinary" and role["suggestion_state"] == "present"
                     and role["feedback_quotes"] and all(
                         _GENERIC.fullmatch(_normalized(quote))
                         for quote in role["feedback_quotes"]))
        return DispositionRecordOutcome(
            "non_compliant" if refs else "technical_error",
            "requirement_violated" if refs else reason,
            refs, calls, *totals, elapsed,
        )

    calls = 0
    stage = "opinion"
    stage_prompt = prompt
    action_retried = False
    action_fallback = None
    while True:
        started = perf_counter()
        try:
            # 两阶段都只关 thinking：真实对照（2026-10-17）中第二阶段叠加 json_object
            # 5 次有 3 次输出残缺对象，不叠加 5 次全部合格。
            response = await llm_client.generate(
                redact_luxian_0609_patient_privacy(prompt),
                **structured_output_kwargs(llm_client),
            )
        except Exception as error:
            elapsed += perf_counter() - started
            return extraction_failure(calls + 1, classify_luxian_0609_llm_call_failure(error))
        calls += 1
        elapsed += perf_counter() - started
        try:
            usage = _usage(response)
            totals = [total + int(value) for total, value in zip(totals, usage[:3])]
            if stage == "opinion":
                frozen = parse_opinions(response, documents)
                if not any(
                    item["scope"] == "ordinary"
                    and item["suggestion_state"] == "present"
                    for item in frozen.values()
                ):
                    unresolved = any(
                        item["scope"] == "unknown"
                        or (
                            item["scope"] == "ordinary"
                            and item["suggestion_state"] == "unavailable"
                        )
                        for item in frozen.values()
                    )
                    status, reason = (
                        ("data_gap", "semantic_extraction_unresolved")
                        if unresolved
                        else ("not_applicable", "trigger_absent_complete")
                    )
                    return DispositionRecordOutcome(
                        status, reason, (), calls, *totals, elapsed
                    )
                prompt = build_prompt(tuple(frozen.values()))
                if len(prompt) > 60000:
                    return DispositionRecordOutcome(
                        "data_gap", "source_truncated", (), calls, *totals, elapsed
                    )
                stage_prompt = prompt
                stage = "action"
                continue
            issues: list[_ReviewIssue] = []
            outcome = _parse_facts(
                response, documents, frozen, review_issues=issues, rechecked=action_retried,
            )
            if issues and outcome.status == "data_gap":
                raise _ReviewViolation(issues, fallback=(outcome.status, outcome.reason, outcome.fact_refs))
            return DispositionRecordOutcome(
                outcome.status, outcome.reason, outcome.fact_refs, calls, *totals, elapsed,
                generic_feedback_refs=outcome.generic_feedback_refs,
            )
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
            logger.warning(
                "LX0609 会诊处置记录抽取输出无效: stage=%s call=%s document_count=%s %s review_codes=%s",
                stage,
                calls,
                len(documents),
                describe_luxian_0609_llm_parse_failure(error, response),
                error.safe_log_codes() if isinstance(error, _ReviewViolation) else "-",
            )
            if stage == "opinion" and calls < _OPINION_ATTEMPTS and follow_up_fits(llm_client):
                prompt = _review_retry_prompt(stage_prompt, error, response, "\nDOCUMENTS_JSON=")
                continue
            if stage == "action" and isinstance(error, _ReviewViolation):
                if not action_retried and follow_up_fits(llm_client):
                    action_retried = True
                    action_fallback = error.fallback
                    prompt = _review_retry_prompt(stage_prompt, error, response, "\nROLE_FACTS_JSON=")
                    continue
                fallback = error.fallback or action_fallback
                if fallback is not None:
                    return DispositionRecordOutcome(*fallback, calls, *totals, elapsed)
            return extraction_failure(calls, "model_invalid_output")

def safe_disposition_display_facts(raw: Any) -> dict[str, Any] | None:
    """只发布已核验的不具体处置文书数量，不携带原文或身份。"""
    if (not isinstance(raw, Mapping)
        or set(raw) != {"failure_kind", "unspecific_document_count"}
        or raw.get("failure_kind") != "consultation_disposition_unspecific"
        or type(raw.get("unspecific_document_count")) is not int
        or not 1 <= raw["unspecific_document_count"] <= 10000):
        return None
    return dict(raw)

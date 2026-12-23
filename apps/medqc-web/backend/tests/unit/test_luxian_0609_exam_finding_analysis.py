"""012 分析要素核对：按同一病程的连续语义归类，罗列后下诊断仍不算分析。"""

import asyncio
import json

import pytest
from finding_selection_test_support import prompt_events, selection_answer

from app.services.luxian_0609.exam_finding_analysis import (
    SCHEMA_VERSION,
    apply_finding_analysis,
    check_exam_finding_analysis,
)
from app.services.luxian_0609.exam_finding_relevance import apply_relevance_hints
from app.services.luxian_0609.exam_lab_fact_extraction import (
    ExamLabEventFact,
    build_exam_lab_text_projection,
    events_for_family,
)

LISTING = "辅助检查：腰椎MRI示L4/5椎间盘突出。结合病史及辅助检查结果分析，目前考虑诊断：腰椎间盘突出症。继续当前治疗。"
LINKED = "腰椎MRI示L4/5椎间盘突出压迫右侧神经根，与右下肢放射痛相符，拟行手术。"



def _reset_analysis_freeze() -> None:
    """同一用例内换一组模型应答重跑同一份病历前，清空分析核验冻结（2026-10-22 起结论冻结复用）。"""
    import shutil
    from app.services.luxian_0609.exam_analysis_freeze import default_store_dir

    shutil.rmtree(default_store_dir(), ignore_errors=True)


def _projection(course_text, *, hint="positive"):
    projection = build_exam_lab_text_projection(
        rows_by_source={
            "exam_master": (
                {"exam_id": "EX-1", "exam_name": "腰椎MRI平扫", "exam_time": "2026-08-18 12:30:00",
                 "report_time": "2026-08-18 13:30:00", "exam_conclusion": "L4/5椎间盘突出，椎管狭窄。"},
            ),
            "daily_course_record": (
                {"record_time": "2026-08-18 09:00:00", "record_content": "完善腰椎MRI了解椎间盘情况。"},
                {"record_time": "2026-08-18 15:00:00", "record_content": course_text},
            ),
        }
    )
    return apply_relevance_hints(projection, {1: hint})


class _Client:
    def __init__(self, outputs):
        self.outputs, self.prompts = list(outputs), []

    async def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        output = self.outputs.pop(0)
        output = selection_answer(output, prompt)
        content = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        return {"choices": [{"finish_reason": "stop", "message": {"content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


def _answer(ref, kind="none", quote="", span=None):
    if span is None:
        span = "" if kind == "none" else "L4/5椎间盘突出"
    return {"schema_version": SCHEMA_VERSION, "docs": [{
        "event_position": 1, "course_doc_ref": ref, "quote_type": kind, "quote": quote, "report_span": span}]}


def _report_ref(projection):
    """报告后的那份病程（检查前的病程不交给要素核对）。"""
    times = projection.course_times
    return max(times, key=lambda ref: times[ref])


@pytest.mark.asyncio
async def test_listing_then_diagnosis_is_not_analysis_and_pre_report_note_is_excluded():
    projection = _projection(LISTING)
    ref = _report_ref(projection)
    client = _Client([_answer(ref, "diagnosis_only", "目前考虑诊断：腰椎间盘突出症")])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.state == "ready" and outcome.analysed_refs == {1: ()}
    assert outcome.llm_call_count == 2  # 判为未分析的事件单独复核一次（用户决定 2026-10-19）
    sent = prompt_events(client.prompts[0])
    assert [doc["course_doc_ref"] for doc in sent[0]["course_docs"]] == [ref]
    assert "罗列后直接列出诊断" in client.prompts[0] and "diagnosis_only" in client.prompts[0]


@pytest.mark.asyncio
async def test_linked_finding_with_verbatim_quote_counts_as_analysis():
    projection = _projection(LINKED)
    ref = _report_ref(projection)
    outcome = await check_exam_finding_analysis(
        projection, _Client([_answer(ref, "finding_linked", "L4/5椎间盘突出压迫右侧神经根，与右下肢放射痛相符")]))
    assert outcome.state == "ready" and outcome.analysed_refs == {1: (ref,)}


@pytest.mark.asyncio
async def test_differential_naming_only_exam_site_without_finding_is_not_analysis():
    """用户口径：只写“结合某 MRI 故不考虑”而未写所见，即使模型误归类也不算分析。"""
    from dataclasses import replace

    from app.services.luxian_0609.exam_lab_fact_extraction import events_for_family as _events

    projection = _projection(LINKED + "鉴别诊断：椎体结核，结合腰椎MRI故不考虑该诊断。")
    event = replace(_events(projection, "exam")[0], order_names=("MRI腰椎平扫",))
    projection = type(projection)(**{**projection.__dict__, "imaging_events": (event,), "imaging_event": event})
    ref = _report_ref(projection)
    answer = _answer(ref, "targeted_differential", "结合腰椎MRI故不考虑该诊断", span="椎管狭窄")
    outcome = await check_exam_finding_analysis(projection, _Client([answer, answer]))
    assert outcome.analysed_refs == {1: ()}
    # 非鉴别类同样不能靠部位对应放行。
    misfiled = _answer(ref, "finding_linked", "结合腰椎MRI故不考虑该诊断", span="椎管狭窄")
    assert (await check_exam_finding_analysis(projection, _Client([misfiled, misfiled]))).analysed_refs == {1: ()}
    event = replace(event, order_names=("MRI左膝关节平扫",))
    projection = type(projection)(**{**projection.__dict__, "imaging_events": (event,), "imaging_event": event})
    outcome = await check_exam_finding_analysis(projection, _Client([answer, answer]))
    assert outcome.analysed_refs == {1: ()}


@pytest.mark.asyncio
async def test_prompt_preserves_same_course_multisentence_basis_chain_with_positive_and_negative_examples():
    """C19/C24 形状：同病程跨句写症状体征、影像、承接判断与处置时必须整体核对。"""
    course = (
        "患者腰痛伴右下肢放射痛，L4/5右侧压痛。"
        "腰椎MRI示L4/5椎间盘右侧椎间孔型突出并椎间孔狭窄。"
        "结合患者病史、查体及辅助检查结果分析，考虑腰椎间盘突出症。"
        "治疗后疼痛减轻，继续当前治疗。"
    )
    projection = _projection(course)
    ref = _report_ref(projection)
    quote = course[: course.index("治疗后")]
    client = _Client([_answer(ref, "finding_linked", quote)])

    outcome = await check_exam_finding_analysis(projection, client)

    assert outcome.analysed_refs == {1: (ref,)}
    prompt = client.prompts[0]
    assert "核对整份病程的上下文" in prompt
    assert "连续多句或同一逻辑段" in prompt
    assert "不超过200字" in prompt
    assert "症状/体征→影像所见→明确承接→诊断判断或处置" in prompt
    for protected_negative in (
        "L4/5椎间盘突出，拟行手术",
        "排除L1椎体压缩性骨折",
        "请胸外科会诊评估结节性质",
        "结合颈椎MRI故不考虑该诊断",
    ):
        assert protected_negative in prompt
    # 用户口径（2026-10-19）：报告后修正/补充诊断并针对处置算分析；处置针对别的问题或照常罗列仍不算。
    assert "‘修正诊断’‘补充诊断’‘新增诊断’" in prompt
    assert "处置只写补白蛋白、利尿纠正心衰" in prompt
    assert "照常罗列原有诊断而没有修正、补充之意，仍归diagnosis_only" in prompt


@pytest.mark.asyncio
async def test_quote_about_another_exam_does_not_count_for_this_event():
    """真实样本：共用病程里“胸部CT提示右肺小结节，请胸外科会诊”被挂到膝关节MRI名下。"""
    projection = _projection(LINKED + "胸部CT提示右肺小结节，请胸外科会诊评估。")
    ref = _report_ref(projection)
    wrong = _answer(ref, "management_linked", "胸部CT提示右肺小结节，请胸外科会诊评估", span="椎管狭窄")
    client = _Client([wrong, wrong])
    outcome = await check_exam_finding_analysis(projection, client)
    # 明确其他模态的错误引文经两次仍未纠正，保持未完成，不能冻结完整否定。
    assert outcome.state == "failed" and outcome.analysed_refs == {}
    assert outcome.llm_call_count == 2 and len(client.prompts) == 2

    _reset_analysis_freeze()
    client = _Client([
        _answer(ref, "management_linked", "胸部CT提示右肺小结节，请胸外科会诊评估", span="右肺小结节"),
        _answer(ref, "none"),
    ])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.llm_call_count == 3 and "report_fragment_id只选当前事件" in client.prompts[1]  # 含单独复核一次
    assert outcome.analysed_refs == {1: ()}


@pytest.mark.asyncio
async def test_quote_copied_from_report_never_counts_as_analysis():
    """真实样本：引用“L3椎体压缩性骨折伴骨髓水肿”这类报告原句却归为分析，Python 不采信。"""
    projection = _projection("腰椎MRI：L4/5椎间盘突出，椎管狭窄。继续当前治疗。")
    ref = _report_ref(projection)
    outcome = await check_exam_finding_analysis(
        projection, _Client([_answer(ref, "finding_linked", "L4/5椎间盘突出，椎管狭窄")]))
    assert outcome.state == "ready" and outcome.analysed_refs == {1: ()}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["quote_not_in_course", "quote_without_element", "missing_doc"])
async def test_protocol_violation_retries_once_then_fails_open_to_main_extraction(bad):
    projection = _projection(LINKED)
    ref = _report_ref(projection)
    if bad == "quote_not_in_course":
        first = _answer(ref, "finding_linked", "病程里没有这句话")
    elif bad == "quote_without_element":
        first = _answer(ref, "none", "与右下肢放射痛相符")
    else:
        first = {"schema_version": SCHEMA_VERSION, "docs": []}
    client = _Client([first, _answer(ref, "finding_linked", "L4/5椎间盘突出压迫右侧神经根")])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.state == "ready" and outcome.llm_call_count == 2
    assert client.prompts[1].index("上一次输出未通过校验") < client.prompts[1].index("EVENTS_JSON=")

    _reset_analysis_freeze()
    failed = await check_exam_finding_analysis(projection, _Client([first, first]))
    assert failed.state == "failed" and failed.analysed_refs == {}


@pytest.mark.asyncio
async def test_non_positive_or_unfixed_events_are_skipped_without_call():
    for projection in (_projection(LINKED, hint="negative"),):
        client = _Client([])
        outcome = await check_exam_finding_analysis(projection, client)
        assert outcome.state == "skipped" and not client.prompts


def test_apply_overrides_only_positive_012_facts_and_keeps_report_evidence():
    facts = (
        ExamLabEventFact("LX0609-06-01-05", "applicable", "present", "positive", ("D1",), ("R1", "D1"), 1),
        ExamLabEventFact("LX0609-06-01-04", "applicable", "present", "not_relevant", ("D1",), ("R1", "D1"), 1),
        ExamLabEventFact("LX0609-06-01-05", "not_applicable", "absent", "negative", (), ("R2",), 2),
    )
    from app.services.luxian_0609.exam_finding_analysis import FindingAnalysisOutcome

    fixed = apply_finding_analysis(facts, FindingAnalysisOutcome("ready", {1: (), 2: ("D9",)}))
    assert fixed[0].semantic_state == "absent" and fixed[0].course_doc_refs == () and fixed[0].evidence_refs == ("R1",)
    assert fixed[1] == facts[1] and fixed[2] == facts[2]
    assert apply_finding_analysis(facts, FindingAnalysisOutcome("failed", {})) == facts
    assert len(events_for_family(_projection(LINKED), "exam")) == 1


@pytest.mark.asyncio
async def test_final_partial_coverage_decides_per_event_instead_of_failing_whole_check():
    """真实样本：模型两次都漏核某事件的一份病程，整体回退主抽取导致多轮翻转。"""
    projection = apply_relevance_hints(build_exam_lab_text_projection(rows_by_source={
        "exam_master": ({"exam_id": "EX-1", "exam_name": "腰椎MRI平扫", "exam_time": "2026-08-18 12:30:00",
                         "report_time": "2026-08-18 13:30:00", "exam_conclusion": "L4/5椎间盘突出，椎管狭窄。"},),
        "daily_course_record": (
            {"record_time": "2026-08-18 15:00:00", "record_content": LINKED},
            {"record_time": "2026-08-18 20:00:00", "record_content": LISTING},
        ),
    }), {1: "positive"})
    first, second = sorted(projection.course_times, key=lambda ref: projection.course_times[ref])

    def only(ref, kind, quote="", span=""):
        return {"schema_version": SCHEMA_VERSION, "docs": [{
            "event_position": 1, "course_doc_ref": ref, "quote_type": kind, "quote": quote, "report_span": span}]}

    # 末次仍漏核：已核到的一份算分析 → 已分析。
    analysed = only(first, "finding_linked", "L4/5椎间盘突出压迫右侧神经根，与右下肢放射痛相符", "L4/5椎间盘突出")
    client = _Client([analysed, analysed])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.state == "ready" and outcome.analysed_refs == {1: (first,)} and len(client.prompts) == 2
    # 末次仍漏核且已核到的不算分析 → 该事件不固定，沿用主抽取。
    _reset_analysis_freeze()
    outcome = await check_exam_finding_analysis(projection, _Client([only(second, "none")] * 2))
    assert outcome.state == "partial" and outcome.analysed_refs == {}


@pytest.mark.asyncio
async def test_finding_plus_plan_without_basis_is_not_analysis_even_if_misfiled():
    """DEL-03（MEDQC-611 确认口径）：删除 MIN_OWN_CHARS=6/_GENERIC_PHRASES 后置字面否决，
    由 LLM 按提示词口径把无依据计划归为 generic_plan；Python 不再靠字数字面推翻模型语义。"""
    quote = "L4/5椎间盘突出，拟行手术。"
    projection = _projection(quote)
    ref = _report_ref(projection)
    client = _Client([_answer(ref, "generic_plan", quote)])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.analysed_refs == {1: ()}
    assert "L4/5椎间盘突出，拟行手术。”）归generic_plan" in client.prompts[0]


@pytest.mark.asyncio
async def test_bare_exclusion_reusing_report_wording_is_not_analysis():
    """DEL-03（MEDQC-611 确认口径）：无依据排除由 LLM 归为 diagnosis_only，Prompt 保留口径指导。"""
    projection = apply_relevance_hints(build_exam_lab_text_projection(rows_by_source={
        "exam_master": ({"exam_id": "EX-1", "exam_name": "腰椎MRI平扫", "exam_time": "2026-08-18 12:30:00",
                         "report_time": "2026-08-18 13:30:00",
                         "exam_conclusion": "腰椎退行性变；L1椎体压缩性骨折待排。"},),
        "daily_course_record": (
            {"record_time": "2026-08-18 15:00:00", "record_content": "排除L1椎体压缩性骨折，继续保守治疗。"},
        ),
    }), {1: "positive"})
    ref = _report_ref(projection)
    client = _Client([_answer(ref, "diagnosis_only", "排除L1椎体压缩性骨折", "L1椎体压缩性骨折待排")])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.analysed_refs == {1: ()}
    assert "（如“排除L1椎体压缩性骨折”）归diagnosis_only" in client.prompts[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("quote", ["腰椎MRI示L4/5椎间盘突出，椎管狭窄", "腰椎MRI：L4/5椎间盘突出，椎管狭窄"])
async def test_exam_site_lead_does_not_make_copied_conclusion_count(quote):
    projection = _projection(quote + "。继续当前治疗。")
    ref = _report_ref(projection)
    outcome = await check_exam_finding_analysis(projection, _Client([_answer(ref, "finding_linked", quote)]))
    assert outcome.analysed_refs == {1: ()}


@pytest.mark.asyncio
async def test_long_quote_up_to_200_chars_is_accepted():
    """真实验证：病程整段罗列症状体征后作结论，引文 110 余字超出原 80 字上限，整步失败退回主抽取。"""
    linked = "腰椎MRI示L4/5椎间盘突出压迫右侧神经根，" + "右下肢放射痛明显，直腿抬高试验阳性，" * 4 + "与本次报告所见相符，拟行手术。"
    assert 80 < len(linked) <= 200
    projection = _projection(linked)
    ref = _report_ref(projection)
    outcome = await check_exam_finding_analysis(projection, _Client([_answer(ref, "finding_linked", linked)]))
    assert outcome.state == "ready" and outcome.llm_call_count == 1 and outcome.analysed_refs == {1: (ref,)}


@pytest.mark.asyncio
async def test_final_attempt_unverifiable_quote_skips_only_that_course():
    """真实验证：末次仍用省略号拼接引文时，原实现整步失败；现只把该份病程视为未核到。"""
    rows = (
        {"record_time": "2026-08-18 15:00:00", "record_content": LINKED},
        {"record_time": "2026-08-18 16:00:00", "record_content": "继续当前治疗。"},
    )
    projection = apply_relevance_hints(build_exam_lab_text_projection(rows_by_source={
        "exam_master": ({"exam_id": "EX-1", "exam_name": "腰椎MRI平扫", "exam_time": "2026-08-18 12:30:00",
                         "report_time": "2026-08-18 13:30:00", "exam_conclusion": "L4/5椎间盘突出，椎管狭窄。"},),
        "daily_course_record": rows,
    }), {1: "positive"})
    first, second = sorted(projection.course_times, key=lambda ref: projection.course_times[ref])
    answer = {"schema_version": SCHEMA_VERSION, "docs": [
        {"event_position": 1, "course_doc_ref": first, "quote_type": "finding_linked",
         "quote": "腰椎MRI示L4/5椎间盘突出……拟行手术", "report_span": "L4/5椎间盘突出"},
        {"event_position": 1, "course_doc_ref": second, "quote_type": "none", "quote": "", "report_span": ""},
    ]}
    outcome = await check_exam_finding_analysis(projection, _Client([answer, answer]))
    # 该事件有一份病程未核到：不固定为“未分析”，沿用主抽取；整步不再失败。
    assert outcome.state == "partial" and outcome.llm_call_count == 2 and outcome.analysed_refs == {}


def _chest_projection(course_text):
    projection = build_exam_lab_text_projection(
        rows_by_source={
            "exam_master": (
                {"exam_id": "EX-1", "exam_name": "胸部CT平扫", "exam_time": "2026-08-18 12:30:00",
                 "report_time": "2026-08-18 13:30:00", "exam_conclusion": "慢支炎、肺气肿；双肺感染，建议治疗后复查。"},
            ),
            "daily_course_record": (
                {"record_time": "2026-08-18 15:00:00", "record_content": course_text},
            ),
        }
    )
    return apply_relevance_hints(projection, {1: "positive"})


INFECTION_PLAN = "患者仍呼吸困难，双肺闻及较多湿啰音，肺部感染控制差，PCT 1.32ng/ml，建议转重症监护室行纤支镜肺泡灌洗。"


@pytest.mark.asyncio
async def test_same_clinical_problem_without_naming_this_exam_is_not_analysis():
    """用户口径（2026-10-19）：病程未提本次检查、也未写报告所见，只与报告共用“感染”二字，不算分析；PCT 不是 CT。"""

    projection = _chest_projection(INFECTION_PLAN)
    ref = _report_ref(projection)
    answer = _answer(ref, "management_linked", "肺部感染控制差，PCT 1.32ng/ml，建议转重症监护室行纤支镜肺泡灌洗", span="双肺感染")
    outcome = await check_exam_finding_analysis(projection, _Client([answer]))
    assert outcome.state == "ready" and outcome.analysed_refs == {1: ()}
    assert outcome.gap_refs == {1: ((ref, "plan_without_basis"),)}


@pytest.mark.asyncio
@pytest.mark.parametrize("lead", ["胸部CT提示双肺感染，", "复查影像示双肺感染，", "双肺感染，"])
async def test_naming_this_exam_or_echoing_report_finding_keeps_analysis(lead):
    projection = _chest_projection(lead + INFECTION_PLAN)
    ref = _report_ref(projection)
    answer = _answer(ref, "management_linked", "肺部感染控制差，PCT 1.32ng/ml，建议转重症监护室行纤支镜肺泡灌洗", span="双肺感染")
    outcome = await check_exam_finding_analysis(projection, _Client([answer]))
    assert outcome.analysed_refs == {1: (ref,)}


def _two_event_projection():
    projection = build_exam_lab_text_projection(
        rows_by_source={
            "exam_master": (
                {"exam_id": "EX-1", "exam_name": "胸部CT平扫", "exam_time": "2026-08-18 12:30:00",
                 "report_time": "2026-08-18 13:30:00", "exam_conclusion": "双肺感染，建议治疗后复查。"},
                {"exam_id": "EX-2", "exam_name": "腰椎MRI平扫", "exam_time": "2026-08-20 12:30:00",
                 "report_time": "2026-08-20 13:30:00", "exam_conclusion": "L4/5椎间盘突出，椎管狭窄。"},
            ),
            "daily_course_record": (
                {"record_time": "2026-08-18 15:00:00", "record_content": "胸部CT提示双肺感染，与发热咳嗽相符，予抗感染治疗。"},
                {"record_time": "2026-08-20 15:00:00", "record_content": LINKED},
            ),
        }
    )
    return apply_relevance_hints(projection, {1: "positive", 2: "positive"})


def _batch_answers(projection):
    times = projection.course_times
    first, second = sorted(times, key=lambda ref: times[ref])
    chest = {"schema_version": SCHEMA_VERSION, "docs": [{
        "event_position": 1, "course_doc_ref": first, "quote_type": "finding_linked",
        "quote": "胸部CT提示双肺感染，与发热咳嗽相符", "report_span": "双肺感染"}, {
        "event_position": 1, "course_doc_ref": second, "quote_type": "none", "quote": "", "report_span": ""}]}
    spine = {"schema_version": SCHEMA_VERSION, "docs": [{
        "event_position": 2, "course_doc_ref": second, "quote_type": "finding_linked",
        "quote": "L4/5椎间盘突出压迫右侧神经根，与右下肢放射痛相符", "report_span": "L4/5椎间盘突出"}]}
    return first, second, chest, spine


@pytest.mark.asyncio
async def test_events_are_checked_in_batches_when_whole_prompt_exceeds_limit(monkeypatch):
    """多事件病例整批提示词超限时按事件分批，各批结论合并，不再整体放弃核验。"""
    import app.services.luxian_0609.exam_finding_analysis as module

    projection = _two_event_projection()
    first, second, chest, spine = _batch_answers(projection)
    targets = module._targets(projection)
    single = max(len(module._prompt(projection, {position: target})) for position, target in targets.items())
    monkeypatch.setattr(module, "MAX_PROMPT_CHARS", single)
    client = _Client([chest, spine])
    outcome = await check_exam_finding_analysis(projection, client)
    assert len(client.prompts) == 2 and all(len(prompt) <= single for prompt in client.prompts)
    assert outcome.state == "ready" and outcome.analysed_refs == {1: (first,), 2: (second,)}
    assert outcome.llm_call_count == 2 and outcome.total_tokens == 30


@pytest.mark.asyncio
async def test_failed_batch_leaves_only_its_events_to_main_extraction(monkeypatch):
    import app.services.luxian_0609.exam_finding_analysis as module

    projection = _two_event_projection()
    first, _second, chest, _spine = _batch_answers(projection)
    targets = module._targets(projection)
    single = max(len(module._prompt(projection, {position: target})) for position, target in targets.items())
    monkeypatch.setattr(module, "MAX_PROMPT_CHARS", single)
    outcome = await check_exam_finding_analysis(projection, _Client([chest, "不是JSON", "不是JSON"]))
    assert outcome.state == "partial" and outcome.analysed_refs == {1: (first,)}
    assert outcome.llm_call_count == 3
    # 单事件仍超限时不调用模型，整体沿用主抽取。
    monkeypatch.setattr(module, "MAX_PROMPT_CHARS", 10)
    client = _Client([])
    assert (await check_exam_finding_analysis(projection, client)).state == "failed" and client.prompts == []


@pytest.mark.asyncio
async def test_comparison_lead_span_gets_one_targeted_retry_to_pick_the_finding():
    """C04 形状：归为对比分析却选了“较某日片”引导语，补核一次改选具体异常后成立。"""
    projection = build_exam_lab_text_projection(
        rows_by_source={
            "exam_master": (
                {"exam_id": "EX-1", "exam_name": "胸部CT平扫", "exam_time": "2026-08-18 12:30:00",
                 "report_time": "2026-08-18 13:30:00",
                 "exam_conclusion": "双肺多发感染。较2026-08-10片，右肺上叶病灶吸收减少。"},
            ),
            "daily_course_record": (
                {"record_time": "2026-08-18 15:00:00",
                 "record_content": "仍有间断发热，复查胸部CT提示右肺上叶病灶吸收减少，考虑抗感染有效，继续当前方案。"},
            ),
        }
    )
    projection = apply_relevance_hints(projection, {1: "positive"})
    ref = _report_ref(projection)
    quote = "仍有间断发热，复查胸部CT提示右肺上叶病灶吸收减少，考虑抗感染有效"
    lead = _answer(ref, "prior_comparison", quote, span="较2026-08-10片")
    fixed = _answer(ref, "prior_comparison", quote, span="右肺上叶病灶吸收减少")
    client = _Client([lead, fixed])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.analysed_refs == {1: (ref,)} and outcome.llm_call_count == 2
    retry = client.prompts[1]
    assert "span not attributed" in retry or "对比引导语" in retry
    assert "PREVIOUS_OUTPUT=" in retry and f"course_doc_ref={ref}" in retry


def _followup_projection(course_text, conclusion="双肺下叶少许渗出或感染，较2026-08-06片，双肺病灶减少。"):
    projection = build_exam_lab_text_projection(
        rows_by_source={
            "exam_master": (
                {"exam_id": "EX-1", "exam_name": "胸部CT平扫", "exam_time": "2026-08-11 12:30:00",
                 "report_time": "2026-08-11 13:30:00", "exam_conclusion": conclusion},
            ),
            "daily_course_record": (
                {"record_time": "2026-08-11 15:00:00", "record_content": course_text},
            ),
        }
    )
    return apply_relevance_hints(projection, {1: "positive"})


@pytest.mark.asyncio
async def test_restated_report_with_generic_improvement_and_normal_exam_is_not_analysis():
    """DEL-03（MEDQC-611 确认口径）：删除 _GENERIC_PHRASES 后置否决，由 LLM 结合上下文归为 listing_only。"""
    course = ("患者今日复查胸部CT平扫 双肺下叶少许渗出或感染，较2026-08-06片，双肺病灶减少。"
              "查体：双肺未闻及干湿啰音，心律齐，腹软。患者目前胸部ct检查提示较前好转，继续补钾治疗。")
    projection = _followup_projection(course)
    ref = _report_ref(projection)
    answer = _answer(ref, "listing_only",
                     "双肺下叶少许渗出或感染，较2026-08-06片，双肺病灶减少。查体：双肺未闻及干湿啰音，心律齐，腹软。患者目前胸部ct检查提示较前好转",
                     span="双肺下叶少许渗出或感染")
    outcome = await check_exam_finding_analysis(projection, _Client([answer, answer]))
    assert outcome.analysed_refs == {1: ()}


@pytest.mark.asyncio
async def test_generic_symptom_improvement_and_routine_plan_do_not_attribute_to_finding():
    """DEL-03（MEDQC-611 确认口径）：删除 _GENERIC_PHRASES 后置否决，由 LLM 结合上下文判 generic_plan。"""
    projection = _followup_projection("复查胸部CT示双肺渗出减少。痰较前减少，症状好转，继续目前对症处理。",
                                      conclusion="双肺散在渗出、纤维灶，较前片双肺渗出减少。")
    ref = _report_ref(projection)
    answer = _answer(ref, "generic_plan", "痰较前减少，症状好转，继续目前对症处理", span="双肺渗出减少")
    client = _Client([answer, answer])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.analysed_refs == {1: ()} and outcome.llm_call_count == 2


@pytest.mark.asyncio
async def test_specific_symptoms_and_targeted_treatment_after_followup_ct_still_count():
    """C04 形状（2026-10-12 口径）：阳性症状 + 复查 CT 所见 + 具体抗感染方案，去除笼统词后仍成立。"""
    projection = _followup_projection(
        "痰量较前无明显增加，但仍有间断发热。今日复查胸部CT提示右肺上叶病灶较前吸收减少，暂继续目前抗感染治疗方案。",
        conclusion="双肺多发感染。较2026-04-13片，右肺上叶病灶吸收减少。")
    ref = _report_ref(projection)
    answer = _answer(ref, "prior_comparison",
                     "痰量较前无明显增加，但仍有间断发热。今日复查胸部CT提示右肺上叶病灶较前吸收减少，暂继续目前抗感染治疗方案",
                     span="右肺上叶病灶吸收减少")
    outcome = await check_exam_finding_analysis(projection, _Client([answer]))
    assert outcome.analysed_refs == {1: (ref,)}


class _ConcurrentStrictClient(_Client):
    """支持结构化输出；第一批在第二批发出前不返回，串行调用会超时失败。"""

    def __init__(self, outputs, expected_in_flight):
        super().__init__(outputs)
        self.kwargs, self.expected_in_flight = [], expected_in_flight
        self.all_sent = asyncio.Event()

    def supports_strict_json_schema(self):
        return True

    async def generate(self, prompt, **kwargs):
        self.kwargs.append(kwargs)
        if len(self.kwargs) >= self.expected_in_flight:
            self.all_sent.set()
        await asyncio.wait_for(self.all_sent.wait(), timeout=2)
        return await super().generate(prompt, **kwargs)


@pytest.mark.asyncio
async def test_batches_run_concurrently_with_thinking_enabled_only_here(monkeypatch):
    """用户决定（2026-10-19）：分析核验调用点开思考（预算 1000），各批并发，耗时不随批数累加。"""
    import app.services.luxian_0609.exam_finding_analysis as module

    projection = _two_event_projection()
    first, second, chest, spine = _batch_answers(projection)
    targets = module._targets(projection)
    single = max(len(module._prompt(projection, {position: target})) for position, target in targets.items())
    monkeypatch.setattr(module, "MAX_PROMPT_CHARS", single)
    client = _ConcurrentStrictClient([chest, spine], expected_in_flight=2)
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.state == "ready" and outcome.analysed_refs == {1: (first,), 2: (second,)}
    assert all(item["enable_thinking"] is True and item["thinking_budget"] == module.ANALYSIS_THINKING_BUDGET
               for item in client.kwargs)
    # 不支持结构化输出的替身不附加思考参数。
    assert module._analysis_output_kwargs(_Client([])) == {}


@pytest.mark.parametrize("quote, report", [
    # C02 形状：逐字抄录报告对比句，句中日期、检查标签与“伤后48小时复查”不是自有分析。
    ("伤后48小时复查头颅CT提示:2025-10-07 颅脑螺旋CT平扫 双侧额颞叶少许脑挫伤，较2025-10-06片颅内出血稍吸收减少，",
     "双侧额颞叶少许脑挫伤，硬膜下出血。较2025-10-06片颅内出血稍吸收减少，头皮肿胀减轻。"),
    # C01 形状：诊断依据只复述 CTA 所见再接序号诊断与“故考虑”。
    ("2026-07-31 颅内+颈动脉CT造影成像 头颈部CTA：双侧颈内动脉C6段管腔轻-中度狭窄，12.双侧颈内动脉狭窄，故考虑。",
     "双侧颈内动脉C6段管腔轻-中度狭窄，余管腔轻度狭窄。"),
])
def test_restated_report_with_labels_and_connectors_has_no_own_analysis(quote, report):
    import app.services.luxian_0609.exam_finding_analysis as module

    assert module._own_chars(quote, report) < module.MIN_OWN_CHARS


def test_real_analysis_keeps_own_content_after_label_stripping():
    import app.services.luxian_0609.exam_finding_analysis as module

    quote = "患者右侧肢体无力，结合CTA双侧颈内动脉C6段狭窄，考虑脑供血不足，加用阿托伐他汀稳定斑块"
    assert module._own_chars(quote, "双侧颈内动脉C6段管腔轻-中度狭窄。") >= module.MIN_OWN_CHARS


@pytest.mark.asyncio
@pytest.mark.parametrize("recheck_kind, expected_analysed", [("finding_linked", True), ("none", False)])
async def test_negative_event_is_rechecked_alone_and_only_confirmed_analysis_flips(recheck_kind, expected_analysed):
    """用户决定（2026-10-19）：整批判为未分析的事件单独复核一次；复核证实有分析才改判（C08、C04 漏看）。"""
    linked = "腰椎MRI示L4/5椎间盘突出压迫右侧神经根，右下肢放射痛明显，直腿抬高试验阳性，与本次报告所见相符，拟行手术。"
    projection = _projection(linked)
    ref = _report_ref(projection)
    recheck = _answer(ref, "finding_linked", linked) if recheck_kind == "finding_linked" else _answer(ref, "none")
    client = _Client([_answer(ref, "none"), recheck])
    outcome = await check_exam_finding_analysis(projection, client)
    assert outcome.state == "ready" and outcome.llm_call_count == 2
    assert outcome.analysed_refs == ({1: (ref,)} if expected_analysed else {1: ()})
    assert outcome.total_tokens == 30



@pytest.mark.asyncio
async def test_completed_analysis_conclusion_is_frozen_and_reused_without_model():
    """用户决定（2026-10-22）：同一份病历的分析核验结论首次确定后冻结，重跑不再调用模型、不再翻转。"""
    projection = _projection(LINKED)
    ref = _report_ref(projection)
    first = await check_exam_finding_analysis(
        projection, _Client([_answer(ref, "finding_linked", "L4/5椎间盘突出压迫右侧神经根")]))
    assert first.state == "ready" and first.llm_call_count == 1

    flipped = _Client([_answer(ref, "none")])
    reused = await check_exam_finding_analysis(projection, flipped)
    assert reused.state == "ready" and reused.analysed_refs == first.analysed_refs
    assert reused.llm_call_count == 0 and not flipped.prompts


@pytest.mark.asyncio
async def test_prompt_example7_distinguishes_targeted_management_from_generic_continuation():
    """合成正反例⑦：明确排除危重急症并针对具体异常给靶向处置算分析；复述后接常规延续观察仍算 generic_plan。"""
    report = "腹部CT示腹腔少量积液，肠管轻度扩张。"

    def _abdomen_projection(course_text: str):
        projection = build_exam_lab_text_projection(
            rows_by_source={
                "exam_master": (
                    {"exam_id": "EX-7", "exam_name": "腹部CT平扫", "exam_time": "2026-08-18 12:30:00",
                     "report_time": "2026-08-18 13:30:00", "exam_conclusion": report},
                ),
                "daily_course_record": (
                    {"record_time": "2026-08-18 15:00:00", "record_content": course_text},
                ),
            }
        )
        return apply_relevance_hints(projection, {1: "positive"})

    targeted_course = (
        "上级医师查房指出：腹部CT未见急性消化道穿孔或绞窄征象，密切监测腹痛及腹膜刺激征；"
        "另见肠管轻度扩张及少量积液，予禁食胃肠减压并控制补液速度。"
    )
    pos_proj = _abdomen_projection(targeted_course)
    pos_ref = _report_ref(pos_proj)
    pos_client = _Client([_answer(pos_ref, "management_linked", targeted_course, span="肠管轻度扩张")])
    pos_outcome = await check_exam_finding_analysis(pos_proj, pos_client)
    assert pos_outcome.analysed_refs == {1: (pos_ref,)}
    assert "⑦“复查腹部CT示腹腔少量积液、肠管轻度扩张。继续原方案，注意观察病情。”" in pos_client.prompts[0]
    assert "明确排除危重急症并针对具体异常所见给出靶向监测或处置" in pos_client.prompts[0]

    _reset_analysis_freeze()
    generic_course = "复查腹部CT示腹腔少量积液、肠管轻度扩张。继续原方案，注意观察病情。"
    neg_proj = _abdomen_projection(generic_course)
    neg_ref = _report_ref(neg_proj)
    neg_ans = _answer(neg_ref, "generic_plan", generic_course, span="肠管轻度扩张")
    neg_outcome = await check_exam_finding_analysis(neg_proj, _Client([neg_ans, neg_ans]))
    assert neg_outcome.analysed_refs == {1: ()}
    assert neg_outcome.gap_refs == {1: ((neg_ref, "plan_without_basis"),)}

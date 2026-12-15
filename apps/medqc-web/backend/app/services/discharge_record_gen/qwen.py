"""显式指定的千问起草。仅发送词表投影，逐句匹配本地可验证的改写。"""
import asyncio
import json
import os
import re
from time import monotonic
from typing import Literal

from fastapi import HTTPException

from ..luxian_0609.llm_prompt_privacy import (
    assert_no_known_identity, PatientPrivacyViolation, PrivacyIdentityContextError,
)
from ..luxian_0609.privacy_request_scope import luxian_0609_case_identity_scope
from ..luxian_0609.structured_output import unwrap_complete_json_fence
from ..patient_panorama_service import collect_case_identity_values
from .facts import LIMITS
from .selector import _SLOT, opinion_signals

QwenModel = Literal["qwen4-35b-a3b", "qwen3.8-flash"]
_WORDS = re.compile(
    r"主诉|现病史|患者|入院时|入院后|入院|出院后|出院医嘱|出院|查体|阳性|辅助检查|一般情况|"
    r"病情|诊断|治疗|给予|予以|予|调整|实施|施行|行|手术|术后|术中|术前|检查|检验|异常|结果|"
    r"提示|确诊|完善|复查|复诊|随访|转归|好转|恶化|加重|缓解|稳定|平稳|改善|症状|不适|"
    r"抗感染|输血|抢救|病理|会诊|化疗|放疗|引流|对症|支持|处理|继续|建议|计划|拟|待|若|"
    r"否认|拒绝|不同意|同意|要求|尚未|未|无|不|已|目前|今日|仍|因|经|后|及|并|[，。；：、]"
)
_BUDGET = {"entry": 10, "course": 48, "condition": 6}


def _project(quote):
    # 只复制白名单词，连续的其余内容替换为一个槽。没有自由文本或原始时间。
    parts = []
    pos = 0
    for match in _WORDS.finditer(quote):
        if match.start() != pos:
            parts.append("§")
        parts.append(match[0])
        pos = match.end()
    if pos != len(quote):
        parts.append("§")
    return "".join(parts)


def _candidates(facts):
    selected = {}
    for key, budget in _BUDGET.items():
        ids = [i for i, f in enumerate(facts) if not f["event"] and f["section"] == key]
        if len(ids) > budget:
            if key == "course":
                ids = [ids[round(j * (len(ids) - 1) / (budget - 1))] for j in range(budget)]
            else:
                ids = ids[:budget] if key == "entry" else ids[-budget:]
        selected.update((i, facts[i]) for i in ids)
    return selected


def _rewrite(fact, proposed):
    """不将模型文本插回病历。只匹配原句或同一句的受限书面表达。"""
    original = fact["quote"]
    if not proposed or proposed == _project(original):
        return original
    if fact["section"] in _BUDGET:
        short = re.sub(r"^(?:主诉|现病史)：\s*", "", original)
        for value in (short, original):
            for variant in (value, re.sub(r"给予|予以", "予", value)):
                if variant and _project(variant) == proposed:
                    return variant
    return None


def _client(model):
    if os.getenv("MEDQC_DISCHARGE_PROVIDER", "").strip().lower() != "alibaba":
        raise HTTPException(503, "出院记录尚未启用百炼，请联系管理员配置")
    from ..llm_config_loader import build_provider_runtime_config
    from ..qc_llm_client import SichuanQCLLMClient

    config = build_provider_runtime_config("alibaba", model)
    if (config.get("dispatch_mode") != "direct" or config.get("model") != model
            or not config.get("api_endpoint") or not config.get("api_key")):
        raise HTTPException(503, "所选千问模型配置不可用")
    return SichuanQCLLMClient(config)


def _prompt(candidates, signals):
    groups = {key: {} for key in _BUDGET}
    for i, fact in candidates.items():
        groups[fact["section"]][i] = _project(fact["quote"])
    return (
        "为出院记录选择并精炼原句。材料按栏目分组，每栏是编号到原句的映射。§代表不可变的事实。"
        "仅输出一个JSON对象。entry、course、condition分别是本栏选择的整数编号数组，"
        "有材料的栏目需选句，空栏用[]。不要列出全部候选，去掉重复病程。"
        "entry选主诉和阳性体征1至3句，course选重要治疗、检查、病情变化及转归，兼顾早中晚，最多10句，"
        "condition选最近状态最多2句。"
        "opinions是上级明确同意出院的意见段号数组，排除条件、否定、患方要求。意见格式是段号、是否上级查房、关键词。"
        "最后在edits中写出选中句的精炼表达，每项是[整数编号,改写后的句子]。"
        "只去掉句首的主诉：或现病史：，将给予或予以改为予。保留其余每个字、§和标点。原句不变不列入edits。"
        '格式示例 {"entry":[1],"course":[4,8],"condition":[9],"opinions":[],'
        '"edits":[[4,"入院后予§治疗。"]]}。以下为实际材料，勿照抄示例。'
        + json.dumps({"材料": groups, "意见": signals}, ensure_ascii=False, separators=(",", ":"))
    )


def _assemble(draft, candidates, signals, result, model):
    if not isinstance(result, dict) or set(result) - {*_BUDGET, "edits", "opinions"}:
        raise ValueError
    chosen = set()
    counts = dict.fromkeys(_BUDGET, 0)
    edits = {}
    rejected = 0
    for key in _BUDGET:
        indexes = result.get(key, [])
        if not isinstance(indexes, list):
            raise ValueError
        for i in indexes:
            if (type(i) is not int or i not in candidates or candidates[i]["section"] != key
                    or i in chosen or counts[key] >= LIMITS[key]):
                rejected += 1
                continue
            chosen.add(i)
            counts[key] += 1
    proposed = result.get("edits", [])
    suggested = result.get("opinions", [])
    if not chosen or not isinstance(proposed, list) or not isinstance(suggested, list):
        raise ValueError
    for row in proposed:
        if (not isinstance(row, list) or len(row) != 2 or not isinstance(row[1], str)
                or type(row[0]) is not int or row[0] not in chosen or row[0] in edits):
            rejected += 1
            continue
        i, text = row
        f = candidates[i]
        value = _rewrite(f, text)
        if value is None:
            rejected += 1
        elif value != f["quote"]:
            edits[i] = value
    base = draft.render(chosen)
    data = draft.render(chosen, edits) if edits else base
    if set(data["reminders"]) - set(base["reminders"]):
        rejected += len(edits)
        edits.clear()
        data = base
    for index in suggested:
        if type(index) is int and 0 <= index < len(signals):
            data["verification"]["opinions"][index]["suggested"] = True
        else:
            rejected += 1
    local = [f["title"] for f in data["fields"] if f["key"] in counts and f["evidence"]
             and not counts[f["key"]] and any(not r["event"] for r in f["evidence"])]
    data["generation"] = dict(model=model, selected=len(chosen), rewritten=len(edits),
                              rejected=rejected, local_sections=local)
    data["method"] = (f"{model} · 选取 {len(chosen)} 句 · 改写 {len(edits)} 句 · 未采纳 {rejected} 项"
                      + (" · 本地补齐" + "、".join(local) if local else ""))
    return data


async def compose_qwen(material, draft, model: QwenModel):
    ids = material.identity
    coords = (ids["institute_id"], ids["patient_id"], ids["visit_id"])
    rows = [material.registration, material.frontpage]
    rows.extend(d.get("raw") or {} for d in material.documents if d.get("doc_type") == "admission_record")
    names = {str(r.get(k) or "").strip() for r in rows for k in ("name", "patient_name", "pat_name")}
    names.discard("")
    if not names:
        raise HTTPException(409, "患者身份上下文不完整，未调用模型")
    candidates = _candidates(draft.facts)
    if not candidates:
        raise HTTPException(409, "无可供模型起草的病历材料")
    if not _SLOT.acquire(blocking=False):
        raise HTTPException(429, "起草模型忙，请稍后重试")
    try:
        identities = (*names, coords[0], *collect_case_identity_values(
            patient_id=coords[1], visit_id=coords[2], documents=rows,
        ))
        signals = opinion_signals(draft.meta["verification"]["opinions"])
        prompt = _prompt(candidates, signals)
        if len(prompt) > 18000:
            raise HTTPException(409, "脱敏材料超出起草上限，请使用本地摘录")
        with luxian_0609_case_identity_scope(case_coordinates=coords, identity_provider=lambda: identities):
            assert_no_known_identity(prompt, identities)
            client = await asyncio.to_thread(_client, model)
            start = monotonic()
            response = await asyncio.wait_for(client.generate(
                prompt, enable_thinking=False, temperature=0.0, max_completion_tokens=2048,
                response_format={"type": "json_object"}, allow_length_retry=False,
            ), timeout=90)
        if response.get("_mock") or response.get("model") != model:
            raise ValueError
        choice = response["choices"][0]
        if choice.get("finish_reason") != "stop":
            raise ValueError
        result = json.loads(unwrap_complete_json_fence(choice["message"]["content"]))
        data = _assemble(draft, candidates, signals, result, model)
        data["generation"]["elapsed_ms"] = round(1000 * (monotonic() - start))
        return data
    except (PatientPrivacyViolation, PrivacyIdentityContextError):
        raise HTTPException(409, "隐私校验未通过，已阻止起草") from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "指定模型调用或返回校验失败，请重试或切换模型") from None
    finally:
        _SLOT.release()

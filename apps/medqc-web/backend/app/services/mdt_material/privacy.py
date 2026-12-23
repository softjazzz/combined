"""所有 MDT 模型调用共用的封包、隐私检查及统计边界。"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from time import monotonic

from ..luxian_0609.llm_prompt_privacy import (
    assert_no_known_identity,
    assert_no_known_identity_in_model_request,
    is_luxian_0609_privacy_block,
    redact_luxian_0609_patient_privacy,
)
from ..luxian_0609.privacy_request_scope import (
    current_luxian_0609_redaction_identities,
    luxian_0609_case_identity_scope,
)
from ..patient_panorama_service import _scrub_known_identifiers


class PrivacyBlocked(RuntimeError):
    def __init__(self):
        super().__init__("mdt_privacy_blocked")


class ModelFailure(RuntimeError):
    def __init__(self):
        super().__init__("mdt_model_failed")


class GenerationRevoked(PermissionError):
    """排队期间停用或撤权，禁止按上游故障重试。"""


@dataclass(frozen=True, repr=False)
class IdentityScope:
    case_coordinates: tuple[str, str, str]
    identity_values: tuple[str, ...] = field(repr=False)
    binding_key: str = ""


def identities(identity: IdentityScope) -> tuple[str, ...]:
    """完整病例三键不能代替实际采集的身份值，旧源的绑定键允许空字符串。"""
    if (
        not isinstance(identity, IdentityScope)
        or not isinstance(identity.binding_key, str)
        or not isinstance(identity.case_coordinates, tuple)
        or len(identity.case_coordinates) != 3
        or not isinstance(identity.identity_values, tuple)
        or not all(
            isinstance(s, str) and s.strip() for s in (*identity.case_coordinates, *identity.identity_values)
        )
    ):
        raise PrivacyBlocked()
    coords = tuple(s.strip() for s in identity.case_coordinates)
    values = tuple(s.strip() for s in identity.identity_values)
    if not any(len(v) >= 2 and v not in coords for v in values):
        raise PrivacyBlocked()
    return tuple(dict.fromkeys((*coords, *values)))


def _spaced_labels(words: str) -> str:
    return "(?:" + "|".join(r"\s*".join(word) for word in words.split()) + ")"


_UNREG_ID_LABELS = (
    "(?:"
    + _spaced_labels(
        "身份证号码 身份证号 身份证 病案流水号 病案号码 病案编号 病案号 病历流水号 病历号码 病历编号 病历号 "
        "住院流水号 住院号码 住院编号 住院号 门诊流水号 门诊号码 门诊编号 门诊号 就诊流水号 就诊号码 就诊编号 就诊号 "
        "医保号码 医保编号 医保号 社保号码 社保编号 社保号 患者编号 病人编号 机构编号 机构代码 床位号 床位 床号"
    )
    + r"|病\s*案\s*(?:No\.?|ID)|患\s*者\s*ID|病\s*人\s*ID|patient_?id|visit_?id|institute_?id|mr_?no)"
)
_ID_SEG = r"[A-Za-z0-9Ａ-Ｚａ-ｚ０-９_-]+(?:[./-][A-Za-z0-9Ａ-Ｚａ-ｚ０-９_-]+)*"
_ID_CONT = (
    rf"(?:[ \t]+(?:(?=[A-Za-z0-9Ａ-Ｚａ-ｚ０-９_-]*[\d０-９]){_ID_SEG}"
    r"|(?-i:[A-ZＡ-Ｚ]{1,4})(?=[ \t\r\n]+[A-Za-z0-9Ａ-Ｚａ-ｚ０-９_-]*[\d０-９])"
    r"|(?-i:[A-ZＡ-Ｚ]{1,4})(?=$|[\s，,。；;！？、|]))"
    rf"|\r?\n[ \t]*(?=[A-Za-z0-9Ａ-Ｚａ-ｚ０-９_-]*[\d０-９]){_ID_SEG})*"
)
_UNREG_ID_VALUE = rf"(?:[+＋#加]?{_ID_SEG}{_ID_CONT}(?:号?床)?|\[[^\]\n]{{0,16}}已脱敏\])"
_UNREG_IDENTIFIER = re.compile(
    rf"(?:{_UNREG_ID_LABELS}\s*[:：=#]?\s*|床\s*[:：=]\s*){_UNREG_ID_VALUE}",
    re.I,
)
_UNREG_BED = re.compile(
    r"(?<!\d[:：.])(?<!\d)(?:(?<=ICU)|(?<=CCU)|(?<=EICU)|(?<=NICU)|(?<=RICU)|(?<![A-Za-z0-9])(?:加|[A-Za-z])?)\d{1,4}[A-Za-z]?\s*(?:号床|床号|床位|床)(?!旁|边|上|头|尾|垫|单|栏|位费|日)"
)
_UNREG_SIGN_ROLE = (
    r"(?:主治|主任|副主任|住院|经治|记录|会诊|手术|麻醉|上级|实习|进修|质控|管床|查房|核对|审核|报告|操作|书写|带教|值班|责任|主管)?"
    r"(?:医[师生]|护士|护师|药师|技师|术者|助手|记录者|主持人|审核人|签名者|操作者|患者|病人|家属|联系人|委托人)"
)
_SIGN_NAME = r"(?:[\u4e00-\u9fff·]{2,6}|[A-Za-z][A-Za-z .'-]{1,32})"
_SIGN_STOP = r"(?:日期|时间|记录|检查|检验|诊断|处理|意见|建议|病史|查体|主诉|现病史)"
_UNREG_SIGNATURE = re.compile(
    rf"{_UNREG_SIGN_ROLE}\s*签名(?:\s*[:：=]\s*"
    rf"(?:(?!{_SIGN_STOP}){_SIGN_NAME}"
    rf"(?:\s*(?:[/、,，]|[ \t]+)(?!{_SIGN_STOP}){_SIGN_NAME})*)?)?"
)
_UNREG_BLOOD_BAG = re.compile(
    r"(?<=输入|输注)\s*\d{9,18}(?=\s*(?:(?:AB|A|B|O)型|Rh))",
    re.I,
)
_UNREG_EXAM_FILM = re.compile(
    r"(?<=较)\s*(?:CT|MRI|MR|DR|CR|US|C)\d{6,14}(?=\s*片)",
    re.I,
)
_UNREG_DEVICE_MODEL = re.compile(
    r"(型号|批号|条码|序列号)\s*[:：=]\s*[A-Za-z0-9-]{4,24}",
)
_UNREG_PATIENT_NAME = re.compile(
    r"(?:(?:患者|病人|联系人|家属)\s*)?姓\s*名\s*[:：=]\s*(?:[\u4e00-\u9fff·]{2,6}|[A-Za-z][A-Za-z .'-]{1,32})"
    r"(?=\s*(?:入院|出院|性别|年龄|床号|住院号|病案号|科室|病区|日期|时间|民族|婚姻|职业|籍贯|地址|住址|电话|联系|[\n\r，,。；;：:|]|$))"
)
_UNREG_RESIDENCE = re.compile(
    r"(?:(?:现|家庭|户籍)?(?:住址|住地|住处|居住地|地址)|工作单位)(?:\s*[:：=]\s*|\s+)(?![\s，,。；;|])[^，,。；;|]+"
    r"|(?:家住|住于|住在|居住于?|现居(?:住于?)?|现住(?:于)?)\s*[:：=]?\s*(?![\s，,。；;|\n])[^，,。；;|\n]+"
)
_ISO_DATE_LIKE = re.compile(
    r"(?:(?<!\d)|(?<=\d{2}-\d{2}))(?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}:\d{2}|Z)?)?(?!\d)"
)
_REDACTION_TAG = re.compile(
    r"(?:(?:患者|病人|联系人)?姓名|(?:联系)?电话|手机(?:号码|号)?|身份证(?:号码|号)?|"
    r"(?:病案|病历|住院|门诊|就诊|医保|社保)(?:流水号|号码|编号|号)|床(?:位号|位|号)|"
    r"(?:现|家庭|户籍)?(?:住址|住地|住处|居住地|地址))?\s*[:：=]?\s*\[[^\]\n]{0,16}(?:已脱敏|医疗机构)\]"
)
_PRIVATE_MARKER = re.compile(
    r"已脱敏|姓名|电话(?!沟通|联系|告知|随访|通知|回访|咨询|询问|交待|交代|汇报|报告|报|危急值|请示|请|会诊|嘱|指导|协助|确认|复核|约定|预约|中|知情|同意|征求|征得|说明|解释|方式)|"
    r"手机|联系人|签名|身份证|证件|邮箱|微信|@|(?:\d[-()]*){7}|"
    r"(?:病案|病历|住院|门诊|就诊|医保|社保|机构|床位?)(?:流水号|编?号|编码|代码|ID|No\.?|[#:=：])|"
    r"(?:患者|病人)(?:流水号|编?号|编码|代码|ID|No\.?|姓名)|"
    r"(?:patient|visit|institute)_?id|mr_?no|[A-Z]{1,4}[-/]\d{3,}|[A-Z]{1,4}\d{4,}|\d+号?床(?!旁|边|上|头|尾|垫|单|栏|位费|日)|"
    r"(?:现|家庭|户籍)?(?:住址|住地|住处|居住地)|地址|工作单位|家住|住于|住在|居住于?|现居(?:住于?)?|现住(?:于)?|户籍|籍贯|小区|"
    r"[一-鿿]{1,12}(?:省|市|(?<!节|窝|脑|肺|肝|脾|肾|胸|腹|心|术|痛|盲|病|皮|颈|腰|骶|盆|颌|颊|额|颞|顶|枕|鞍|桥|门|峡|瓣|叶|段|带|域|分|软|灰|白)区|"
    r"县|镇(?!静|痛|咳|吐|定|压|喘|惊)|(?<!当地)乡|村|路|街|街道|巷|大道|社区|小区|弄|苑|园|湾|府|庭|里|城|新村)"
    r"[^，,。；;！？\n]{0,16}(?:县|镇(?!静|痛|咳|吐|定|压|喘|惊)|乡|村|组(?!织|合|成|分|学|别|间|内|外|检|胚)|号|栋|幢|楼|单元|(?<!脑|心|房|前|后|侧|鼓|肺|气|鼻|窦)室|一期|二期|三期)",
    re.I,
)
_SYSTEM_KEYS = frozenset(
    {"stage", "instruction", "instructions", "categories", "checklist", "limits", "max_items", "length"}
)
_COORDINATE_KEYS = frozenset(
    {
        "fact_id",
        "fact_ids",
        "cited_refs",
        "block_id",
        "segment_id",
        "alert",
        "alert_id",
        "rule",
        "rule_id",
        "document_refs",
        "suspect_refs",
    }
)
_INTERNAL_COORD = re.compile(r"^(?:[FXLOQ]\d{2,6}|C\d{1,4}|D\d+\.\d+|b-[a-z0-9-]+|[AR]\d{2,4})$")


def _is_internal_coord(key: str, value) -> bool:
    if key not in _COORDINATE_KEYS:
        return False
    if isinstance(value, str):
        return _INTERNAL_COORD.fullmatch(value) is not None
    if isinstance(value, (list, tuple)):
        return all(isinstance(item, str) and _INTERNAL_COORD.fullmatch(item) is not None for item in value)
    return False


def redact_unregistered_identifiers(text: str) -> str:
    """对未登记在身份集合中的病案号、流水号、床号、落款签名、片号/型号、表头姓名和住址做统一去标识。"""
    cleaned = _UNREG_RESIDENCE.sub("[已脱敏]", text)
    cleaned = _UNREG_PATIENT_NAME.sub("[已脱敏]", cleaned)
    cleaned = _UNREG_IDENTIFIER.sub("[已脱敏]", cleaned)
    cleaned = _UNREG_BED.sub("[已脱敏]", cleaned)
    cleaned = _UNREG_SIGNATURE.sub("[已脱敏]", cleaned)
    cleaned = _UNREG_BLOOD_BAG.sub("[已脱敏]", cleaned)
    cleaned = _UNREG_EXAM_FILM.sub("[已脱敏]", cleaned)
    cleaned = _UNREG_DEVICE_MODEL.sub(r"\1:[已脱敏]", cleaned)
    return cleaned


_ORPHAN_AFTER_REDACT = re.compile(
    r"\[[^\]\n]{0,16}(?:已脱敏|已隐藏编号)\][ \t]+(?P<tok>(?=[A-Z0-9Ａ-Ｚ０-９/-]*[\d０-９])[A-Z0-9Ａ-Ｚ０-９/-]{3,}|(?-i:[A-ZＡ-Ｚ]{2,4})(?=$|[\s，,。；;！？、|]))"
)
_CLINICAL_COORD_TOK = re.compile(r"^[FXLOQ]\d{2,6}$")


_CLINICAL_RANGE_WITH_UNIT = re.compile(
    r"(?<!\d)\d+(?:\.\d+)?[-~～–—]\d+(?:\.\d+)?(?=(?:ml/h|ml|l|g/l|mg/l|ng/ml|pg/ml|μmol/l|umol/l|mmol/l|u/l|iu/l|mmhg|kpa|kcal|cal|kj|%|％|℃|°c|cm|mm|kg|mg/d|g/d|mg|μg|ug|×10)(?![a-z]))",
    re.I,
)
_CLINICAL_RANGE_LABELED = re.compile(
    r"(?:参考(?:值|范围)?|尿量(?:约|为|由|介于|波动于)?)\d{2,5}(?:\.\d+)?[-~～–—]\d{2,5}(?:\.\d+)?(?!\d|-)"
)
_CLINICAL_LAB_MEASURE = re.compile(
    r"(?<![A-Za-z0-9])(?:NRS-?2002|FIB-?4[:：=]?\d+(?:\.\d+)?)(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])[A-Za-z]{1,8}(?:[-_]?[A-Za-z0-9]{1,4})?(?:[:：=<>≤≥])?\d+(?:\.\d+)?"
    r"(?=(?:ng/ml|pg/ml|ug/ml|μg/ml|mg/ml|mg/dl|mg/l|g/l|g/dl|mmol/l|μmol/l|umol/l|nmol/l|pmol/l|"
    r"u/l|iu/l|ku/l|u/ml|iu/ml|mmhg|kpa|%|％|℃|°c|ml/min|l/min|bpm|次/分|×10|\*10)(?![a-z]))",
    re.I,
)


def has_private_marker(text: str, *, allow_redaction_tags: bool = False) -> bool:
    """统一检测未登记身份标识、编号变体与住址，供建议摘录、全阶段模型出站与院外导出共用。"""
    if allow_redaction_tags:
        for match in _ORPHAN_AFTER_REDACT.finditer(text):
            if not _CLINICAL_COORD_TOK.fullmatch(match.group("tok")):
                return True
    source = _REDACTION_TAG.sub("", text) if allow_redaction_tags else text
    source = _ISO_DATE_LIKE.sub("", source)
    compact = re.sub(
        r"[\s\u00ad\u034f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]+",
        "",
        unicodedata.normalize("NFKC", source),
    )
    compact = _ISO_DATE_LIKE.sub("", compact)
    compact = _CLINICAL_RANGE_WITH_UNIT.sub("", compact)
    compact = _CLINICAL_RANGE_LABELED.sub("", compact)
    compact = _CLINICAL_LAB_MEASURE.sub("", compact)
    return _PRIVATE_MARKER.search(compact) is not None


_CLINICAL_ITEM_CODE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
_CLINICAL_NUMERIC_RANGE = re.compile(
    r"^(?:[<>≤≥]=?\s*)?[-+]?\d{1,6}(?:\.\d+)?(?:\s*[-~～–—至]\s*[-+]?\d{1,6}(?:\.\d+)?)?$"
)


def _assert_no_private_residue(value, *, key: str = "") -> None:
    if key in _SYSTEM_KEYS or _is_internal_coord(key, value):
        return
    if isinstance(value, str):
        if key == "item_code" and _CLINICAL_ITEM_CODE.fullmatch(value.strip()):
            return
        if key in {"reference_range", "value"} and _CLINICAL_NUMERIC_RANGE.fullmatch(value.strip()):
            return
        if has_private_marker(value, allow_redaction_tags=True):
            raise PrivacyBlocked()
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _assert_no_private_residue(item)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_private_residue(v, key=str(k))


def scrub(value, values: tuple[str, ...], *, key: str = ""):
    if _is_internal_coord(key, value):
        return list(value) if isinstance(value, tuple) else value
    if isinstance(value, str):
        if key in _SYSTEM_KEYS:
            return value
        redacted = redact_unregistered_identifiers(value)
        return _scrub_known_identifiers(
            redact_luxian_0609_patient_privacy(redacted, identity_values=values), values
        )
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [scrub(item, values) for item in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: scrub(item, values, key=k) for k, item in value.items()}
    if value is None or type(value) in (int, float, bool):
        return value
    raise PrivacyBlocked()


def preflight_document(content: str, values: tuple[str, ...]) -> str:
    """分段前检查整篇，分段边界不得使未标注姓名、病案号或住址绕过出站检查。"""
    try:
        safe = scrub(content, values)
        assert_no_known_identity(safe, values)
        _assert_no_private_residue(safe)
        return safe
    except Exception:
        raise PrivacyBlocked() from None


def model_key(client) -> str:
    """仅使用模型标识，不将端点、令牌或客户端对象写入统计与缓存。"""
    name = getattr(client, "model", None)
    return name if isinstance(name, str) else ""


# 不允许任意模型标签进入统计或错误日志。已彻底移除自动 repair、critic、compress 与 supplement 阶段。
_LIMITS = {
    "suggestions": 3000,
    "extract": 8192,
    "draft": 24576,
}


class _DuplicateJsonKeyError(ValueError):
    """JSON 对象包含重复键时触发的非敏感标记异常。"""


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _DuplicateJsonKeyError("duplicate_json_key")
    return result


def _invalid_constant(value):
    raise ValueError("invalid_json_constant")


_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*([\s\S]*?)\s*```\s*$", re.I)


def _strip_json_fence(content: object) -> str:
    if not isinstance(content, str):
        return ""
    stripped = content.strip()
    m = _JSON_FENCE_RE.fullmatch(stripped)
    return m.group(1).strip() if m else stripped


async def call_json(
    stage: str,
    payload: dict,
    identity: IdentityScope,
    *,
    client,
    thinking=False,
    stats=None,
    max_tokens: int | None = None,
) -> dict:
    """单次 JSON 对象请求。客户端的各次 HTTP 尝试仍受同一病例作用域保护。"""
    if (
        stage not in _LIMITS
        or not isinstance(payload, dict)
        or "stage" in payload
        or (thinking and stage != "draft")
    ):
        raise ModelFailure()
    values = identities(identity)
    options = dict(
        max_completion_tokens=min(_LIMITS[stage], max_tokens or _LIMITS[stage]),
        allow_length_retry=False,
        temperature=0.0,
        enable_thinking=thinking,
        response_format={"type": "json_object"},
    )
    try:
        with luxian_0609_case_identity_scope(
            case_coordinates=identity.case_coordinates, identity_provider=lambda: values
        ):
            effective = tuple(current_luxian_0609_redaction_identities())
            body = {"stage": stage, **scrub(payload, effective)}
            _assert_no_private_residue(body)
            prompt = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            assert_no_known_identity_in_model_request(
                {"messages": [{"role": "user", "content": prompt}], **options}, effective
            )
            started = monotonic()
            if stats is not None:
                info = stats.setdefault("stages", {}).setdefault(
                    stage,
                    dict(
                        model=model_key(client),
                        calls=0,
                        thinking=thinking,
                        elapsed_ms=0,
                        prompt_tokens=0,
                        completion_tokens=0,
                    ),
                )
                info["calls"] += 1
            try:
                response = await client.generate(prompt, **options)
            except GenerationRevoked:
                raise
            except Exception as exc:
                if is_luxian_0609_privacy_block(exc):
                    raise PrivacyBlocked() from None
                raise ModelFailure() from None
            finally:
                if stats is not None:
                    info["elapsed_ms"] += round((monotonic() - started) * 1000)
    except (ModelFailure, GenerationRevoked):
        raise
    except Exception:
        raise PrivacyBlocked() from None
    try:
        if stats is not None:
            usage = response.get("usage") or {}
            for key, alias in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
                count = usage.get(key, usage.get(alias, 0))
                if type(count) is int and count >= 0:
                    info[key] += count
        choice = response["choices"][0]
        finish_reason = choice.get("finish_reason")
        if stats is not None:
            info["last_finish_reason"] = str(finish_reason) if finish_reason is not None else "none"
        if response.get("_mock") or finish_reason not in ("stop", None):
            if stats is not None:
                info["last_parse_error"] = "mock_response" if response.get("_mock") else f"finish_reason_{finish_reason}"
            raise ValueError("invalid_finish_reason")
        raw_content = _strip_json_fence(choice["message"]["content"])
        result = json.loads(
            raw_content, object_pairs_hook=_object, parse_constant=_invalid_constant
        )
        if not isinstance(result, dict):
            if stats is not None:
                info["last_parse_error"] = "non_dict_root"
            raise ValueError("non_dict_root")
        assert_no_known_identity(result, effective)
        if scrub(result, effective) != result:
            raise PrivacyBlocked()
        return result
    except Exception as exc:
        if is_luxian_0609_privacy_block(exc) or isinstance(exc, PrivacyBlocked):
            raise PrivacyBlocked() from None
        if stats is not None and "last_parse_error" not in info:
            if isinstance(exc, _DuplicateJsonKeyError):
                info["last_parse_error"] = "duplicate_json_key"
            elif isinstance(exc, json.JSONDecodeError):
                info["last_parse_error"] = "json_decode_error"
            else:
                info["last_parse_error"] = "response_parse_error"
        raise ModelFailure() from None

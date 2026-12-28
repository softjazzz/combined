"""准备、提交和消费都从同一授权范围构造取材快照。原文和身份值只存在于本次调用。"""

from dataclasses import dataclass
from datetime import datetime, timezone
import logging

from fastapi import HTTPException

from ...schemas.mdt_material import PreparedCase, SuggestionRequest
from ..bundles.current_view import load_current_documents
from ..case_material_snapshot import fingerprint, source_binding
from ..clinical_source_contract import KEYS
from ..patient_panorama_service import collect_case_identity_values
from ...routers.patient_panorama import _load_authorized_qc_result
from .access import generation_enabled
from .clues import prepare_case
from .privacy import IdentityScope, PrivacyBlocked, identities, preflight_document
from .rules import nominate
from .snapshot import Snapshot, build_snapshot, parse_time
from .sources import SourceSet, load_registration, load_sources, read_scope
from .validation import has_directive


logger = logging.getLogger(__name__)


def model_client():
    from ..qc_llm_client import SichuanQCLLMClient
    from .privacy import ModelFailure

    client = SichuanQCLLMClient()
    if not getattr(client, "api_endpoint", None):
        raise ModelFailure()
    return client


@dataclass(repr=False)
class CaseContext:
    prepared: PreparedCase
    snapshot: Snapshot
    sources: SourceSet
    nominations: dict
    privacy: IdentityScope | None
    staff_names: tuple[str, ...] = ()
    registration: dict | None = None


def discharged_live(ctx: CaseContext) -> bool:
    return ctx.snapshot.mode == "live" and ctx.snapshot.discharge_time is not None


def source_outdated(ctx: CaseContext, saved_hash: str, *, legacy_ok: bool = False) -> bool:
    # 出院不一定改变截止前的取材指纹，但原实时稿已失去继续编辑和签署的资格。
    if discharged_live(ctx):
        return True
    if ctx.prepared.source_content_hash == saved_hash:
        return False
    if legacy_ok and ctx.prepared.legacy_source_content_hash and ctx.prepared.legacy_source_content_hash == saved_hash:
        return False
    return True


def _staff_names(documents):
    names = set()
    for doc in documents:
        for field in ("authors", "signatures", "participants"):
            for person in doc.get(field) or ():
                if isinstance(person, dict) and person.get("name"):
                    names.add(str(person["name"]).strip())
        for field in (
            "doctor_name",
            "apply_doctor",
            "physician_name",
            "attending_physician_sign",
            "request_physician",
            "prescribed_doctor",
        ):
            if doc.get(field):
                names.add(str(doc[field]).strip())
    return tuple(sorted(name for name in names if len(name) >= 2))


def selection_token(source_id: str, binding: str, case: dict) -> str:
    return fingerprint([source_id, binding, [case[k] for k in KEYS]])


def read_case(
    *,
    case: dict,
    user: dict,
    roles: set[str],
    source_id: str,
    mode=None,
    cutoff_time=None,
    anchor_type=None,
    anchor_record_id=None,
    for_model=False,
    for_export=False,
    historical=False,
) -> CaseContext:
    cutoff = parse_time(cutoff_time)
    if cutoff_time is not None and not cutoff:
        raise HTTPException(422, "必须指定完整截止日期和时间")
    key = tuple(case[k] for k in KEYS)
    try:
        binding = source_binding(key)
        privacy = None
        with read_scope(key):
            registration = load_registration(**case, for_model=for_model or for_export)
            payload = load_current_documents(**case, require_case_keys=True)
            try:
                from ..clinical_demo_ward.clock import get_demo_utc_now
                snap = build_snapshot(
                    payload["documents"],
                    registration,
                    now=get_demo_utc_now(),
                    mode=mode,
                    anchor_type=anchor_type,
                    anchor_record_id=anchor_record_id,
                    cutoff_time=cutoff,
                    historical=historical,
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            allowed_doc_ids = {
                key for doc in snap.documents for key in (doc.get("document_id"), *(doc.get("aliases") or ())) if key
            }
            sources = load_sources(
                **case,
                admission_time=snap.admission_time,
                cutoff_time=snap.cutoff_time,
                discharge_time=snap.discharge_time,
                allowed_doc_ids=allowed_doc_ids,
            )
            if for_model or for_export:
                values = collect_case_identity_values(
                    patient_id=key[1],
                    visit_id=key[2],
                    registration=registration,
                    documents=payload["documents"],
                )
                privacy = IdentityScope(key, values, fingerprint([source_id, binding]))
                identities(privacy)
        if binding != sources.binding_key or binding != source_binding(key):
            raise HTTPException(409, "mdt_source_changed")
        qc_result = _load_authorized_qc_result(current_user=user, roles=roles, **case)
        prepared = prepare_case(
            identity=case, registration=registration, snap=snap, sources=sources, qc_result=qc_result
        )
        nominations = {}
        if generation_enabled():
            nominations = nominate(snap, sources)
            prepared.generation_enabled = True
            prepared.source_token = selection_token(source_id, binding, case)
            prepared.nominations = {
                name: [{"id": item[id_key], "text": item["text"]} for item in nominations[name]]
                for name, id_key in (("rules", "rule_id"), ("anomalies", "alert_id"))
            }
        safe_reg = {
            k: registration.get(k)
            for k in (
                "sex",
                "age_year",
                "age_month",
                "age",
                "admission_dept_name",
                "discharge_dept_name",
                "admission_datetime",
                "discharge_datetime",
            )
            if registration.get(k) not in (None, "")
        }
        return CaseContext(
            prepared,
            snap,
            sources,
            nominations,
            privacy,
            _staff_names(payload["documents"]) if (for_model or for_export) else (),
            safe_reg,
        )
    except (HTTPException, PrivacyBlocked):
        raise
    except Exception as exc:
        logger.warning("mdt_read_case_failed error_type=%s", type(exc).__name__)
        raise HTTPException(503, "材料读取失败，请稍后重试") from None


def revalidate(
    body: SuggestionRequest,
    *,
    user: dict,
    roles: set[str],
    source_id: str,
    for_model=False,
    for_export=False,
    check_hash=True,
    historical=False,
) -> CaseContext:
    case = {k: getattr(body, k) for k in KEYS}
    binding = source_binding(tuple(case.values()))
    if not generation_enabled() or body.source_token != selection_token(source_id, binding, case):
        raise HTTPException(409, "mdt_source_changed")
    # 建议、提交、队列消费都从这里经过。旧版仍可读取。
    if for_model and (
        any(has_directive(p.text) for p in body.discussion_points)
        or any(has_directive(d) for d in body.departments)
    ):
        raise HTTPException(422, "mdt_directive")
    params = body.anchor.model_dump() if body.anchor else {}
    ctx = read_case(
        case=case,
        user=user,
        roles=roles,
        source_id=source_id,
        mode=body.mode,
        cutoff_time=body.cutoff_time,
        for_model=for_model,
        for_export=for_export,
        historical=historical and not for_model,
        **params,
    )
    if ctx.prepared.source_token != body.source_token:
        raise HTTPException(409, "mdt_source_changed")
    if check_hash and source_outdated(ctx, body.source_content_hash):
        raise HTTPException(409, "mdt_source_outdated")
    if for_model:
        # 在排队和抽取前预检医生输入。最终发给模型的整个请求仍由统一出站门禁检查。
        values = identities(ctx.privacy)
        for field in [*body.departments, *(p.text for p in body.discussion_points)]:
            preflight_document(field, values)
    return ctx

"""R2同步侧材料/判定合同；纯函数，不连接源、不调用规则或模型。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from medqc_ingest.clinical_daily import require
from medqc_ingest.domain import canonical_json, denormalize, sha256_hex

CONTRACT = "daily-material-r2-v3"
SOURCES = ("cache", "clinical")


def digest(value: Any) -> str:
    return sha256_hex(canonical_json(value))


@dataclass(frozen=True)
class CasePolicy:
    """一个批准病例；原机构值不被改写，canonical身份由批准映射单独提供。"""

    canonical_case: tuple[str, str, str]
    native_cases: tuple[tuple[str, str, str, str], ...]
    identity_version: str
    type_version: str
    rule_version: str
    approval_id: str
    # 显式同文书映射，不凭同号或正文自动认定。元素为cache/clinical完整源键JSON。
    links: tuple[tuple[str, str, str], ...] = ()
    # (来源, 源状态原值或None, 已批准语义)，未知状态不可用于等价确认。
    status_rules: tuple[tuple[str, str | None, str], ...] = ()
    shared_document_key_contract: str | None = None
    # 各类型需要比较的额外源字段，必须显式列出；缺列不能默认为相等。
    equivalence_fields: tuple[tuple[str, str], ...] = ()
    # 仅批准字段双方NULL可表示不适用；不能把缺列、空串或单边NULL放行。
    not_applicable_fields: tuple[tuple[str, str, str], ...] = ()
    # 首轮逐文书批准类型，不能以所在表名或unresolved_type自动批准。
    clinical_type_approvals: tuple[tuple[str, str, str], ...] = ()

    def validate(self) -> None:
        require(
            len(self.canonical_case) == 3
            and all(isinstance(v, str) and v.strip() for v in self.canonical_case),
            "material_canonical_identity",
        )
        require(
            bool(self.native_cases) and len(set(self.native_cases)) == len(self.native_cases),
            "material_native_cases",
        )
        require(
            all(
                len(k) == 4 and k[0] in SOURCES and all(isinstance(v, str) and v.strip() for v in k)
                for k in self.native_cases
            ),
            "material_native_identity",
        )
        require(
            all(
                isinstance(v, str) and v.strip()
                for v in (
                    self.identity_version,
                    self.type_version,
                    self.rule_version,
                    self.approval_id,
                )
            ),
            "material_policy_approval",
        )
        require(
            len({(s, v) for s, v, _ in self.status_rules}) == len(self.status_rules),
            "material_status_mapping_ambiguous",
        )
        require(
            all(
                s in SOURCES and isinstance(meaning, str) and meaning.strip()
                for s, _, meaning in self.status_rules
            ),
            "material_status_mapping",
        )
        require(
            self.shared_document_key_contract is None
            or bool(self.shared_document_key_contract.strip()),
            "material_shared_key_contract",
        )
        require(
            len(set(self.equivalence_fields)) == len(self.equivalence_fields)
            and all(a.strip() and b.strip() for a, b in self.equivalence_fields),
            "material_equivalence_fields",
        )
        require(
            len({(a, b) for a, b, _ in self.not_applicable_fields})
            == len(self.not_applicable_fields)
            and all(
                (a, b) in self.equivalence_fields and evidence.strip()
                for a, b, evidence in self.not_applicable_fields
            ),
            "material_not_applicable_contract",
        )
        require(
            len({k for k, _, _ in self.clinical_type_approvals})
            == len(self.clinical_type_approvals),
            "material_type_approval_ambiguous",
        )
        for key, kind, evidence in self.clinical_type_approvals:
            import json

            parts = json.loads(key)
            require(
                isinstance(parts, list)
                and len(parts) == 4
                and ("clinical", *parts[:3]) in self.native_cases
                and kind == "daily_course_record"
                and bool(evidence.strip()),
                "material_type_approval",
            )
        cache_keys, clinical_keys = [], []
        for cache, clinical, evidence in self.links:
            import json

            require(bool(evidence.strip()), "material_link_evidence")
            for source, key in (("cache", cache), ("clinical", clinical)):
                parts = json.loads(key)
                require(
                    isinstance(parts, list)
                    and len(parts) == 4
                    and all(isinstance(v, str) and v.strip() for v in parts),
                    "material_link_key",
                )
                require((source, *parts[:3]) in self.native_cases, "material_link_case")
            cache_keys.append(cache)
            clinical_keys.append(clinical)
        require(
            len(set(cache_keys)) == len(cache_keys)
            and len(set(clinical_keys)) == len(clinical_keys),
            "material_link_cardinality",
        )

    @property
    def case_id(self) -> str:
        return digest(self.canonical_case)

    @property
    def policy_hash(self) -> str:
        self.validate()
        return digest(asdict(self))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CasePolicy:
        d = dict(data)
        for key in (
            "canonical_case",
            "native_cases",
            "links",
            "status_rules",
            "equivalence_fields",
            "not_applicable_fields",
            "clinical_type_approvals",
        ):
            d[key] = tuple(tuple(x) if isinstance(x, (tuple, list)) else x for x in d.get(key, []))
        value = cls(**d)
        value.validate()
        return value


def material(
    source: str, raw: dict[str, Any], reference: dict[str, Any], target_payload: dict[str, Any]
) -> dict[str, Any]:
    require(source in SOURCES, "material_source")
    native = [
        denormalize(raw.get(k)) for k in ("institute_id", "patient_id", "visit_id", "document_id")
    ]
    require(all(isinstance(v, str) and v.strip() for v in native), "material_native_key")
    expected = (
        "web.daily_course_record" if source == "cache" else "clinical.public.daily_course_record"
    )
    require(
        reference.get("interface") == expected and reference.get("source_namespace") == source,
        "material_source_reference",
    )
    require(reference.get("row_hash") == digest(raw), "material_raw_hash")
    for key in ("source_epoch", "generation", "mapping_hash", "activation", "operation_id"):
        require(bool(reference.get(key)), "material_publication_reference")
    body = denormalize(raw.get("record_content"))
    require(body is None or isinstance(body, str), "material_body_type")

    def scalar(field: str) -> Any:
        value = denormalize(raw.get(field))
        require(value is None or isinstance(value, str), "material_scalar_type")
        return value

    record_time = scalar("record_datetime" if source == "cache" else "record_time")
    for v in (record_time,):
        if v is not None:
            try:
                parsed = datetime.fromisoformat(v)
            except ValueError:
                require(False, "material_time_format")
            require("T" in v or " " in v, "material_date_only")
            require(isinstance(parsed, datetime), "material_time_format")
    revision_identity = {
        k: reference[k]
        for k in (
            "source_namespace",
            "interface",
            "source_epoch",
            "generation",
            "mapping_hash",
            "activation",
        )
    }
    revision_identity["native_key"] = native
    native_fields = raw
    if source == "clinical":
        import json

        original = json.loads(denormalize(raw.get("source_payload")) or "{}")
        if "columns" in original and "values" in original:
            native_fields = dict(zip(original["columns"], original["values"], strict=True))
    return {
        "version_id": digest(revision_identity),
        "source_namespace": source,
        "source_object": expected,
        "native_key": native,
        "record_identity": digest([source, expected, native]),
        "source_revision": revision_identity,
        "publication": reference,
        "document_type": "daily_course_record" if source == "cache" else "UNCONFIRMED",
        "title": scalar("document_title"),
        "body": body,
        "record_time": record_time,
        "submit_time": scalar("submit_datetime" if source == "cache" else "submit_time"),
        "modified_time": scalar("last_modified_datetime" if source == "cache" else "modified_time"),
        "source_status": scalar("document_status" if source == "cache" else "source_status"),
        "raw_fields": raw,
        "native_fields": native_fields,
        "target_payload": target_payload,
    }


def time_equal(left: str | None, right: str | None) -> bool:
    if left is None or right is None:
        return False
    a, b = datetime.fromisoformat(left), datetime.fromisoformat(right)
    if (a.tzinfo is None) != (b.tzinfo is None):
        return False  # 禁止给无偏移时刻猜时区。
    return a == b


def confirmation_basis(items: list[dict[str, Any]]) -> dict[str, Any]:
    """按实际确认的材料版本固定证明，不串联每次immediate prior decision_id。"""
    basis = {}
    for item in items:
        if (
            item.get("source_namespace") != "clinical"
            or item.get("state") != "SUPPLEMENT_CONFIRMED"
        ):
            continue
        proof = item.get("confirmation", {})
        require(
            isinstance(proof, dict)
            and isinstance(proof.get("coverage"), dict)
            and isinstance(proof.get("policy_hash"), str)
            and proof.get("proof_hash") == digest(proof["coverage"]),
            "material_confirmation_basis_invalid",
        )
        basis[item["version_id"]] = {
            "policy_hash": proof["policy_hash"],
            "proof_hash": proof["proof_hash"],
            "confirmation_hash": digest(proof),
        }
    return basis


def input_hash(
    policy: CasePolicy,
    versions: list[dict[str, Any]],
    coverage: dict[str, Any],
    confirmations: dict[str, Any] | None = None,
) -> str:
    return digest(
        {
            "decision_contract": CONTRACT,
            "policy": policy.policy_hash,
            "versions": sorted(v["version_id"] for v in versions),
            "coverage": coverage,
            "confirmation_basis": confirmations or {},
        }
    )


def body_relation_hint(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """仅提示关联；不同已知事件时间的同文不合并，未知时间不能证明独立。"""
    a = "".join((left["body"] or "").split())
    b = "".join((right["body"] or "").split())
    if not a or not b:
        return False
    if a != b:
        return a in b or b in a
    x, y = left["record_time"], right["record_time"]
    if x is None or y is None:
        return True
    if (datetime.fromisoformat(x).utcoffset() is None) != (
        datetime.fromisoformat(y).utcoffset() is None
    ):
        return True
    return time_equal(x, y)


def coverage_scope(policy: CasePolicy, source: str) -> dict[str, Any]:
    return {
        "case_id": policy.case_id,
        "document_type": "daily_course_record",
        "native_cases": sorted([list(v[1:]) for v in policy.native_cases if v[0] == source]),
        "identity_version": policy.identity_version,
        "type_version": policy.type_version,
    }


def coverage_complete(
    policy: CasePolicy, source: str, versions: list[dict[str, Any]], evidence: dict[str, Any]
) -> bool:
    """固定受检范围的人工批准证明；目标行齐全本身不证明上游完整。"""
    ids = sorted(v["version_id"] for v in versions if v["source_namespace"] == source)
    if not (
        evidence.get("state") == "COMPLETE"
        and evidence.get("policy_hash") == policy.policy_hash
        and evidence.get("scope") == coverage_scope(policy, source)
        and evidence.get("source_versions") == ids
        and all(
            isinstance(evidence.get(k), str) and evidence[k].strip()
            for k in ("inspection_id", "approved_by", "evidence_ref", "cutoff", "observed_at")
        )
    ):
        return False
    try:
        cutoff = datetime.fromisoformat(evidence["cutoff"])
        observed = datetime.fromisoformat(evidence["observed_at"])
        return (
            cutoff.utcoffset() is not None
            and observed.utcoffset() is not None
            and cutoff <= observed
        )
    except ValueError:
        return False


def guard_publication(items: list[dict[str, Any]], coverage: dict[str, Any]) -> None:
    """当前补充未完成不能沿用旧确认；只影响补充及已关联事实，不修改历史输入。"""
    health = coverage.get("clinical", {}).get("publication_health", {})
    if not health.get("requires_reconfirmation"):
        return
    affected = {i["version_id"] for i in items if i["source_namespace"] == "clinical"}
    while True:
        expanded = affected | {
            i["version_id"] for i in items if set(i["related_versions"]) & affected
        }
        if expanded == affected:
            break
        affected = expanded
    for item in items:
        if item["version_id"] in affected:
            item.update(state="PENDING_RECONCILIATION", rule_usable=False)
            item["pending_reason"] = "CLINICAL_PUBLICATION_UNCONFIRMED"
            item.pop("confirmation", None)
            item.pop("confirmation_retained", None)


def reconcile(
    policy: CasePolicy,
    versions: list[dict[str, Any]],
    coverage: dict[str, Any],
    *,
    prior: dict[str, Any] | None = None,
) -> dict[str, Any]:
    policy.validate()
    versions = [dict(v) for v in versions]
    require(
        len({v["record_identity"] for v in versions}) == len(versions), "material_duplicate_head"
    )
    require(len({v["version_id"] for v in versions}) == len(versions), "material_duplicate_version")
    allowed = set(policy.native_cases)
    require(
        all((v["source_namespace"], *v["native_key"][:3]) in allowed for v in versions),
        "material_case_scope",
    )
    refs = {v["version_id"]: v for v in versions}
    cache = {
        canonical_json(v["native_key"]): v for v in versions if v["source_namespace"] == "cache"
    }
    clinical = {
        canonical_json(v["native_key"]): v for v in versions if v["source_namespace"] == "clinical"
    }
    status = {(s, value): meaning for s, value, meaning in policy.status_rules}
    approved_types = {key: kind for key, kind, _ in policy.clinical_type_approvals}
    for key, v in clinical.items():
        if key in approved_types:
            v["document_type"] = approved_types[key]
    states: dict[str, Any] = {}

    def state(
        v: dict[str, Any], kind: str, usable: bool, selected: bool, related: list[str]
    ) -> None:
        states[v["version_id"]] = {
            "state": kind,
            "rule_usable": usable,
            "selected": selected,
            "related_versions": sorted(related),
        }

    for v in cache.values():
        usable = bool(v["body"] and v["body"].strip())
        state(v, "BASE_CONFIRMED" if usable else "PENDING_RECONCILIATION", usable, True, [])

    # 先建立完整显式/共享键关联图。多对一/一对多组件整体待核，不能逐对覆盖冲突。
    graph: dict[str, set[str]] = {}
    edges = set()
    for a, b, _ in policy.links:
        if a in cache and b in clinical:
            edges.add((cache[a]["version_id"], clinical[b]["version_id"]))
    if policy.shared_document_key_contract:
        edges.update(
            (a["version_id"], b["version_id"])
            for a in cache.values()
            for b in clinical.values()
            if a["native_key"][-1] == b["native_key"][-1]
        )
    for a, b in edges:
        graph.setdefault(a, set()).add(b)
        graph.setdefault(b, set()).add(a)

    not_applicable = {(a, b) for a, b, _ in policy.not_applicable_fields}

    def fields_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
        for left, right in policy.equivalence_fields:
            if left not in a or right not in b:
                return False
            x, y = a[left], b[right]
            if x is None and y is None and (left, right) in not_applicable:
                continue
            if (
                x is None
                or y is None
                or any(isinstance(v, str) and not v.strip() for v in (x, y))
                or canonical_json(x) != canonical_json(y)
            ):
                return False
        return True

    visited: set[str] = set()
    for node in sorted(graph):
        if node in visited:
            continue
        component, todo = set(), [node]
        while todo:
            current = todo.pop()
            if current not in component:
                component.add(current)
                todo.extend(graph[current] - component)
        visited.update(component)
        pair = sorted(component)
        if len(component) != 2:
            for identity in pair:
                v = refs[identity]
                state(v, "ASSOCIATION_AMBIGUOUS", False, True, pair)
            continue
        linked = next(refs[i] for i in pair if refs[i]["source_namespace"] == "cache")
        v = next(refs[i] for i in pair if refs[i]["source_namespace"] == "clinical")
        if canonical_json(v["native_key"]) not in approved_types:
            state(linked, "PENDING_RECONCILIATION", False, True, pair)
            state(v, "IDENTITY_TYPE_UNRESOLVED", False, True, pair)
        elif linked["body"] != v["body"]:
            state(linked, "CONTENT_CONFLICT", False, True, pair)
            state(v, "CONTENT_CONFLICT", False, False, pair)
        elif (
            time_equal(linked["record_time"], v["record_time"])
            and linked["document_type"] == v["document_type"]
            and bool(v["body"] and v["body"].strip())
            and fields_equal(linked["native_fields"], v["native_fields"])
            and ("cache", linked["source_status"]) in status
            and ("clinical", v["source_status"]) in status
            and status[("cache", linked["source_status"])]
            == status[("clinical", v["source_status"])]
        ):
            state(linked, "EQUIVALENT_CONFIRMED", True, True, pair)
            state(v, "EQUIVALENT_CONFIRMED", True, False, pair)
        else:
            state(linked, "PENDING_RECONCILIATION", False, True, pair)
            state(v, "PENDING_RECONCILIATION", False, False, pair)

    complete = (
        all(
            coverage_complete(policy, source, versions, coverage.get(source, {}))
            for source in SOURCES
        )
        and coverage["cache"]["inspection_id"] == coverage["clinical"]["inspection_id"]
    )
    previous = {}
    if (
        prior
        and prior.get("contract") == CONTRACT
        and prior.get("policy_hash") == policy.policy_hash
        and prior.get("confirmation_basis") == confirmation_basis(prior["items"])
        and prior.get("input_hash")
        == input_hash(policy, prior["items"], prior["coverage"], prior["confirmation_basis"])
    ):
        previous = {i["version_id"]: i for i in prior["items"]}
    for native_key, v in sorted(clinical.items()):
        if v["version_id"] in visited:
            continue
        if native_key not in approved_types:
            state(v, "IDENTITY_TYPE_UNRESOLVED", False, True, [])
            continue
        hints = []
        for c in cache.values():
            if c["native_key"][-1] == v["native_key"][-1] or (
                c["document_type"] == v["document_type"] and body_relation_hint(c, v)
            ):
                hints.append(c["version_id"])
        if hints or v["body"] is None or not v["body"].strip():
            state(v, "PENDING_RECONCILIATION", False, True, hints)
            continue
        old = previous.get(v["version_id"], {})
        retained = (
            old.get("state") == "SUPPLEMENT_CONFIRMED"
            and old.get("confirmation", {}).get("policy_hash") == policy.policy_hash
            and bool(old.get("confirmation", {}).get("proof_hash"))
            and old["confirmation"]["proof_hash"] == digest(old["confirmation"].get("coverage"))
        )
        if complete or retained:
            state(v, "SUPPLEMENT_CONFIRMED", True, True, [])
            states[v["version_id"]]["confirmation"] = (
                {
                    "policy_hash": policy.policy_hash,
                    "inspection_id": coverage["cache"]["inspection_id"],
                    "proof_hash": digest(coverage),
                    "coverage": coverage,
                }
                if complete
                else old["confirmation"]
            )
            states[v["version_id"]]["confirmation_retained"] = not complete
        else:
            state(v, "PENDING_RECONCILIATION", False, True, [])
            states[v["version_id"]]["pending_reason"] = "INSPECTION_SCOPE_UNCONFIRMED"
    items = [{**refs[k], **states[k]} for k in sorted(states)]
    for item in items:
        item["field_availability"] = {
            "body": "AVAILABLE" if item["body"] and item["body"].strip() else "EMPTY_OR_NULL",
            "record_time": "PRESENT_WITHOUT_INFERRED_TIMEZONE"
            if item["record_time"]
            else "UNKNOWN",
            "source_status": "SEMANTICS_APPROVED"
            if (item["source_namespace"], item["source_status"]) in status
            else "UNCONFIRMED",
            "document_type": "APPROVED"
            if item["document_type"] == "daily_course_record"
            else "UNCONFIRMED",
        }
    guard_publication(items, coverage)
    basis = confirmation_basis(items)
    result = {
        "contract": CONTRACT,
        "case_id": policy.case_id,
        "input_hash": input_hash(policy, versions, coverage, basis),
        "confirmation_basis": basis,
        "identity_mapping_version": policy.identity_version,
        "type_mapping_version": policy.type_version,
        "rule_version": policy.rule_version,
        "policy_hash": policy.policy_hash,
        "coverage": coverage,
        "items": items,
        "can_judge_clinical_absence": False,
        "selection": [i["version_id"] for i in items if i["selected"]],
        "rule_materials": [i["version_id"] for i in items if i["selected"] and i["rule_usable"]],
    }
    # 只返回完整内容的不可变值，不持有输入引用。任务ID不参与判定身份。
    import json

    frozen: dict[str, Any] = json.loads(canonical_json(result))
    return frozen

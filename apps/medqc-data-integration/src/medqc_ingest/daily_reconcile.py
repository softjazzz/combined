"""独立消费正式发布证据、持久重判、同CDM一致性材料清单。

不挂到基础发布事务；无自动线程/计划。调用者显式批准病例及轮询范围。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
from typing import Any

from medqc_ingest.clinical_daily import (
    KEYS,
    ClinicalContract,
    ClinicalScope,
    independent_database,
    require,
    validate_record_status,
)
from medqc_ingest.config import PostgresSettings
from medqc_ingest.daily_materials import (
    CONTRACT,
    CasePolicy,
    body_relation_hint,
    confirmation_basis,
    coverage_complete,
    digest,
    guard_publication,
    input_hash,
    material,
    reconcile,
)
from medqc_ingest.domain import (
    ErrorKind,
    IngestError,
    InterfaceSpec,
    PublishSpec,
    advisory_lock_key,
    canonical_json,
    normalize,
    project_record,
    resolve_interface,
)
from medqc_ingest.repositories.postgres import _connect, _ident

LOCK = advisory_lock_key("clinical-daily-r2:material-writer")


def _publish(spec: InterfaceSpec) -> PublishSpec:
    if spec.publish is None:
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "material_publish_contract_required")
    return spec.publish


def _transaction(settings: PostgresSettings, readonly: bool = False) -> Any:
    role = (
        "ingest"
        if settings.database.startswith(("medqc_sync_ingest", "delivery_ingest_"))
        else "cdm"
    )
    require(readonly or role == "cdm", "material_write_target_scope")
    independent_database(settings, role)
    c = _connect(settings, ErrorKind.CDM_CONNECT, "material_connect", readonly=readonly)
    with c.cursor() as q:
        q.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ "
            + ("READ ONLY" if readonly else "READ WRITE")
        )
        q.execute("SET LOCAL statement_timeout='15s'")
        q.execute("SET LOCAL lock_timeout='3s'")
        if not readonly:
            q.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
    return c


def _pending(q: Any, case_id: str, reason: str) -> None:
    q.execute(
        "INSERT INTO sync_material.pending(case_id,reason) VALUES(%s,%s) "
        "ON CONFLICT(case_id) DO UPDATE SET reason=excluded.reason,requested_at=now()",
        (case_id, reason),
    )


def set_policy(cdm: PostgresSettings, policy: CasePolicy) -> bool:
    policy.validate()
    with closing(_transaction(cdm)) as c, c.cursor() as q:
        q.execute(
            "INSERT INTO sync_material.policy_version VALUES(%s,%s,%s::jsonb) "
            "ON CONFLICT DO NOTHING",
            (policy.policy_hash, policy.case_id, canonical_json(asdict(policy))),
        )
        q.execute(
            "SELECT policy_hash FROM sync_material.case_policy WHERE case_id=%s", (policy.case_id,)
        )
        prior = q.fetchone()
        if prior and prior[0] == policy.policy_hash:
            c.rollback()
            return False
        q.execute(
            "INSERT INTO sync_material.case_policy VALUES(%s,%s) ON CONFLICT(case_id) "
            "DO UPDATE SET policy_hash=excluded.policy_hash",
            (policy.case_id, policy.policy_hash),
        )
        q.execute("DELETE FROM sync_material.case_binding WHERE case_id=%s", (policy.case_id,))
        q.executemany(
            "INSERT INTO sync_material.case_binding VALUES(%s,%s,%s)",
            [(policy.case_id, v[0], digest(v[1:])) for v in policy.native_cases],
        )
        _pending(q, policy.case_id, "mapping_or_rule_changed")
        c.commit()
        return True


def set_coverage(
    cdm: PostgresSettings,
    policy: CasePolicy,
    source: str,
    coverage: dict[str, Any],
    *,
    clinical_contract: ClinicalContract | None = None,
) -> None:
    require(source in {"cache", "clinical"}, "material_coverage_source")
    require("publication_health" not in coverage, "clinical_publication_health_managed")
    require(
        coverage.get("state") in {"COMPLETE", "OBSERVED", "FAILED", "PARTIAL", "UNKNOWN"},
        "material_coverage_state",
    )
    require(
        coverage.get("scope") is not None and coverage.get("observed_at") is not None,
        "material_coverage_evidence",
    )
    with closing(_transaction(cdm)) as c, c.cursor() as q:
        q.execute(
            "SELECT policy_hash FROM sync_material.case_policy WHERE case_id=%s", (policy.case_id,)
        )
        require(q.fetchone() == (policy.policy_hash,), "material_policy_not_current")
        q.execute(
            "SELECT coverage_json FROM sync_material.coverage WHERE case_id=%s "
            "AND source_namespace=%s",
            (policy.case_id, source),
        )
        prior_coverage = q.fetchone()
        health = prior_coverage[0].get("publication_health") if prior_coverage else None
        if health:
            health = dict(health)
            if coverage["state"] == "COMPLETE":
                require(health["state"] == "READY_FOR_INSPECTION", "clinical_publication_not_ready")
                require(
                    coverage.get("publication_token") == health["token"],
                    "clinical_publication_reconfirmation_required",
                )
                health["requires_reconfirmation"] = False
            coverage = {**coverage, "publication_health": health}
        if coverage["state"] == "COMPLETE":
            require(clinical_contract is not None, "material_completion_contract_required")
            assert clinical_contract is not None
            _, versions, _ = _inputs(q, policy.case_id)
            require(
                coverage_complete(policy, source, versions, coverage),
                "material_completion_evidence_invalid",
            )
            require(
                _target_current(
                    q,
                    policy,
                    {
                        "cache": resolve_interface("web.daily_course_record"),
                        "clinical": clinical_contract.spec,
                    },
                ),
                "material_completion_inputs_not_current",
            )
        q.execute(
            "SELECT coverage_json FROM sync_material.coverage WHERE case_id=%s "
            "AND source_namespace=%s",
            (policy.case_id, source),
        )
        old = q.fetchone()
        if old is None or old[0] != coverage:
            q.execute(
                "INSERT INTO sync_material.coverage VALUES(%s,%s,%s::jsonb) "
                "ON CONFLICT(case_id,source_namespace) DO UPDATE SET "
                "coverage_json=excluded.coverage_json",
                (policy.case_id, source, canonical_json(coverage)),
            )
            _pending(q, policy.case_id, "source_coverage_changed")
        c.commit()


def _store_material(q: Any, value: dict[str, Any]) -> bool:
    encoded = canonical_json(value)
    q.execute(
        "INSERT INTO sync_material.document_version VALUES(%s,%s,%s,%s,%s::jsonb) "
        "ON CONFLICT DO NOTHING",
        (
            value["version_id"],
            value["record_identity"],
            value["source_namespace"],
            digest(value["native_key"][:3]),
            encoded,
        ),
    )
    q.execute(
        "SELECT material_json FROM sync_material.document_version WHERE version_id=%s",
        (value["version_id"],),
    )
    require(q.fetchone()[0] == value, "material_immutable_version_conflict")
    q.execute(
        "SELECT version_id FROM sync_material.document_head WHERE record_identity=%s",
        (value["record_identity"],),
    )
    prior = q.fetchone()
    if prior and prior[0] == value["version_id"]:
        return False
    q.execute(
        "INSERT INTO sync_material.document_head VALUES(%s,%s,%s,%s) "
        "ON CONFLICT(record_identity) DO UPDATE SET version_id=excluded.version_id,"
        "source_namespace=excluded.source_namespace,native_case_hash=excluded.native_case_hash",
        (
            value["record_identity"],
            value["version_id"],
            value["source_namespace"],
            digest(value["native_key"][:3]),
        ),
    )
    q.execute(
        "SELECT case_id FROM sync_material.case_binding WHERE source_namespace=%s "
        "AND native_case_hash=%s",
        (value["source_namespace"], digest(value["native_key"][:3])),
    )
    for row in q.fetchall():
        _pending(q, row[0], "published_source_version_changed")
    return True


def _sync_publication_health(
    iq: Any,
    tq: Any,
    policy: CasePolicy,
    contract: ClinicalContract,
    *,
    coverage_table: str = "sync_material.coverage",
    held_document_evidence: dict[str, str] | None = None,
) -> None:
    """有界采集证据是持久通知源；不以最大批次或成功状态证明完整发布。"""
    require(
        coverage_table in {"sync_material.coverage", "sync_material.primary_coverage"},
        "clinical_health_table_scope",
    )
    cases = [list(k[1:]) for k in policy.native_cases if k[0] == "clinical"]
    if not cases:
        return
    facts: list[Any] = []
    issues: set[str] = set()
    inspected: set[int] = set()
    incomplete = False
    held_unpublished = []
    inspection_cases = list(cases)
    for case in cases:
        # 失败/部分读取不能替代此前完整采集范围，更不能遮蔽其尚未发布的修订。
        iq.execute(
            "SELECT x.batch_id,x.scope_hash,x.scope_json,x.column_names,x.fully_read,"
            "b.status,b.rows_fetched FROM sync_ops.clinical_capture x "
            "JOIN sync_ops.sync_batch b USING(batch_id) WHERE b.interface_name=%s "
            "AND x.scope_json->'native_cases' @> %s::jsonb "
            "ORDER BY (x.fully_read AND b.status='succeeded') DESC,x.batch_id DESC LIMIT 1",
            (contract.spec.name, canonical_json([case])),
        )
        capture = iq.fetchone()
        if capture is None or capture[0] in inspected:
            continue
        batch, scope_hash, scope_json, columns, fully_read, status, fetched = capture
        inspected.add(batch)
        facts.append([batch, scope_hash, fully_read, status])
        if not fully_read or status != "succeeded":
            # 未确认源变化的读取失败不撤销同版本历史事实，也不能解除已有阻断。
            incomplete = True
            continue
        require(len(scope_json["native_cases"]) <= 20, "clinical_health_scope_budget")
        inspection_cases.extend(scope_json["native_cases"])
        if columns != list(contract.columns) or scope_json.get("contract_hash") != contract.digest:
            issues.add("clinical_record_status_evidence_missing")
        iq.execute(
            "SELECT r.payload,r.row_hash FROM sync_delivery.membership m "
            "JOIN sync_delivery.revision r ON r.generation=m.generation "
            "AND r.interface_name=m.interface_name AND r.source_key_hash=m.source_key_hash "
            "WHERE m.batch_id=%s AND m.interface_name=%s LIMIT 20001",
            (batch, contract.spec.name),
        )
        members = iq.fetchall()
        require(len(members) <= 20000, "clinical_health_row_budget")
        if len(members) != fetched:
            issues.add("clinical_lifecycle_membership_incomplete")
        for payload, row_hash in members:
            if digest(payload) != row_hash:
                issues.add("clinical_lifecycle_raw_hash")
            try:
                validate_record_status(payload, contract)
            except IngestError as error:
                issues.add(error.location)
    iq.execute("SELECT epoch::text FROM sync_delivery.identity")
    epoch = iq.fetchone()[0]
    facts.append(["epoch", epoch])
    for native_case in sorted({tuple(k) for k in inspection_cases}):
        iq.execute(
            "SELECT p.source_key_hash,p.payload,p.row_hash,v.generation "
            "FROM cache_raw.source_record p LEFT JOIN sync_delivery.current_revision v "
            "ON v.interface_name=p.interface_name AND v.source_key_hash=p.source_key_hash "
            "WHERE p.interface_name=%s AND p.payload->>'institute_id'=%s "
            "AND p.payload->>'patient_id'=%s AND p.payload->>'visit_id'=%s "
            "ORDER BY p.source_key_hash LIMIT 20001",
            (contract.spec.name, *native_case),
        )
        rows = iq.fetchall()
        require(len(rows) <= 20000, "clinical_health_row_budget")
        for key, payload, row_hash, generation in rows:
            if digest(payload) != row_hash or digest({k: payload[k] for k in KEYS}) != key:
                issues.add("clinical_lifecycle_raw_hash")
            try:
                validate_record_status(payload, contract)
            except IngestError as error:
                issues.add(error.location)
            tq.execute(
                "SELECT r.generation FROM sync_delivery.receipt r "
                "JOIN sync_delivery.contract c ON c.interface_name=r.interface_name "
                "AND c.source_epoch=r.source_epoch AND c.mapping_hash=r.mapping_hash "
                "AND c.activation=r.activation WHERE r.interface_name=%s "
                "AND r.source_epoch=%s AND r.source_key_hash=%s",
                (contract.spec.name, epoch, key),
            )
            receipt = tq.fetchone()
            if generation is None or receipt != (generation,):
                isolated_hold = (
                    held_document_evidence is not None
                    and generation is not None
                    and held_document_evidence.get(payload["document_id"])
                    == digest([key, generation, row_hash, "HOLD"])
                )
                if isolated_hold:
                    held_unpublished.append(key)
                    facts.append(["HOLD_NOT_MATERIALIZED", key, generation])
                else:
                    issues.add("clinical_revision_not_published")
            facts.append([digest(native_case), key, generation, row_hash, receipt])
    tq.execute(
        "SELECT coverage_json FROM " + coverage_table + " "
        "WHERE case_id=%s AND source_namespace='clinical'",
        (policy.case_id,),
    )
    row = tq.fetchone()
    coverage = dict(row[0]) if row else {}
    previous = coverage.get("publication_health", {})
    if incomplete and previous.get("requires_reconfirmation"):
        issues.update(previous.get("reasons", []))
        issues.add("clinical_capture_incomplete")
    if not issues and not previous:
        return
    state = "BLOCKED" if issues else "READY_FOR_INSPECTION"
    token = digest({"policy": policy.policy_hash, "facts": facts, "issues": sorted(issues)})
    if previous.get("token") == token and previous.get("state") == state:
        return
    coverage.update(
        state="PARTIAL" if issues else "OBSERVED",
        scope=coverage.get("scope", "APPROVED_CASES"),
        observed_at=coverage.get("observed_at"),
        publication_health={
            "state": state,
            "token": token,
            "requires_reconfirmation": True,
            "reasons": sorted(issues),
            "batch_ids": sorted(inspected),
            **(
                {"held_unpublished": sorted(held_unpublished)}
                if held_document_evidence is not None
                else {}
            ),
        },
    )
    tq.execute(
        "INSERT INTO " + coverage_table + " VALUES(%s,'clinical',%s::jsonb) "
        "ON CONFLICT(case_id,source_namespace) DO UPDATE SET coverage_json=excluded.coverage_json",
        (policy.case_id, canonical_json(coverage)),
    )
    if coverage_table == "sync_material.coverage":
        _pending(tq, policy.case_id, "clinical_publication_unconfirmed")


def refresh_clinical_publication(
    ingest: PostgresSettings,
    cdm: PostgresSettings,
    contract: ClinicalContract,
    scope: ClinicalScope,
    *,
    fault: Callable[[str], None] = lambda _: None,
) -> None:
    """发布前先失效；即使通知事务失败，后续显式poll可从原采集/修订重建。"""
    scope.validate(contract)
    with closing(_transaction(ingest, readonly=True)) as src, closing(_transaction(cdm)) as dst:
        with src.cursor() as iq, dst.cursor() as tq:
            cases = [digest(case) for case in scope.native_cases]
            tq.execute(
                "SELECT DISTINCT p.policy_json::text FROM sync_material.case_binding b "
                "JOIN sync_material.case_policy c USING(case_id) "
                "JOIN sync_material.policy_version p ON p.policy_hash=c.policy_hash "
                "WHERE b.source_namespace='clinical' AND b.native_case_hash=ANY(%s)",
                (cases,),
            )
            policies = [CasePolicy.from_dict(json.loads(r[0])) for r in tq.fetchall()]
            for policy in policies:
                _sync_publication_health(iq, tq, policy, contract)
            fault("before_clinical_health_commit")
        dst.commit()
        src.rollback()


def poll_confirmed(
    ingest: PostgresSettings,
    cdm: PostgresSettings,
    policy: CasePolicy,
    clinical_contract: ClinicalContract,
    *,
    fault: Callable[[str], None] = lambda _: None,
) -> dict[str, int]:
    """扫描限定病例的已确认回执，通知丢失/clinical未变时同样能恢复。

    源epoch、interface、key、generation、mapping、activation及operation均核对；
    不使用MAX(batch)、不发布、不改原始receipt/pending。它不是基础发布前置条件。
    """
    policy.validate()
    specs = {
        "cache": resolve_interface("web.daily_course_record"),
        "clinical": clinical_contract.spec,
    }
    observed = changed = 0
    with closing(_transaction(ingest, readonly=True)) as src, closing(_transaction(cdm)) as dst:
        with src.cursor() as iq, dst.cursor() as tq:
            tq.execute(
                "SELECT policy_hash FROM sync_material.case_policy WHERE case_id=%s",
                (policy.case_id,),
            )
            require(tq.fetchone() == (policy.policy_hash,), "material_policy_not_current")
            _sync_publication_health(iq, tq, policy, clinical_contract)
            for source, inst, patient, visit in policy.native_cases:
                spec = specs[source]
                iq.execute(
                    "SELECT source_key_hash FROM cache_raw.source_record WHERE interface_name=%s "
                    "AND payload->>'institute_id'=%s AND payload->>'patient_id'=%s "
                    "AND payload->>'visit_id'=%s ORDER BY source_key_hash LIMIT 20001",
                    (spec.name, inst, patient, visit),
                )
                keys = [r[0] for r in iq.fetchall()]
                require(len(keys) <= 20000, "material_poll_scope_limit")
                for key in keys:
                    tq.execute(
                        "SELECT r.source_epoch::text,r.generation,r.mapping_hash,r.activation "
                        "FROM sync_delivery.receipt r JOIN sync_delivery.contract c "
                        "ON c.interface_name=r.interface_name AND c.source_epoch=r.source_epoch "
                        "AND c.mapping_hash=r.mapping_hash AND c.activation=r.activation "
                        "WHERE r.interface_name=%s AND r.source_key_hash=%s",
                        (spec.name, key),
                    )
                    receipt = tq.fetchone()
                    if receipt is None:
                        continue  # 原始数据存在不等于已发布。
                    epoch, generation, mapping, activation = receipt
                    iq.execute(
                        "SELECT payload,row_hash,completed_at FROM sync_delivery.revision "
                        "WHERE interface_name=%s AND source_key_hash=%s AND generation=%s",
                        (spec.name, key, generation),
                    )
                    row = iq.fetchone()
                    require(row is not None, "material_published_revision_missing")
                    raw, row_hash, completed = row
                    require(
                        digest(raw) == row_hash
                        and digest({k: raw[k] for k in spec.key_fields}) == key,
                        "material_published_hash",
                    )
                    iq.execute("SELECT epoch::text FROM sync_delivery.identity")
                    require(iq.fetchone() == (epoch,), "material_source_epoch_mismatch")
                    iq.execute(
                        "SELECT 1 FROM sync_delivery.membership m JOIN sync_ops.sync_batch b "
                        "ON b.batch_id=m.batch_id WHERE m.interface_name=%s "
                        "AND m.generation=%s AND b.status='succeeded' LIMIT 1",
                        (spec.name, generation),
                    )
                    require(iq.fetchone() is not None, "material_membership_unconfirmed")
                    tq.execute(
                        "SELECT o.operation_id::text FROM sync_delivery.operation o "
                        "JOIN sync_delivery.operation_item i ON i.operation_id=o.operation_id "
                        "WHERE o.source_epoch=%s AND o.interface_name=%s AND o.mapping_hash=%s "
                        "AND o.queue_hash=%s AND i.source_key_hash=%s AND i.generation=%s "
                        "ORDER BY o.commit_order ASC LIMIT 1",
                        (epoch, spec.name, mapping, digest([mapping, activation]), key, generation),
                    )
                    operation = tq.fetchone()
                    require(operation is not None, "material_operation_unconfirmed")
                    projected = project_record(spec, raw, completed)
                    columns = _publish(spec).target_columns
                    where = " AND ".join(_ident(k) + "=%s" for k in _publish(spec).primary_key)
                    tq.execute(
                        "SELECT "
                        + ",".join(map(_ident, columns))
                        + " FROM "
                        + _ident(_publish(spec).schema)
                        + "."
                        + _ident(_publish(spec).table)
                        + " WHERE "
                        + where,
                        tuple(projected[k] for k in _publish(spec).primary_key),
                    )
                    actual = tq.fetchall()
                    require(
                        len(actual) == 1
                        and dict(zip(columns, actual[0], strict=True)) == projected,
                        "material_target_not_equal",
                    )
                    # 使用规范JSON保留时间类型信息，快照不再查询current正文。
                    target_payload = {k: normalize(v) for k, v in projected.items()}
                    ref = {
                        "source_namespace": source,
                        "interface": spec.name,
                        "source_epoch": epoch,
                        "source_key_hash": key,
                        "generation": generation,
                        "row_hash": row_hash,
                        "mapping_hash": mapping,
                        "activation": activation,
                        "operation_id": operation[0],
                    }
                    if source == "clinical":
                        iq.execute(
                            "SELECT endpoint_json FROM sync_ops.clinical_origin "
                            "WHERE interface_name=%s",
                            (spec.name,),
                        )
                        origin = iq.fetchone()
                        require(origin is not None, "material_clinical_origin_missing")
                        ref["source_origin"] = origin[0]
                    value = material(source, raw, ref, target_payload)
                    observed += 1
                    changed += _store_material(tq, value)
            fault("before_material_commit")
        dst.commit()
        src.rollback()
    return {"observed": observed, "changed": changed}


def _inputs(q: Any, case_id: str) -> tuple[CasePolicy, list[dict[str, Any]], dict[str, Any]]:
    q.execute(
        "SELECT p.policy_json FROM sync_material.case_policy c "
        "JOIN sync_material.policy_version p ON p.policy_hash=c.policy_hash WHERE c.case_id=%s",
        (case_id,),
    )
    row = q.fetchone()
    require(row is not None, "material_case_policy_missing")
    policy = CasePolicy.from_dict(row[0])
    q.execute(
        "SELECT v.material_json FROM sync_material.case_binding b "
        "JOIN sync_material.document_head h ON h.source_namespace=b.source_namespace "
        "AND h.native_case_hash=b.native_case_hash JOIN sync_material.document_version v "
        "ON v.version_id=h.version_id WHERE b.case_id=%s ORDER BY v.version_id",
        (case_id,),
    )
    versions = [r[0] for r in q.fetchall()]
    q.execute(
        "SELECT source_namespace,coverage_json FROM sync_material.coverage WHERE case_id=%s",
        (case_id,),
    )
    coverage = dict(q.fetchall())
    for source in ("cache", "clinical"):
        coverage.setdefault(
            source, {"state": "UNKNOWN", "scope": "UNCONFIRMED", "observed_at": None}
        )
    return policy, versions, coverage


def run_reconciliation(
    cdm: PostgresSettings,
    case_id: str,
    clinical_contract: ClinicalContract,
    *,
    fault: Callable[[str], None] = lambda _: None,
) -> dict[str, Any]:
    with closing(_transaction(cdm)) as c, c.cursor() as q:
        policy, versions, coverage = _inputs(q, case_id)
        require(
            _target_current(
                q,
                policy,
                {
                    "cache": resolve_interface("web.daily_course_record"),
                    "clinical": clinical_contract.spec,
                },
            ),
            "material_inputs_not_current",
        )
        q.execute(
            "SELECT d.result_json FROM sync_material.selection_head s "
            "JOIN sync_material.decision d ON d.decision_id=s.decision_id WHERE s.case_id=%s",
            (case_id,),
        )
        previous = q.fetchone()
        result = reconcile(policy, versions, coverage, prior=previous[0] if previous else None)
        decision_id = digest(result)
        q.execute(
            "INSERT INTO sync_material.decision VALUES(%s,%s,%s,%s,%s::jsonb) "
            "ON CONFLICT DO NOTHING",
            (
                decision_id,
                case_id,
                result["input_hash"],
                policy.policy_hash,
                canonical_json(result),
            ),
        )
        q.execute(
            "SELECT decision_id,result_json FROM sync_material.decision WHERE case_id=%s "
            "AND input_hash=%s",
            (case_id, result["input_hash"]),
        )
        stored = q.fetchone()
        require(
            stored is not None and stored == (decision_id, result),
            "material_decision_conflict",
        )
        q.execute(
            "INSERT INTO sync_material.selection_head VALUES(%s,%s) ON CONFLICT(case_id) "
            "DO UPDATE SET decision_id=excluded.decision_id",
            (case_id, decision_id),
        )
        q.execute("DELETE FROM sync_material.pending WHERE case_id=%s", (case_id,))
        fault("before_decision_commit")
        c.commit()
    # 若提交确认网络中断，同输入再次计算得到同decision_id，不能创建第二份材料。
    fault("after_decision_commit")
    return {"decision_id": decision_id, **result}


def pending_cases(cdm: PostgresSettings) -> list[str]:
    with closing(_transaction(cdm, readonly=True)) as c, c.cursor() as q:
        q.execute("SELECT case_id FROM sync_material.pending ORDER BY case_id")
        result = [r[0] for r in q.fetchall()]
        c.rollback()
        return result


def _target_current(q: Any, policy: CasePolicy, specs: dict[str, InterfaceSpec]) -> bool:
    """检测通知/轮询尚未跟上：实际目标/回执变化时不能复用旧选择。

    只查同CDM，业务无需连接ingest；不写待办，下一次显式poll会恢复。
    """
    _, versions, _ = _inputs(q, policy.case_id)
    for source, inst, patient, visit in policy.native_cases:
        spec = specs[source]
        columns = _publish(spec).target_columns
        q.execute(
            "SELECT "
            + ",".join(map(_ident, columns))
            + " FROM "
            + _ident(_publish(spec).schema)
            + "."
            + _ident(_publish(spec).table)
            + " WHERE institute_id=%s AND patient_id=%s AND visit_id=%s",
            (inst, patient, visit),
        )
        actual = sorted(
            digest(dict(zip(columns, [normalize(v) for v in row], strict=True)))
            for row in q.fetchall()
        )
        expected = sorted(
            digest(v["target_payload"])
            for v in versions
            if v["source_namespace"] == source and v["native_key"][:3] == [inst, patient, visit]
        )
        if actual != expected:
            return False
    for v in versions:
        r = v["publication"]
        q.execute(
            "SELECT r.generation,r.mapping_hash,r.activation FROM sync_delivery.receipt r "
            "JOIN sync_delivery.contract a ON a.interface_name=r.interface_name "
            "AND a.source_epoch=r.source_epoch AND a.mapping_hash=r.mapping_hash "
            "AND a.activation=r.activation "
            "WHERE r.source_epoch=%s AND r.interface_name=%s AND r.source_key_hash=%s",
            (r["source_epoch"], r["interface"], r["source_key_hash"]),
        )
        if q.fetchone() != (r["generation"], r["mapping_hash"], r["activation"]):
            return False
    return True


def _independent_prior_items(
    q: Any,
    policy: CasePolicy,
    versions: list[dict[str, Any]],
    prior: dict[str, Any],
    specs: dict[str, InterfaceSpec],
) -> list[dict[str, Any]]:
    """待重判不意味着全部可靠事实失效；只保留版本和关系均未受影响的旧选择。"""
    items: list[dict[str, Any]] = json.loads(canonical_json(prior["items"]))
    if prior.get("contract") != CONTRACT or prior["policy_hash"] != policy.policy_hash:
        for item in items:
            item.update(state="PENDING_RECONCILIATION", rule_usable=False)
        return items
    current = {v["record_identity"]: v for v in versions}
    prior_by_id = {v["record_identity"]: v for v in items}
    changed_docs = set()
    changed_versions = set()
    for record in set(current) | set(prior_by_id):
        a, b = current.get(record), prior_by_id.get(record)
        if a is None or b is None or a["version_id"] != b["version_id"]:
            changed = a if a is not None else b
            assert changed is not None
            changed_docs.add(changed["native_key"][-1])
            if b:
                changed_versions.add(b["version_id"])
    for source, inst, patient, visit in policy.native_cases:
        spec = specs[source]
        columns = _publish(spec).target_columns
        q.execute(
            "SELECT "
            + ",".join(map(_ident, columns))
            + " FROM "
            + _ident(_publish(spec).schema)
            + "."
            + _ident(_publish(spec).table)
            + " WHERE institute_id=%s AND patient_id=%s AND visit_id=%s",
            (inst, patient, visit),
        )
        rows = [dict(zip(columns, row, strict=True)) for row in q.fetchall()]
        actual = {
            row["document_id"]: digest({k: normalize(v) for k, v in row.items()}) for row in rows
        }
        expected = {
            v["native_key"][-1]: digest(v["target_payload"])
            for v in versions
            if v["source_namespace"] == source and v["native_key"][:3] == [inst, patient, visit]
        }
        changed_docs.update(
            doc for doc in set(actual) | set(expected) if actual.get(doc) != expected.get(doc)
        )
        old_payloads = {
            i["native_key"][-1]: digest(i["target_payload"])
            for i in items
            if i["source_namespace"] == source and i["native_key"][:3] == [inst, patient, visit]
        }
        for payload in rows:
            if actual[payload["document_id"]] == old_payloads.get(payload["document_id"]):
                continue
            recorded = payload.get("record_datetime" if source == "cache" else "record_time")
            candidate = {
                "body": payload.get("record_content"),
                "record_time": recorded.isoformat() if isinstance(recorded, datetime) else recorded,
            }
            for item in items:
                if item["source_namespace"] != source and body_relation_hint(item, candidate):
                    changed_versions.add(item["version_id"])
    for item in items:
        r = item["publication"]
        q.execute(
            "SELECT r.generation,r.mapping_hash,r.activation FROM sync_delivery.receipt r "
            "JOIN sync_delivery.contract a ON a.interface_name=r.interface_name "
            "AND a.source_epoch=r.source_epoch AND a.mapping_hash=r.mapping_hash "
            "AND a.activation=r.activation "
            "WHERE r.source_epoch=%s AND r.interface_name=%s AND r.source_key_hash=%s",
            (r["source_epoch"], r["interface"], r["source_key_hash"]),
        )
        if q.fetchone() != (r["generation"], r["mapping_hash"], r["activation"]):
            changed_docs.add(item["native_key"][-1])
            changed_versions.add(item["version_id"])
    for item in items:
        if (
            item["native_key"][-1] in changed_docs
            or set(item["related_versions"]) & changed_versions
        ):
            changed_versions.add(item["version_id"])
    for cache_key, clinical_key, _ in policy.links:
        a, b = json.loads(cache_key)[-1], json.loads(clinical_key)[-1]
        if a in changed_docs or b in changed_docs:
            changed_docs.update((a, b))
    for item in items:
        if (
            item["native_key"][-1] in changed_docs
            or item["version_id"] in changed_versions
            or set(item["related_versions"]) & changed_versions
        ):
            item.update(state="PENDING_RECONCILIATION", rule_usable=False)
    guard_publication(items, _inputs(q, policy.case_id)[2])
    return items


def read_manifest_in_transaction(
    cdm: PostgresSettings, connection: Any, case_id: str, clinical_contract: ClinicalContract
) -> dict[str, Any]:
    """复用业务已打开的同一CDM只读RR事务；不提交/回滚/关闭调用者连接。"""
    independent_database(cdm, "cdm")
    with connection.cursor() as q:
        q.execute(
            "SELECT current_database(),current_setting('transaction_read_only'),"
            "current_setting('transaction_isolation')"
        )
        require(
            q.fetchone() == (cdm.database, "on", "repeatable read"),
            "material_capture_transaction_required",
        )
        return _read_manifest(q, case_id, clinical_contract)


def read_manifest(
    cdm: PostgresSettings, case_id: str, clinical_contract: ClinicalContract
) -> dict[str, Any]:
    """独立只读导出；业务联合捕获改用read_manifest_in_transaction。"""
    with closing(_transaction(cdm, readonly=True)) as c:
        result = read_manifest_in_transaction(cdm, c, case_id, clinical_contract)
        c.rollback()
        return result


def _read_manifest(q: Any, case_id: str, clinical_contract: ClinicalContract) -> dict[str, Any]:
    policy, versions, coverage = _inputs(q, case_id)
    q.execute(
        "SELECT d.decision_id,d.result_json FROM sync_material.selection_head s "
        "JOIN sync_material.decision d ON d.decision_id=s.decision_id WHERE s.case_id=%s",
        (case_id,),
    )
    row = q.fetchone()
    fresh = (
        row is not None
        and row[1].get("contract") == CONTRACT
        and row[1].get("confirmation_basis") == confirmation_basis(row[1]["items"])
        and row[1]["input_hash"]
        == input_hash(policy, versions, coverage, row[1]["confirmation_basis"])
        and _target_current(
            q,
            policy,
            {
                "cache": resolve_interface("web.daily_course_record"),
                "clinical": clinical_contract.spec,
            },
        )
    )
    if fresh:
        result = {"decision_id": row[0], **row[1], "fresh": True}
    else:
        # 旧材料和旧选择可追溯，但不能把旧判定用于新任务确定事实。
        items = (
            _independent_prior_items(
                q,
                policy,
                versions,
                row[1],
                {
                    "cache": resolve_interface("web.daily_course_record"),
                    "clinical": clinical_contract.spec,
                },
            )
            if row
            else []
        )
        result = {
            "fresh": False,
            "state": "PENDING_RECONCILIATION",
            "case_id": case_id,
            "policy_hash": policy.policy_hash,
            "coverage": coverage,
            "prior_decision": {"decision_id": row[0], **row[1]} if row else None,
            "items": items,
            "selection": [i["version_id"] for i in items if i["selected"]],
            "rule_materials": [
                i["version_id"] for i in items if i["selected"] and i["rule_usable"]
            ],
            "can_judge_clinical_absence": False,
        }
    frozen: dict[str, Any] = json.loads(canonical_json(result))
    return frozen

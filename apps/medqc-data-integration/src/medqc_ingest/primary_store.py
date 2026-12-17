"""复用抽取与版本发布，持久保存新选择合同；不挂生产路由或定时器。"""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from medqc_ingest.clinical_candidate_migration import apply_candidate_schema
from medqc_ingest.clinical_daily import (
    KEYS,
    ClinicalScope,
    extract_clinical,
    require,
    validate_record_status,
)
from medqc_ingest.clinical_primary import (
    CONTRACT,
    KINDS,
    TARGETS,
    PrimaryContract,
    PrimaryPolicy,
    make_material,
    select_materials,
)
from medqc_ingest.control.accepted import PROFILE, AcceptedManualCatalog
from medqc_ingest.daily_materials import digest
from medqc_ingest.daily_reconcile import _sync_publication_health, _transaction
from medqc_ingest.domain import (
    FieldMapping,
    InterfaceSpec,
    PublishSpec,
    canonical_json,
    normalize,
    project_record,
)
from medqc_ingest.repositories.postgres import _ident

SURGERY_REFERENCE_SHA = "10ced4c76f284def467e50cf4acb5d4d9d3b8e3422553c0d35b380dd90def145"


def cache_spec(kind: str) -> InterfaceSpec:
    require(kind in KINDS, "primary_document_scope")
    if kind != "surgery_record":
        return AcceptedManualCatalog().resolve_spec(PROFILE, "web." + kind)
    # 仅用于核实既有发布/合成适配器，不注册或调用手术源接口。
    root = Path(__file__).resolve().parents[2]
    path = root / "contracts/clinical-primary-cache-surgery-reference.json"
    if not path.is_file():
        path = (
            Path(__file__).parent
            / "control/contracts/clinical-primary-cache-surgery-reference.json"
        )
    content = path.read_bytes()
    require(
        hashlib.sha256(content).hexdigest() == SURGERY_REFERENCE_SHA,
        "primary_cache_surgery_reference_hash",
    )
    data = json.loads(content)
    mappings = tuple(FieldMapping(**m) for m in data["field_mappings"])
    return InterfaceSpec(
        "web.surgery_record",
        "web.surgery_record",
        1,
        KEYS,
        "cdm.surgery_record",
        tuple(data["source_columns"]),
        "reference-only:" + SURGERY_REFERENCE_SHA,
        PublishSpec("cdm", "surgery_record", KEYS, tuple(m.target for m in mappings), mappings),
    )


def apply_schema(settings: Any, role: str, root: Path) -> dict[str, Any]:
    """追加候选迁移；旧v1脚本/校验不变，不执行应用Alembic或临床数据回退。"""
    require(role in {"ingest", "cdm"}, "primary_schema_role")
    apply_candidate_schema(settings, role, root)
    path = root / "candidate_setup" / ("clinical-primary-" + role + ".sql")
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = json.loads(
        (root / "contracts/clinical-primary-migrations-v1.json").read_text("utf-8")
    )
    require(manifest[path.name] == checksum, "primary_schema_file_hash")
    marker = (
        "sync_ops.clinical_candidate_schema" if role == "ingest" else "sync_material.schema_version"
    )
    expected = _schema_columns() if role == "cdm" else {}
    # ingest写入仅由既有候选迁移/本次固定脚本处理；不使用通用业务库连接。
    from medqc_ingest.domain import ErrorKind
    from medqc_ingest.repositories.postgres import _connect

    with (
        closing(_connect(settings, ErrorKind.CONFIGURATION, "primary_schema")) as conn,
        conn.cursor() as q,
    ):
        q.execute("SELECT script_hash FROM " + marker + " WHERE package_id=%s", (CONTRACT,))
        previous = q.fetchone()
        if previous:
            require(previous == (checksum,), "primary_schema_existing_hash")
        else:
            for table in expected:
                q.execute("SELECT to_regclass(%s)", (table,))
                require(q.fetchone()[0] is None, "primary_schema_untracked_object")
            q.execute(path.read_text("utf-8"))
            q.execute("INSERT INTO " + marker + " VALUES(%s,%s)", (CONTRACT, checksum))
        for table, columns in expected.items():
            schema, name = table.split(".")
            q.execute(
                (
                    "SELECT column_name,data_type FROM information_schema.columns WHERE "
                    "table_schema=%s AND table_name=%s ORDER BY ordinal_position"
                ),
                (schema, name),
            )
            actual = q.fetchall()
            require([n for n, _ in actual] == list(columns), "primary_schema_columns")
            require(
                all(
                    t
                    == (
                        "jsonb"
                        if n in {"policy_json", "result_json", "coverage_json"}
                        else "uuid"
                        if n == "execution_id"
                        else "bigint"
                        if n == "registered_order"
                        else "text"
                    )
                    for n, t in actual
                ),
                "primary_schema_types",
            )
            q.execute(
                (
                    "SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON "
                    "n.oid=c.relnamespace WHERE n.nspname=%s AND c.relname=%s"
                ),
                (schema, name),
            )
            require(q.fetchone() == ("r",), "primary_schema_relation_kind")
        if role == "ingest":
            q.execute(
                (
                    "SELECT interface_name,publish_target,is_enabled FROM "
                    "sync_ops.source_interface WHERE interface_name=ANY(%s) ORDER BY "
                    "interface_name"
                ),
                (["clinical.public." + k for k in KINDS],),
            )
            require(
                q.fetchall()
                == sorted(
                    ("clinical.public." + k, "sync_material." + TARGETS[k], False) for k in KINDS
                ),
                "primary_registration_not_disabled",
            )
        conn.commit()
    return {"status": "ALREADY_APPLIED_VERIFIED" if previous else "APPLIED", "role": role}


def _schema_columns() -> dict[str, tuple[str, ...]]:
    from medqc_ingest.clinical_daily import COLUMNS
    from medqc_ingest.clinical_primary import SURGERY_FIELDS

    tables = {
        "sync_material." + TARGETS[k]: (
            (*COLUMNS[:-1], *SURGERY_FIELDS, "source_payload") if k == "surgery_record" else COLUMNS
        )
        for k in KINDS[1:]
    }
    tables.update(
        {
            "sync_material.primary_policy_version": ("policy_hash", "case_id", "policy_json"),
            "sync_material.primary_policy": ("case_id", "policy_hash"),
            "sync_material.primary_binding": ("case_id", "source_namespace", "native_case_hash"),
            "sync_material.primary_manifest": ("selection_id", "case_id", "result_json"),
            "sync_material.primary_head": ("case_id", "selection_id"),
            "sync_material.primary_coverage": ("case_id", "source_namespace", "coverage_json"),
            "sync_material.primary_attempt": (
                "execution_id",
                "interface_name",
                "scope_hash",
                "registered_order",
            ),
        }
    )
    return tables


def set_policy(cdm: Any, policy: PrimaryPolicy) -> None:
    policy.validate()
    with closing(_transaction(cdm)) as conn, conn.cursor() as q:
        _write_policy(q, policy)
        conn.commit()


def _write_policy(q: Any, policy: PrimaryPolicy) -> None:
    q.execute(
        (
            "INSERT INTO sync_material.primary_policy_version "
            "VALUES(%s,%s,%s::jsonb) ON CONFLICT DO NOTHING"
        ),
        (policy.policy_hash, policy.case_id, canonical_json(asdict(policy))),
    )
    q.execute(
        ("SELECT policy_json FROM sync_material.primary_policy_version WHERE policy_hash=%s"),
        (policy.policy_hash,),
    )
    require(
        q.fetchone()[0] == json.loads(canonical_json(asdict(policy))),
        "primary_policy_immutable",
    )
    q.execute(
        (
            "INSERT INTO sync_material.primary_policy VALUES(%s,%s) ON "
            "CONFLICT(case_id) DO UPDATE SET policy_hash=excluded.policy_hash"
        ),
        (policy.case_id, policy.policy_hash),
    )
    q.execute("DELETE FROM sync_material.primary_binding WHERE case_id=%s", (policy.case_id,))
    for source, *key in policy.native_cases:
        q.execute(
            "INSERT INTO sync_material.primary_binding VALUES(%s,%s,%s)",
            (policy.case_id, source, digest(key)),
        )


def _registered(q: Any, policy: PrimaryPolicy) -> None:
    q.execute(
        "SELECT policy_hash FROM sync_material.primary_policy WHERE case_id=%s", (policy.case_id,)
    )
    require(q.fetchone() == (policy.policy_hash,), "primary_policy_not_current")


def publish_frozen_bootstrap(
    ingest: Any,
    cdm: Any,
    contract: PrimaryContract,
    units: list[tuple[int, ClinicalScope]],
    operation_id: str,
    *,
    expected_rows: int,
) -> Any:
    """锁内证明接口完整集合等于批准冻结集合，再复用原全接口投递，不查源。"""
    from medqc_ingest.clinical_daily import _ClinicalTarget, independent_database
    from medqc_ingest.delivery import VersionedPublishService
    from medqc_ingest.repositories.postgres import PostgresIngestRepository

    independent_database(ingest, "ingest")
    independent_database(cdm, "cdm")
    require(
        1 <= len(units) <= 2
        and len({b for b, _ in units}) == len(units)
        and type(expected_rows) is int
        and 1 <= expected_rows <= 20000,
        "primary_frozen_bootstrap_budget",
    )
    for _, scope in units:
        scope.validate(contract)
    cases = {case for _, scope in units for case in scope.native_cases}
    require(1 <= len(cases) <= 2, "primary_frozen_bootstrap_case_budget")
    audit = PostgresIngestRepository(ingest)
    audit.connect_control()
    locked = False
    try:
        locked = audit.acquire_lock("extract:" + contract.spec.name)
        require(locked, "primary_frozen_bootstrap_lock")
        with closing(_transaction(ingest, readonly=True)) as conn, conn.cursor() as q:
            approved: dict[str, tuple[int, str]] = {}
            for batch_id, scope in units:
                q.execute(
                    "SELECT x.scope_hash,x.fully_read,b.status,b.rows_fetched "
                    "FROM sync_ops.clinical_capture x JOIN sync_ops.sync_batch b USING(batch_id) "
                    "WHERE b.interface_name=%s AND b.batch_id=%s",
                    (contract.spec.name, batch_id),
                )
                capture = q.fetchone()
                require(
                    capture is not None and capture[:3] == (scope.digest, True, "succeeded"),
                    "primary_frozen_bootstrap_capture",
                )
                q.execute(
                    "SELECT m.source_key_hash,m.generation,r.row_hash,r.payload "
                    "FROM sync_delivery.membership m JOIN sync_delivery.revision r ON "
                    "r.interface_name=m.interface_name AND r.source_key_hash=m.source_key_hash "
                    "AND r.generation=m.generation WHERE m.batch_id=%s AND m.interface_name=%s "
                    "ORDER BY m.source_key_hash LIMIT 20001",
                    (batch_id, contract.spec.name),
                )
                rows = q.fetchall()
                require(
                    len(rows) == capture[3] <= scope.row_cap, "primary_frozen_bootstrap_membership"
                )
                for key, generation, row_hash, payload in rows:
                    require(
                        digest(payload) == row_hash
                        and digest({k: payload[k] for k in contract.spec.key_fields}) == key
                        and tuple(payload[k] for k in KEYS[:3]) in scope.native_cases,
                        "primary_frozen_bootstrap_raw_evidence",
                    )
                    validate_record_status(payload, contract)
                    require(key not in approved, "primary_frozen_bootstrap_duplicate_key")
                    approved[key] = (generation, row_hash)
            require(len(approved) == expected_rows, "primary_frozen_bootstrap_count")
            # 不只检查待办：所有当前raw/版本必须与冻结member逐键、逐版本、逐哈希相等。
            q.execute(
                "SELECT p.source_key_hash,v.generation,p.row_hash,p.payload,r.row_hash,r.payload "
                "FROM cache_raw.source_record p LEFT JOIN sync_delivery.current_revision v ON "
                "v.interface_name=p.interface_name AND v.source_key_hash=p.source_key_hash "
                "LEFT JOIN sync_delivery.revision r ON r.interface_name=v.interface_name "
                "AND r.source_key_hash=v.source_key_hash AND r.generation=v.generation "
                "WHERE p.interface_name=%s ORDER BY p.source_key_hash LIMIT 20001",
                (contract.spec.name,),
            )
            current = q.fetchall()
            require(len(current) == len(approved), "primary_frozen_bootstrap_inventory")
            for key, generation, row_hash, payload, version_hash, version_payload in current:
                require(
                    approved.get(key) == (generation, row_hash)
                    and version_hash == row_hash
                    and payload == version_payload
                    and digest(payload) == row_hash,
                    "primary_frozen_bootstrap_version",
                )
            q.execute(
                "SELECT source_key_hash,generation FROM sync_delivery.current_revision "
                "WHERE interface_name=%s LIMIT 20001",
                (contract.spec.name,),
            )
            require(
                dict(q.fetchall()) == {k: v[0] for k, v in approved.items()},
                "primary_frozen_bootstrap_current_set",
            )
            with closing(_transaction(cdm, readonly=True)) as target, target.cursor() as tq:
                tq.execute(
                    "SELECT mapping_hash,activation FROM sync_delivery.contract "
                    "WHERE interface_name=%s",
                    (contract.spec.name,),
                )
                active = tq.fetchone()
                require(active is not None, "primary_frozen_bootstrap_contract_missing")
            q.execute(
                "SELECT source_key_hash,desired FROM sync_delivery.pending "
                "WHERE interface_name=%s AND mapping_hash=%s AND desired>acknowledged "
                "LIMIT 20001",
                (contract.spec.name, digest(list(active))),
            )
            pending = q.fetchall()
            require(
                len(pending) <= len(approved)
                and all(
                    key in approved and approved[key][0] == generation
                    for key, generation in pending
                ),
                "primary_frozen_bootstrap_pending_scope",
            )
        # source_date=None是原发布器合法bootstrap路径；不直接清标志，不改合同/激活。
        result = VersionedPublishService(
            audit,
            _ClinicalTarget(cdm, contract),
            revision=contract.spec.evidence_version,
        ).run(contract.spec, operation_id=operation_id)
        for _, scope in units:
            refresh_publication(ingest, cdm, contract, scope)
        return result
    finally:
        if locked:
            audit.release_lock("extract:" + contract.spec.name)
        audit.close()


def _health_policy(policy: PrimaryPolicy, kind: str) -> Any:
    return SimpleNamespace(
        native_cases=policy.native_cases,
        case_id=policy.health_case_id(kind),
        policy_hash=policy.policy_hash,
    )


def _invalidate(
    cdm: Any, contract: PrimaryContract, scope: ClinicalScope, execution_id: str
) -> bool:
    with closing(_transaction(cdm)) as conn, conn.cursor() as q:
        # 首次登记序号独立于重试时间；旧execution不能取代较新的失效状态。
        q.execute(
            "INSERT INTO sync_material.primary_attempt(execution_id,interface_name,scope_hash) "
            "VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
            (execution_id, contract.spec.name, scope.digest),
        )
        q.execute(
            "SELECT interface_name,scope_hash,registered_order FROM "
            "sync_material.primary_attempt WHERE execution_id=%s",
            (execution_id,),
        )
        identity = q.fetchone()
        require(
            identity[:2] == (contract.spec.name, scope.digest), "primary_attempt_scope_conflict"
        )
        order = identity[2]
        superseded = False
        q.execute(
            (
                "SELECT DISTINCT v.policy_json::text FROM "
                "sync_material.primary_binding b JOIN sync_material.primary_policy p "
                "USING(case_id) JOIN sync_material.primary_policy_version v "
                "USING(policy_hash) WHERE b.source_namespace='clinical' AND "
                "b.native_case_hash=ANY(%s)"
            ),
            ([digest(k) for k in scope.native_cases],),
        )
        for row in q.fetchall():
            p = PrimaryPolicy.from_dict(json.loads(row[0]))
            q.execute(
                "SELECT a.registered_order,c.coverage_json FROM sync_material.primary_coverage c "
                "LEFT JOIN sync_material.primary_attempt a ON a.execution_id="
                "(c.coverage_json->>'primary_attempt')::uuid "
                "WHERE c.case_id=%s AND c.source_namespace='clinical'",
                (p.health_case_id(contract.table),),
            )
            current = q.fetchone()
            if current and current[0] is not None and current[0] > order:
                superseded = True
                continue
            value = {
                "state": "PARTIAL",
                "scope": "APPROVED_CASE_CAPTURE",
                "primary_attempt": execution_id,
                "publication_health": {
                    "state": "BLOCKED",
                    "requires_reconfirmation": True,
                    "reasons": ["clinical_attempt_not_published"],
                    "token": digest([scope.digest, execution_id, "PENDING"]),
                },
            }
            if getattr(contract, "lifecycle_mode", None) == "record-hold-v1":
                # 先持久化范围门禁，覆盖ingest提交后但逐记录证据未同步的故障窗口。
                previous = current[1].get("record_lifecycle", {}) if current else {}
                value["record_lifecycle"] = {
                    **previous,
                    "mode": "record-hold-v1",
                    "capture_state": "PENDING",
                    "pending_attempt": execution_id,
                }
            q.execute(
                (
                    "INSERT INTO sync_material.primary_coverage "
                    "VALUES(%s,'clinical',%s::jsonb) ON "
                    "CONFLICT(case_id,source_namespace) DO UPDATE SET "
                    "coverage_json=excluded.coverage_json"
                ),
                (p.health_case_id(contract.table), canonical_json(value)),
            )
        conn.commit()
        return not superseded


def extract(
    source: Any,
    ingest: Any,
    cdm: Any,
    contract: PrimaryContract,
    scope: ClinicalScope,
    **kwargs: Any,
) -> Any:
    scope.validate(contract)
    execution_id = str(UUID(kwargs["execution_id"])) if kwargs.get("execution_id") else str(uuid4())
    kwargs["execution_id"] = execution_id
    current = _invalidate(cdm, contract, scope, execution_id)
    if not current:
        with closing(_transaction(ingest, readonly=True)) as conn, conn.cursor() as q:
            q.execute(
                "SELECT b.status,e.scope_hash FROM sync_ops.clinical_execution e "
                "JOIN sync_ops.sync_batch b ON b.batch_id=e.active_batch_id "
                "WHERE e.execution_id=%s",
                (execution_id,),
            )
            require(q.fetchone() == ("succeeded", scope.digest), "primary_execution_superseded")
    result = extract_clinical(source, ingest, contract, scope, **kwargs)
    if getattr(contract, "lifecycle_mode", None) == "record-hold-v1":
        # 捕获已提交即传递逐记录HOLD；不能等发布/poll后才让新任务知道旧版已待核。
        refresh_publication(ingest, cdm, contract, scope)
    return result


def _record_lifecycle_evidence(
    iq: Any, policy: PrimaryPolicy, contract: PrimaryContract, batch_id: int
) -> dict[str, Any]:
    from medqc_ingest.record_lifecycle import MODE, RecordLifecycleContract

    require(isinstance(contract, RecordLifecycleContract), "primary_record_lifecycle_contract")
    cases = [tuple(case[1:]) for case in policy.native_cases if case[0] == "clinical"]
    status_rules = {(s, v): action for s, v, action in policy.status_rules}
    held, proof, observed_ids, held_evidence = [], [], [], {}
    usable_evidence, isolation_evidence, missing_ids = {}, {}, []
    for case in cases:
        iq.execute(
            "SELECT r.payload,r.row_hash,m.generation,m.source_key_hash "
            "FROM sync_delivery.membership m JOIN sync_delivery.revision r "
            "ON r.interface_name=m.interface_name AND r.source_key_hash=m.source_key_hash "
            "AND r.generation=m.generation WHERE m.batch_id=%s AND m.interface_name=%s "
            "AND r.payload->>'institute_id'=%s AND r.payload->>'patient_id'=%s "
            "AND r.payload->>'visit_id'=%s ORDER BY m.source_key_hash LIMIT 20001",
            (batch_id, contract.spec.name, *case),
        )
        rows = iq.fetchall()
        require(len(rows) <= 20000, "primary_record_lifecycle_budget")
        observed_count = len(rows)
        # 捕获提交后通知可能中断；不能只看最新membership而遗失已提交的HOLD。
        iq.execute(
            "SELECT p.payload,p.row_hash,v.generation,p.source_key_hash "
            "FROM cache_raw.source_record p JOIN sync_delivery.current_revision v "
            "ON v.interface_name=p.interface_name AND v.source_key_hash=p.source_key_hash "
            "JOIN sync_delivery.revision r ON r.interface_name=v.interface_name "
            "AND r.source_key_hash=v.source_key_hash AND r.generation=v.generation "
            "AND r.row_hash=p.row_hash AND r.payload=p.payload "
            "WHERE p.interface_name=%s AND p.payload->>'institute_id'=%s "
            "AND p.payload->>'patient_id'=%s AND p.payload->>'visit_id'=%s "
            "AND NOT EXISTS (SELECT 1 FROM sync_delivery.membership m "
            "WHERE m.batch_id=%s AND m.interface_name=p.interface_name "
            "AND m.source_key_hash=p.source_key_hash) AND EXISTS "
            "(SELECT 1 FROM sync_delivery.membership m JOIN sync_ops.sync_batch b "
            "USING(batch_id) WHERE m.interface_name=v.interface_name "
            "AND m.source_key_hash=v.source_key_hash AND m.generation=v.generation "
            "AND b.status='succeeded') ORDER BY p.source_key_hash LIMIT 20001",
            (contract.spec.name, *case, batch_id),
        )
        missing = iq.fetchall()
        require(len(rows) + len(missing) <= 20000, "primary_record_lifecycle_budget")
        for index, (raw, row_hash, generation, key_hash) in enumerate([*rows, *missing]):
            require(
                digest(raw) == row_hash
                and digest({k: raw[k] for k in contract.spec.key_fields}) == key_hash,
                "primary_record_lifecycle_hash",
            )
            validate_record_status(raw, contract)
            admission = contract.lifecycle_admission(json.loads(raw["source_payload"]))
            document_id = raw["document_id"]
            require(
                isinstance(document_id, str) and bool(document_id.strip()),
                "primary_record_lifecycle_key",
            )
            action = admission["action"]
            if (
                status_rules.get(("clinical", raw["source_status"])) != "USABLE"
                or not policy.lifecycle_null_approved
            ):
                action = "HOLD"
            if action == "HOLD":
                held.append(document_id)
                held_evidence[document_id] = digest([key_hash, generation, row_hash, action])
            else:
                usable_evidence[document_id] = digest([key_hash, generation, row_hash, action])
            isolation_evidence[document_id] = digest([key_hash, generation, row_hash, "HOLD"])
            if index < observed_count:
                observed_ids.append(document_id)
            else:
                missing_ids.append(document_id)
            proof.append([key_hash, generation, row_hash, action])
    return {
        "mode": MODE,
        "capture_state": "COMPLETE",
        "batch_id": batch_id,
        "held_document_ids": sorted(set(held)),
        "observed_document_ids": sorted(set(observed_ids)),
        "held_document_evidence": held_evidence,
        "usable_document_evidence": usable_evidence,
        "isolation_document_evidence": isolation_evidence,
        "reconstructed_missing_document_ids": sorted(set(missing_ids)),
        "observed": len(proof),
        "held": len(held),
        "usable": len(proof) - len(held),
        "evidence_hash": digest(proof),
    }


def _preserve_raw_holds(iq: Any, tq: Any, policy: PrimaryPolicy, contract: PrimaryContract) -> None:
    """映射或attempt变更不能隐藏已提交HOLD；只补屏障，不以raw解除旧屏障。"""
    if getattr(contract, "lifecycle_mode", None) != "record-hold-v1":
        return
    state = _record_lifecycle_evidence(iq, policy, contract, 0)
    if not state["held_document_ids"]:
        return
    tq.execute(
        "SELECT coverage_json FROM sync_material.primary_coverage "
        "WHERE case_id=%s AND source_namespace='clinical'",
        (policy.health_case_id(contract.table),),
    )
    row = tq.fetchone()
    coverage = row[0] if row else {}
    old = coverage.get("record_lifecycle", {})
    merged = {
        **old,
        "mode": "record-hold-v1",
        "capture_state": old.get("capture_state", "EVIDENCE_ONLY"),
        "held_document_ids": sorted(
            set(old.get("held_document_ids", [])) | set(state["held_document_ids"])
        ),
        "held_document_evidence": {
            **old.get("held_document_evidence", {}),
            **state["held_document_evidence"],
        },
    }
    if merged == old:
        return
    coverage = {**coverage, "record_lifecycle": merged}
    tq.execute(
        "INSERT INTO sync_material.primary_coverage VALUES(%s,'clinical',%s::jsonb) "
        "ON CONFLICT(case_id,source_namespace) DO UPDATE "
        "SET coverage_json=excluded.coverage_json",
        (policy.health_case_id(contract.table), canonical_json(coverage)),
    )


def _sync_health(
    iq: Any,
    tq: Any,
    policy: PrimaryPolicy,
    contract: PrimaryContract,
    *,
    published_materials: list[dict[str, Any]] | None = None,
) -> None:
    """保留尚未完成尝试；旧成功采集不能消除新尝试的未确认状态。"""
    row_mode = getattr(contract, "lifecycle_mode", None) == "record-hold-v1"
    held_evidence = None
    if row_mode:
        _preserve_raw_holds(iq, tq, policy, contract)
        tq.execute(
            "SELECT coverage_json FROM sync_material.primary_coverage "
            "WHERE case_id=%s AND source_namespace='clinical'",
            (policy.health_case_id(contract.table),),
        )
        previous = tq.fetchone()
        if previous:
            held_evidence = (
                previous[0].get("record_lifecycle", {}).get("held_document_evidence", {})
            )
    _sync_publication_health(
        iq,
        tq,
        _health_policy(policy, contract.table),
        contract,
        coverage_table="sync_material.primary_coverage",
        held_document_evidence=held_evidence,
    )
    tq.execute(
        (
            "SELECT coverage_json FROM sync_material.primary_coverage WHERE "
            "case_id=%s AND source_namespace='clinical'"
        ),
        (policy.health_case_id(contract.table),),
    )
    row = tq.fetchone()
    if not row:
        return
    coverage = row[0]
    attempt = coverage.get("primary_attempt")
    if not attempt:
        return
    iq.execute(
        (
            "SELECT "
            "b.status,b.interface_name,x.fully_read,x.scope_json->>'contract_hash',"
            "x.scope_json->'native_cases',e.active_batch_id,x.scope_json ? 'manifest_hash'"
            " FROM sync_ops.clinical_execution e LEFT JOIN sync_ops.sync_batch b "
            "ON b.batch_id=e.active_batch_id LEFT JOIN sync_ops.clinical_capture "
            "x ON x.batch_id=b.batch_id WHERE e.execution_id=%s"
        ),
        (attempt,),
    )
    active = iq.fetchone()
    cases = [list(case[1:]) for case in policy.native_cases if case[0] == "clinical"]
    record_state = None
    reason = None
    if (
        active is None
        or active[:4] != ("succeeded", contract.spec.name, True, contract.digest)
        or not all(case in (active[4] or []) for case in cases)
    ):
        reason = "clinical_attempt_not_completed"
    else:
        if row_mode:
            record_state = _record_lifecycle_evidence(iq, policy, contract, active[5])
        for case in cases:
            # 成功零行只证明本次观察为空；旧raw中未再返回的文书不能借此恢复有效。
            iq.execute(
                "SELECT r.payload->>'document_id' FROM cache_raw.source_record r "
                "WHERE r.interface_name=%s AND r.payload->>'institute_id'=%s "
                "AND r.payload->>'patient_id'=%s AND r.payload->>'visit_id'=%s AND NOT EXISTS "
                "(SELECT 1 FROM sync_delivery.membership m WHERE m.batch_id=%s "
                "AND m.interface_name=r.interface_name AND m.source_key_hash=r.source_key_hash) "
                "LIMIT 20001",
                (contract.spec.name, *case, active[5]),
            )
            missing = iq.fetchall()
            require(len(missing) <= 20000, "primary_record_lifecycle_budget")
            if missing and not (
                row_mode and all(r[0] in record_state["held_document_ids"] for r in missing)
            ):
                reason = "clinical_previous_record_not_in_latest_capture"
                break

    if active and active[6]:
        reason = "clinical_member_only_capture"
    if reason:
        coverage.update(
            state="PARTIAL",
            publication_health={
                "state": "BLOCKED",
                "requires_reconfirmation": True,
                "reasons": [reason],
                "token": digest([attempt, active, reason]),
            },
        )
        tq.execute(
            (
                "UPDATE sync_material.primary_coverage SET coverage_json=%s::jsonb "
                "WHERE case_id=%s AND source_namespace='clinical'"
            ),
            (canonical_json(coverage), policy.health_case_id(contract.table)),
        )
    if (
        getattr(contract, "lifecycle_mode", None) == "record-hold-v1"
        and active is not None
        and active[:4] == ("succeeded", contract.spec.name, True, contract.digest)
        and all(case in (active[4] or []) for case in cases)
    ):
        prior = coverage.get("record_lifecycle", {})
        assert record_state is not None
        # 仅poll传入经过receipt/target/版本完整校验的实际材料。观察到USABLE不等于恢复。
        confirmed = set()
        for material in published_materials or []:
            if (
                material["source_namespace"] != "clinical"
                or material["document_type"] != contract.table
            ):
                continue
            ref = material["publication"]
            doc = material["native_key"][3]
            if (
                doc in record_state["observed_document_ids"]
                and material.get("lifecycle_admission", {}).get("action") == "USABLE"
                and record_state["usable_document_evidence"].get(doc)
                == digest([ref["source_key_hash"], ref["generation"], ref["row_hash"], "USABLE"])
                # 完整准入复用正式选择器；生命周期USABLE不代表正文/类型等均可用。
                and select_materials(policy, [material], {contract.table: {"state": "READY"}})[
                    "items"
                ][0]["selected_version"]
                == material["version_id"]
            ):
                confirmed.add(doc)
        retained = set(prior.get("held_document_ids", []))
        if prior.get("capture_state") == "PENDING":
            # 通知中断时held列表可能尚为空；变化版本须完成实际选择，不能仅靠恢复捕获。
            retained.update(
                doc
                for doc, evidence in record_state["usable_document_evidence"].items()
                if prior.get("usable_document_evidence", {}).get(doc) != evidence
            )
        retained -= confirmed
        record_state["held_document_ids"] = sorted(
            set(record_state["held_document_ids"]) | retained
        )
        record_state["retained_missing_holds"] = len(
            retained - set(record_state["observed_document_ids"])
        )
        record_state["recovery_pending_document_ids"] = sorted(
            retained & set(record_state["usable_document_evidence"])
        )
        for doc in retained:
            record_state["held_document_evidence"][doc] = record_state[
                "isolation_document_evidence"
            ].get(doc, prior.get("held_document_evidence", {}).get(doc))
        if reason:
            # 未消解的遗漏/提交证据不能被成功空batch覆盖为COMPLETE。
            record_state["capture_state"] = "PENDING"
        record_state["evidence_hash"] = digest(
            [
                record_state["evidence_hash"],
                record_state["held_document_evidence"],
            ]
        )
        coverage["record_lifecycle"] = record_state
        tq.execute(
            "UPDATE sync_material.primary_coverage SET coverage_json=%s::jsonb "
            "WHERE case_id=%s AND source_namespace='clinical'",
            (canonical_json(coverage), policy.health_case_id(contract.table)),
        )
        if reason is None:
            # 新补齐的精确HOLD证据可隔离未投递条目；正常兄弟无需等待它恢复。
            _sync_publication_health(
                iq,
                tq,
                _health_policy(policy, contract.table),
                contract,
                coverage_table="sync_material.primary_coverage",
                held_document_evidence=record_state["held_document_evidence"],
            )


def refresh_publication(
    ingest: Any,
    cdm: Any,
    contract: PrimaryContract,
    scope: ClinicalScope,
    *,
    fault: Any = lambda _: None,
) -> None:
    scope.validate(contract)
    with (
        closing(_transaction(ingest, readonly=True)) as src,
        closing(_transaction(cdm)) as dst,
        src.cursor() as iq,
        dst.cursor() as tq,
    ):
        tq.execute(
            (
                "SELECT DISTINCT v.policy_json::text FROM "
                "sync_material.primary_binding b JOIN sync_material.primary_policy p "
                "USING(case_id) JOIN sync_material.primary_policy_version v "
                "USING(policy_hash) WHERE b.source_namespace='clinical' AND "
                "b.native_case_hash=ANY(%s)"
            ),
            ([digest(k) for k in scope.native_cases],),
        )
        for row in tq.fetchall():
            p = PrimaryPolicy.from_dict(json.loads(row[0]))
            _sync_health(iq, tq, p, contract)
        fault("before_primary_health_commit")
        dst.commit()


def _cache_surgery_structure(q: Any) -> dict[str, Any]:
    """手术参考不是现网合同；无已验证材料时仅核对真实四键，不补造三列。"""
    q.execute(
        "SELECT a.attname FROM pg_attribute a "
        "WHERE a.attrelid=to_regclass('cdm.surgery_record') "
        "AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum"
    )
    actual = [r[0] for r in q.fetchall()]
    missing = sorted(set(cache_spec("surgery_record").publish.target_columns) - set(actual))
    require(set(KEYS) <= set(actual), "primary_cache_surgery_keys_missing")
    return {
        "state": "KEY_ONLY_NO_VERIFIED_MATERIAL" if missing else "REFERENCE_COLUMNS_PRESENT",
        "actual_columns": actual,
        "missing_reference_columns": missing,
        "required_inventory_columns": list(KEYS),
        "absence_is_clinical_missing": False,
    }


def _target(q: Any, spec: InterfaceSpec, payload: dict[str, Any]) -> dict[str, Any] | None:
    target = spec.publish
    assert target is not None
    q.execute("SELECT to_regclass(%s)", (target.qualified_name,))
    if q.fetchone()[0] is None:
        return None
    where = " AND ".join(_ident(k) + "=%s" for k in target.primary_key)
    q.execute(
        "SELECT "
        + ",".join(map(_ident, target.target_columns))
        + " FROM "
        + _ident(target.schema)
        + "."
        + _ident(target.table)
        + " WHERE "
        + where,
        tuple(payload[k] for k in target.primary_key),
    )
    rows = q.fetchmany(2)
    if len(rows) != 1:
        return None
    return {k: normalize(v) for k, v in zip(target.target_columns, rows[0], strict=True)}


def _receipt(q: Any, interface: str, key: str) -> Any:
    q.execute(
        (
            "SELECT "
            "r.source_epoch::text,r.generation,r.mapping_hash,r.activation,r.target_key_hash"
            " FROM sync_delivery.receipt r JOIN sync_delivery.contract c ON "
            "c.interface_name=r.interface_name AND c.source_epoch=r.source_epoch "
            "AND c.mapping_hash=r.mapping_hash AND c.activation=r.activation "
            "WHERE r.interface_name=%s AND r.source_key_hash=%s"
        ),
        (interface, key),
    )
    return q.fetchone()


def _collect(
    iq: Any,
    tq: Any,
    source: str,
    kind: str,
    native_case: tuple[str, ...],
    contract: PrimaryContract,
    *,
    exact_key: str | None = None,
) -> list[dict[str, Any]]:
    spec = contract.spec if source == "clinical" else cache_spec(kind)
    if exact_key is not None:
        keys = [exact_key]
    else:
        iq.execute(
            (
                "SELECT source_key_hash FROM cache_raw.source_record WHERE "
                "interface_name=%s AND payload->>'institute_id'=%s AND "
                "payload->>'patient_id'=%s AND payload->>'visit_id'=%s ORDER BY "
                "source_key_hash LIMIT 20001"
            ),
            (spec.name, *native_case),
        )
        keys = [r[0] for r in iq.fetchall()]
    require(len(keys) <= 20000, "primary_collect_budget")
    iq.execute("SELECT epoch::text FROM sync_delivery.identity")
    epoch = iq.fetchone()[0]
    result = []
    for key in keys:
        receipt = _receipt(tq, spec.name, key)
        if receipt is None:
            continue
        if source == "cache" and kind == "surgery_record":
            require(
                not _cache_surgery_structure(tq)["missing_reference_columns"],
                "primary_cache_surgery_published_contract_unconfirmed",
            )
        recorded_epoch, generation, mapping, activation, target_key = receipt
        require(recorded_epoch == epoch, "primary_source_epoch")
        iq.execute(
            (
                "SELECT payload,row_hash,completed_at FROM sync_delivery.revision "
                "WHERE interface_name=%s AND source_key_hash=%s AND generation=%s"
            ),
            (spec.name, key, generation),
        )
        row = iq.fetchone()
        require(row is not None, "primary_revision_missing")
        raw, row_hash, completed = row
        require(
            digest(raw) == row_hash and digest({k: raw[k] for k in spec.key_fields}) == key,
            "primary_revision_hash",
        )
        iq.execute(
            (
                "SELECT 1 FROM sync_delivery.membership m JOIN sync_ops.sync_batch b "
                "USING(batch_id) WHERE m.interface_name=%s AND m.source_key_hash=%s "
                "AND m.generation=%s AND b.status='succeeded' LIMIT 1"
            ),
            (spec.name, key, generation),
        )
        require(iq.fetchone() is not None, "primary_membership_unconfirmed")
        tq.execute(
            (
                "SELECT o.operation_id::text FROM sync_delivery.operation o JOIN "
                "sync_delivery.operation_item i USING(operation_id) WHERE "
                "o.source_epoch=%s AND o.interface_name=%s AND o.mapping_hash=%s AND "
                "o.queue_hash=%s AND i.source_key_hash=%s AND i.generation=%s ORDER "
                "BY o.commit_order LIMIT 1"
            ),
            (epoch, spec.name, mapping, digest([mapping, activation]), key, generation),
        )
        operation = tq.fetchone()
        require(operation is not None, "primary_operation_unconfirmed")
        projected = project_record(spec, raw, completed)
        expected = {k: normalize(v) for k, v in projected.items()}
        require(
            digest({k: normalize(projected[k]) for k in spec.publish.primary_key}) == target_key,
            "primary_target_key_hash",
        )
        require(_target(tq, spec, projected) == expected, "primary_target_not_equal")
        ref = {
            "source_namespace": source,
            "interface": spec.name,
            "source_epoch": epoch,
            "generation": generation,
            "mapping_hash": mapping,
            "activation": activation,
            "source_key_hash": key,
            "row_hash": row_hash,
            "operation_id": operation[0],
            "spec_hash": digest(asdict(spec)),
        }
        if source == "clinical":
            iq.execute(
                "SELECT endpoint_json FROM sync_ops.clinical_origin WHERE interface_name=%s",
                (spec.name,),
            )
            origin = iq.fetchone()
            require(origin is not None, "primary_clinical_origin")
            ref["source_origin"] = origin[0]
            validate_record_status(raw, contract)
        result.append(
            make_material(
                source, kind, raw, ref, expected, contract if source == "clinical" else None
            )
        )
    return result


def _health(q: Any, policy: PrimaryPolicy, kind: str) -> dict[str, Any]:
    q.execute(
        (
            "SELECT coverage_json FROM sync_material.primary_coverage WHERE "
            "case_id=%s AND source_namespace='clinical'"
        ),
        (policy.health_case_id(kind),),
    )
    row = q.fetchone()
    value = row[0] if row else {}
    managed = value.get("publication_health", {})
    return {
        "state": "READY" if managed.get("state") == "READY_FOR_INSPECTION" else "BLOCKED",
        "token": managed.get("token"),
        "evidence": value,
        "coverage": (
            "OBSERVED_WITH_HELD_UNPUBLISHED"
            if managed.get("held_unpublished")
            else "OBSERVED_PUBLISHED"
        )
        if managed.get("state") == "READY_FOR_INSPECTION"
        else "UNCONFIRMED",
        "clinical_absence_confirmed": False,
        **({"record_lifecycle": value["record_lifecycle"]} if "record_lifecycle" in value else {}),
    }


def _mark_capture_refresh(
    q: Any,
    policy: PrimaryPolicy,
    contracts: dict[str, PrimaryContract],
    values: list[dict[str, Any]],
    health: dict[str, Any],
) -> None:
    # 新发布但尚未poll的条目不能被静默当作“没有书写”。仅读有界主键，不读取新正文。
    for kind in KINDS:
        refresh = False
        for source, *key in policy.native_cases:
            spec = contracts[kind].spec if source == "clinical" else cache_spec(kind)
            target = spec.publish
            q.execute("SELECT to_regclass(%s)", (target.qualified_name,))
            if q.fetchone()[0] is None:
                continue
            q.execute(
                "SELECT "
                + ",".join(map(_ident, KEYS))
                + " FROM "
                + _ident(target.schema)
                + "."
                + _ident(target.table)
                + " WHERE institute_id=%s AND patient_id=%s AND visit_id=%s LIMIT 20001",
                tuple(key),
            )
            keys = q.fetchall()
            require(len(keys) <= 20000, "primary_capture_budget")
            known = {
                tuple(v["native_key"])
                for v in values
                if v["document_type"] == kind and v["source_namespace"] == source
            }
            if set(keys) != known:
                refresh = True
        if refresh:
            health[kind]["capture_refresh_required"] = True


def poll(
    ingest: Any, cdm: Any, policy: PrimaryPolicy, contracts: dict[str, PrimaryContract]
) -> dict[str, Any]:
    policy.validate()
    require(
        set(contracts) == set(KINDS) and all(c.table == k for k, c in contracts.items()),
        "primary_contract_set",
    )
    with (
        closing(_transaction(ingest, readonly=True)) as src,
        closing(_transaction(cdm)) as dst,
        src.cursor() as iq,
        dst.cursor() as tq,
    ):
        _registered(tq, policy)
        values = []
        health = {}
        for kind, contract in contracts.items():
            collected = []
            for source, *key in policy.native_cases:
                collected.extend(_collect(iq, tq, source, kind, tuple(key), contract))
            _sync_health(iq, tq, policy, contract, published_materials=collected)
            values.extend(collected)
            health[kind] = _health(tq, policy, kind)
            if kind == "surgery_record" and any(c[0] == "cache" for c in policy.native_cases):
                health[kind]["cache_target_structure"] = _cache_surgery_structure(tq)
        _mark_capture_refresh(tq, policy, contracts, values, health)
        result = select_materials(policy, values, health)
        _write_selection(tq, policy, result)
        dst.commit()
        return result


def _write_selection(q: Any, policy: PrimaryPolicy, result: dict[str, Any]) -> None:
    q.execute(
        "INSERT INTO sync_material.primary_manifest VALUES(%s,%s,%s::jsonb) ON CONFLICT DO NOTHING",
        (result["selection_id"], policy.case_id, canonical_json(result)),
    )
    q.execute(
        "SELECT result_json FROM sync_material.primary_manifest WHERE selection_id=%s",
        (result["selection_id"],),
    )
    require(q.fetchone()[0] == result, "primary_manifest_immutable")
    q.execute(
        "INSERT INTO sync_material.primary_head VALUES(%s,%s) ON "
        "CONFLICT(case_id) DO UPDATE SET selection_id=excluded.selection_id",
        (policy.case_id, result["selection_id"]),
    )


def read_in_transaction(
    connection: Any, policy: PrimaryPolicy, contracts: dict[str, PrimaryContract]
) -> dict[str, Any]:
    """仅消费调用者的CDM只读RR事务；不连接源/ingest，不提交或关闭连接。"""
    policy.validate()
    require(set(contracts) == set(KINDS), "primary_contract_set")
    with connection.cursor() as q:
        q.execute(
            "SELECT "
            "current_database(),current_setting('transaction_isolation'),current_setting('transaction_read_only')"
        )
        database, isolation, readonly = q.fetchone()
        require(
            (database == "medqc_sync_cdm" or database.startswith("delivery_cdm_"))
            and isolation in {"repeatable read", "serializable"}
            and readonly == "on",
            "primary_same_transaction_required",
        )
        _registered(q, policy)
        q.execute(
            (
                "SELECT m.result_json FROM sync_material.primary_head h JOIN "
                "sync_material.primary_manifest m USING(selection_id) WHERE "
                "h.case_id=%s"
            ),
            (policy.case_id,),
        )
        row = q.fetchone()
        require(
            row is not None and row[0]["policy_hash"] == policy.policy_hash,
            "primary_manifest_not_current",
        )
        original = row[0]
        values = original["materials"]
        health = {k: _health(q, policy, k) for k in KINDS}
        if any(c[0] == "cache" for c in policy.native_cases):
            health["surgery_record"]["cache_target_structure"] = _cache_surgery_structure(q)
        for value in values:
            ref = value["publication"]
            kind = value["document_type"]
            spec = (
                contracts[kind].spec
                if value["source_namespace"] == "clinical"
                else cache_spec(kind)
            )
            receipt = _receipt(q, spec.name, ref["source_key_hash"])
            expected = (
                ref["source_epoch"],
                ref["generation"],
                ref["mapping_hash"],
                ref["activation"],
            )
            if (
                digest(asdict(spec)) != ref["spec_hash"]
                or receipt is None
                or receipt[:4] != expected
                or _target(q, spec, value["target_payload"]) != value["target_payload"]
            ):
                value["publication_stale"] = True
        _mark_capture_refresh(q, policy, contracts, values, health)
        return select_materials(policy, values, health)
